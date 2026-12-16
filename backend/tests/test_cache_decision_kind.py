import json
import os
import sqlite3
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cache_gate
import cache_observation as observation
import db
import freshness
import test_cache
import test_cache_gate
import test_cache_gate_migrations as migration


# Exact step-2 table definition, BEFORE decision_kind. Do not derive a historical
# fixture by deleting a column from current DDL: that would mirror implementation.
B_COUNTS = '''CREATE TABLE "cache_fallback_daily_counts" (
    tenant_id TEXT NOT NULL DEFAULT 'local',bucket_date TEXT NOT NULL,kb_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'pre_b_gate' CHECK(mode IN ('pre_b_gate','observe','enforce')),
    metric_type TEXT NOT NULL CHECK(metric_type IN ('lookup_attempt','candidate_hit','fallback')),
    reason_code TEXT NOT NULL,attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(attempt_count)='integer' AND attempt_count>=0),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK((metric_type IN ('lookup_attempt','candidate_hit') AND reason_code='none') OR
        (metric_type='fallback' AND reason_code IN ('missing_dependency_snapshot',
        'knowledge_changed_since_snapshot','change_seq_unavailable','change_seq_regressed','source_not_fresh'))),
    PRIMARY KEY(tenant_id,bucket_date,kb_id,mode,metric_type,reason_code)
) WITHOUT ROWID'''


def source(**changes):
    return dict(tenant_id="local", status="fresh", reason_codes="[]", checked_change_seq=3,
                checked_at=None, change_id=None, seq_source="generated_verified",
                seq_protocol_version=2, seq_epoch=1) | changes


def protocol(**changes):
    return dict(protocol_version=2, epoch=1, ready=1, change_seq=3) | changes


def dependency(**changes):
    values = dict(document_id="doc", chunk_id="chunk", version=1, chunk_digest="a" * 64,
                  locator='{"kind":"paragraph","paragraph_no":1,"start":0,"end":10}') | changes
    return freshness.DependencySnapshot(**values)


def decide(record=None, *, complete=True, deps=None, copyable=True, current=None):
    return cache_gate.evaluate(source() if record is None else record,
                               protocol() if current is None else current, complete,
                               dependencies=[dependency()] if deps is None else deps,
                               publication_copyable=copyable, wired_protocols=frozenset({2}))


class DecisionKindTests(unittest.TestCase):
    def test_each_of_four_hard_checks_can_trigger_independently(self):
        for record, args, label in (
                (source(), {"complete": False}, "missing_original_dependencies"),
                (source(), {"deps": [dependency(version=None)]}, "incomplete_dependency_fields"),
                (source(seq_epoch=None), {}, "illegal_source_protocol_epoch"),
                (source(), {"copyable": False}, "publication_metadata_not_copyable")):
            with self.subTest(label=label):
                result = decide(record, **args)
                self.assertEqual(result.decision_kind, "hard")
                self.assertEqual(result.hard_conditions, (label,))

    def test_four_required_soft_hard_combinations_and_priority(self):
        for legacy, complete, expected in (
                (True, False, ("change_seq_unavailable", "hard")),
                (False, False, ("source_not_fresh", "hard")),
                (True, True, ("change_seq_unavailable", "soft")),
                (False, True, ("source_not_fresh", "soft"))):
            record = source(seq_source="legacy_unverified", seq_protocol_version=None, seq_epoch=None) if legacy else source(status="pending_review")
            with self.subTest(legacy=legacy, complete=complete):
                self.assertEqual(tuple(decide(record, complete=complete, deps=[dependency()] if complete else [])), expected)

    def test_missing_original_snapshot_alone_and_with_soft_failures(self):
        for record, reason in ((source(), "missing_dependency_snapshot"),
                               (source(seq_source="legacy_unverified", seq_protocol_version=None, seq_epoch=None), "change_seq_unavailable"),
                               (source(status="invalid"), "source_not_fresh")):
            with self.subTest(reason=reason):
                result = decide(record, complete=False, deps=[])
                self.assertEqual(tuple(result), (reason, "hard"))
                self.assertIn("missing_original_dependencies", result.hard_conditions)

    def test_each_dependency_field_missing_alone_and_with_soft_failures(self):
        changes = ({"version": None}, {"version": 0}, {"version": True}, {"chunk_digest": None},
                   {"chunk_digest": "bad"}, {"locator": None}, {"locator": "{}"},
                   {"locator": '{"kind":"paragraph","start":0}'})
        for fields in changes:
            for record, reason in ((source(), "missing_dependency_snapshot"),
                                   (source(seq_source="legacy_unverified", seq_protocol_version=None, seq_epoch=None), "change_seq_unavailable"),
                                   (source(status="unknown"), "source_not_fresh")):
                with self.subTest(fields=tuple(fields), reason=reason):
                    result = decide(record, deps=[dependency(**fields)])
                    self.assertEqual(tuple(result), (reason, "hard"))
                    self.assertIn("incomplete_dependency_fields", result.hard_conditions)

    def test_each_illegal_source_protocol_epoch_combination_is_hard(self):
        for changes in ({"seq_protocol_version": None}, {"seq_epoch": None}, {"seq_epoch": 0},
                        {"seq_protocol_version": True}, {"seq_source": "legacy_unverified"},
                        {"seq_source": "future_unknown_v3"}):
            for state in ("fresh", "pending_review"):
                with self.subTest(changes=changes, state=state):
                    result = decide(source(**changes, status=state))
                    self.assertEqual(tuple(result), ("change_seq_unavailable", "hard"))
                    self.assertIn("illegal_source_protocol_epoch", result.hard_conditions)

    def test_publication_copy_failure_alone_and_with_every_soft_priority(self):
        for record, reason in ((source(), "missing_dependency_snapshot"),
                               (source(seq_source="legacy_unverified", seq_protocol_version=None, seq_epoch=None), "change_seq_unavailable"),
                               (source(status="pending_review"), "source_not_fresh")):
            with self.subTest(reason=reason):
                result = decide(record, copyable=False)
                self.assertEqual(tuple(result), (reason, "hard"))
                self.assertIn("publication_metadata_not_copyable", result.hard_conditions)

    def test_each_other_uninheritible_metadata_field_is_hard(self):
        for fields in ({"tenant_id": "other"}, {"reason_codes": "bad-json"},
                       {"reason_codes": "[3]"}, {"checked_at": 123}, {"change_id": 12}):
            for state, reason in (("fresh", "missing_dependency_snapshot"), ("invalid", "source_not_fresh")):
                with self.subTest(fields=fields, state=state):
                    result = decide(source(**fields, status=state))
                    self.assertEqual(tuple(result), (reason, "hard"))

    def test_all_hard_checks_run_even_when_first_fails(self):
        result = decide(source(seq_protocol_version=None, reason_codes="bad-json"),
                        complete=False, deps=[dependency(version=None)], copyable=False)
        self.assertEqual(tuple(result), ("change_seq_unavailable", "hard"))
        self.assertEqual(result.hard_conditions, ("missing_original_dependencies", "incomplete_dependency_fields",
                                                "illegal_source_protocol_epoch", "publication_metadata_not_copyable"))

    def test_valid_equal_allows_and_other_sequence_branches_keep_soft_nature(self):
        for seq, expected in ((3, (None, None)), (4, ("knowledge_changed_since_snapshot", "soft")),
                              (2, ("change_seq_regressed", "soft")), (None, ("change_seq_unavailable", "soft"))):
            with self.subTest(seq=seq):
                self.assertEqual(tuple(decide(current=protocol(change_seq=seq))), expected)
        self.assertEqual(tuple(decide(current=protocol(ready=0))), ("change_seq_unavailable", "soft"))


class DecisionKindStorageTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(directory.name)))
        db.init()

    def test_kind_is_required_on_both_primitives(self):
        with db.connect() as connection:
            with self.assertRaises(TypeError):
                observation.record_metric(connection, "kb", "lookup_attempt", mode="observe")
            with self.assertRaises(TypeError):
                observation.record_fallback(connection, "kb", "source_not_fresh", mode="observe")

    def test_same_reason_in_soft_and_hard_never_overwrites_in_either_mode(self):
        for mode in ("observe", "enforce"):
            for complete, kind in ((True, "soft"), (False, "hard")):
                result = decide(source(status="pending_review"), complete=complete, deps=[dependency()] if complete else [])
                self.assertEqual(tuple(result), ("source_not_fresh", kind))
                with db.connect() as connection:
                    for _ in range(2):
                        self.assertTrue(observation.record_fallback(connection, "kb", result.reason_code,
                            mode=mode, decision_kind=result.decision_kind, decision=result))
        with db.connect() as connection:
            self.assertEqual([tuple(row) for row in connection.execute("""
                SELECT mode,decision_kind,reason_code,attempt_count FROM cache_fallback_daily_counts
                ORDER BY mode,decision_kind
            """)], [(mode, kind, "source_not_fresh", 2) for mode in ("enforce", "observe") for kind in ("hard", "soft")])

    def test_caller_cannot_override_kind_replace_or_fabricate_issued_result(self):
        result = decide(source(status="pending_review"), complete=False, deps=[])
        self.assertEqual(tuple(result), ("source_not_fresh", "hard"))
        with self.assertRaises(FrozenInstanceError):
            result.decision_kind = "soft"
        for candidate in (result, replace(result, decision_kind="soft"),
                          cache_gate.GateDecision("source_not_fresh", "soft", ())):
            with db.connect() as connection, self.assertLogs(observation.log, level="WARNING"):
                self.assertFalse(observation.record_fallback(connection, "kb", "source_not_fresh",
                    mode="observe", decision_kind="soft", decision=candidate))
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM cache_fallback_daily_counts").fetchone()[0], 0)
            self.assertTrue(observation.record_fallback(connection, "kb", result.reason_code,
                mode="observe", decision_kind=result.decision_kind, decision=result))

    def test_publication_destination_conflicts_and_dangling_change_are_detected_without_writes(self):
        with db.connect() as connection:
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'u','x','user')")
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','kb','')")
            connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('room',1,'kb')")
            connection.execute("INSERT INTO messages(id,conversation_id,role,content,status) VALUES(1,'room','assistant','','streaming')")
        with db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changes = connection.total_changes
            self.assertTrue(cache_gate.publication_copyable(connection, 1, source(), [dependency()]))
            self.assertFalse(cache_gate.publication_copyable(connection, 1, source(change_id="absent"), [dependency()]))
            self.assertFalse(cache_gate.publication_copyable(connection, -1, source(), [dependency()]))
            self.assertEqual(connection.total_changes, changes)
            connection.execute("INSERT INTO answer_freshness(answer_message_id) VALUES(1)")
            self.assertFalse(cache_gate.publication_copyable(connection, 1, source(), [dependency()]))
            connection.execute("DELETE FROM answer_freshness")
            connection.execute("""INSERT INTO answer_dependencies(answer_message_id,document_id,chunk_id,version,chunk_digest,locator,dependency_type)
                VALUES(1,'doc','chunk',1,?,'{}','generated')""", ("b" * 64,))
            self.assertFalse(cache_gate.publication_copyable(connection, 1, source(), [dependency()]))

    def test_cleanup_uses_full_seven_column_key_and_keeps_200_limit(self):
        now = datetime(2026, 11, 18, tzinfo=timezone.utc)
        expired = (now - timedelta(days=90)).date().isoformat()
        with db.connect() as connection:
            for number in range(70):
                for kind in ("soft", "hard", "unknown"):
                    connection.execute("""INSERT INTO cache_fallback_daily_counts
                        (bucket_date,kb_id,mode,metric_type,decision_kind,reason_code)
                        VALUES(?,?,'observe','fallback',?,'source_not_fresh')""", (expired, f"kb-{number}", kind))
            plan = connection.execute("EXPLAIN QUERY PLAN " + observation.CLEANUP_SQL, ("2026-01-01",)).fetchall()
            self.assertTrue(any("cache_fallback_daily_expiry" in row[3] and "SEARCH" in row[3] for row in plan))
            self.assertEqual(observation.prune_expired(connection, now=now), 200)
            self.assertEqual(connection.execute("SELECT count(*) FROM cache_fallback_daily_counts").fetchone()[0], 10)
            self.assertEqual(observation.prune_expired(connection, now=now), 10)


class DecisionKindMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def make(self, directory, ddl=None):
        with patch.object(db, "DATA", directory):
            if ddl:
                def historical(connection):
                    connection.execute(ddl)
                    connection.execute("CREATE INDEX cache_fallback_daily_expiry ON cache_fallback_daily_counts(bucket_date)")
                    connection.execute("CREATE INDEX cache_fallback_daily_kb_date ON cache_fallback_daily_counts(tenant_id,kb_id,bucket_date)")
                with patch.object(db, "_init_cache_observation", side_effect=historical):
                    db.init()
            else:
                db.init()

    def schema(self, directory):
        with patch.object(db, "DATA", directory), db.connect() as connection:
            result = {}
            for table in ("cache_fallback_daily_counts", "answer_freshness", "knowledge_bases"):
                indexes = []
                for index in connection.execute(f"PRAGMA index_list({table})"):
                    sql = connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (index[1],)).fetchone()
                    columns = [tuple(row) for row in connection.execute("SELECT * FROM pragma_index_info(?) ORDER BY seqno", (index[1],))]
                    indexes.append((tuple(index), columns, sql[0] if sql else None))
                result[table] = (connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0],
                    [tuple(row) for row in connection.execute(f"PRAGMA table_info({table})")], sorted(indexes))
            return result

    def test_missing_a_b_and_already_target_schemas_are_byte_identical(self):
        paths = [self.root / name for name in ("missing", "a", "b", "current")]
        for directory, ddl in zip(paths, (None, migration.LEGACY_COUNTS, B_COUNTS, None)):
            self.make(directory, ddl)
            with patch.object(db, "DATA", directory):
                for _ in range(3):
                    db.init()
        expected = self.schema(paths[0])
        for directory in paths[1:]:
            with self.subTest(path=directory.name):
                self.assertEqual(self.schema(directory), expected)

    def test_a_pre_b_history_rebuild_keeps_every_old_column_and_unknown_kind(self):
        self.make(self.root, migration.LEGACY_COUNTS)
        with patch.object(db, "DATA", self.root):
            with db.connect() as connection:
                connection.execute("""INSERT INTO cache_fallback_daily_counts
                    VALUES('local','2026-11-18','kb','fallback','missing_dependency_snapshot',7,'2026-11-18T00:00:00Z')""")
                before = dict(connection.execute("SELECT * FROM cache_fallback_daily_counts").fetchone())
                connection.execute("PRAGMA query_only=ON")
                report = db.preflight_cache_gate_schema(connection)
                self.assertEqual(report["mode"]["conflicting_groups"], 0)
            db.init()
            with db.connect() as connection:
                row = dict(connection.execute("SELECT * FROM cache_fallback_daily_counts").fetchone())
                self.assertEqual(row, before | {"mode": "pre_b_gate", "decision_kind": "unknown"})

    def test_b_all_modes_history_becomes_unknown_without_reason_inference(self):
        self.make(self.root, B_COUNTS)
        with patch.object(db, "DATA", self.root):
            with db.connect() as connection:
                for mode in ("pre_b_gate", "observe", "enforce"):
                    for reason in ("source_not_fresh", "missing_dependency_snapshot", "change_seq_unavailable"):
                        connection.execute("""INSERT INTO cache_fallback_daily_counts
                            VALUES('local','2026-11-18','kb',?,'fallback',?,9,'2026-11-18T00:00:00Z')""", (mode, reason))
                before = [dict(row) for row in connection.execute("SELECT * FROM cache_fallback_daily_counts ORDER BY mode,reason_code")]
            db.init()
            with db.connect() as connection:
                after = [dict(row) for row in connection.execute("SELECT * FROM cache_fallback_daily_counts ORDER BY mode,reason_code")]
                self.assertEqual(after, [row | {"decision_kind": "unknown"} for row in before])

    def test_current_target_skips_swap_and_keeps_soft_hard_rows_on_three_runs(self):
        self.make(self.root)
        with patch.object(db, "DATA", self.root):
            with db.connect() as connection:
                for kind in ("soft", "hard"):
                    connection.execute("""INSERT INTO cache_fallback_daily_counts
                        (bucket_date,kb_id,mode,metric_type,decision_kind,reason_code,attempt_count)
                        VALUES('2026-11-18','kb','observe','fallback',?,'change_seq_unavailable',5)""", (kind,))
            before = self.schema(self.root)
            statements = []
            original = db._migrate_cache_observation_mode
            def traced(connection):
                connection.set_trace_callback(statements.append)
                return original(connection)
            with patch.object(db, "_migrate_cache_observation_mode", side_effect=traced):
                for _ in range(3):
                    db.init()
            self.assertEqual(self.schema(self.root), before)
            self.assertFalse(any(sql.startswith("DROP TABLE") for sql in statements))
            with db.connect() as connection:
                self.assertEqual([tuple(row) for row in connection.execute("SELECT decision_kind,attempt_count FROM cache_fallback_daily_counts ORDER BY decision_kind")], [("hard", 5), ("soft", 5)])

    def test_null_kind_mapping_conflict_is_readonly_observable_and_rolls_back(self):
        self.make(self.root)
        with patch.object(db, "DATA", self.root):
            with db.connect() as connection:
                connection.execute("DROP TABLE cache_fallback_daily_counts")
                connection.execute("""CREATE TABLE cache_fallback_daily_counts(tenant_id TEXT,bucket_date TEXT,kb_id TEXT,
                    mode TEXT,metric_type TEXT,decision_kind TEXT,reason_code TEXT,attempt_count INTEGER,updated_at TEXT)""")
                for kind in (None, "unknown"):
                    connection.execute("""INSERT INTO cache_fallback_daily_counts VALUES
                        ('local','2026-11-18','kb','observe','fallback',?,'source_not_fresh',3,'2026-11-18T00:00:00Z')""", (kind,))
                before = [tuple(row) for row in connection.execute("SELECT * FROM cache_fallback_daily_counts")]
                sql_before = connection.execute("SELECT sql FROM sqlite_master WHERE name='cache_fallback_daily_counts'").fetchone()[0]
                connection.execute("PRAGMA query_only=ON")
                changes = connection.total_changes
                report = db.preflight_cache_gate_schema(connection)
                self.assertEqual(connection.total_changes, changes)
                self.assertEqual((report["mode"]["conflicting_groups"], report["mode"]["conflicting_rows"], report["mode"]["excess_rows"]), (1, 2, 1))
                self.assertEqual(report["mode"]["conflicts"][0]["decision_kind"], "unknown")
            with self.assertRaises(db.CacheGateMigrationConflict):
                db.init()
            with db.connect() as connection:
                self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM cache_fallback_daily_counts")], before)
                self.assertEqual(connection.execute("SELECT sql FROM sqlite_master WHERE name='cache_fallback_daily_counts'").fetchone()[0], sql_before)

    def test_invalid_kind_is_blocking_without_echoing_raw_label(self):
        self.make(self.root)
        with patch.object(db, "DATA", self.root):
            with db.connect() as connection:
                connection.execute("PRAGMA ignore_check_constraints=ON")
                for mode in ("observe", "enforce"):
                    connection.execute("""INSERT INTO cache_fallback_daily_counts(bucket_date,kb_id,mode,metric_type,decision_kind,reason_code)
                        VALUES('2026-11-18','kb',?,'fallback','PRIVATE_KIND','source_not_fresh')""", (mode,))
            report = db.preflight_cache_gate_schema()
            self.assertEqual(report["mode"]["invalid_decision_kind_rows"], 2)
            with self.assertRaises(db.CacheGateMigrationConflict) as caught:
                db.init()
            self.assertNotIn("PRIVATE_KIND", str(caught.exception))


class DecisionKindIntegrationTests(unittest.TestCase):
    quote = test_cache.CacheTests.quote
    question = test_cache.CacheTests.question
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call
    ask = test_cache.CacheTests.ask
    seed_source = test_cache_gate.CacheGateIntegrationTests.seed_source

    def counts(self, mode):
        with db.connect() as connection:
            return {(row["reason_code"], row["decision_kind"]): row["n"] for row in connection.execute("""
                SELECT reason_code,decision_kind,sum(attempt_count) AS n FROM cache_fallback_daily_counts
                WHERE mode=? AND metric_type='fallback' GROUP BY mode,decision_kind,reason_code
            """, (mode,))}

    def test_legacy_missing_dependencies_is_hard_even_though_reason_is_unavailable(self):
        answer_id, _, _ = self.seed_source()
        with db.connect() as connection:
            connection.execute("DELETE FROM answer_dependencies WHERE answer_message_id=?", (answer_id,))
        _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.model_calls, 2)
        self.assertEqual(self.counts("observe"), {("change_seq_unavailable", "hard"): 1})

    def test_nonfresh_missing_dependencies_is_hard_with_source_priority(self):
        answer_id, _, _ = self.seed_source(trusted=True)
        with db.connect() as connection:
            connection.execute("UPDATE answer_freshness SET status='pending_review' WHERE answer_message_id=?", (answer_id,))
            connection.execute("DELETE FROM answer_dependencies WHERE answer_message_id=?", (answer_id,))
        with patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.counts("observe"), {("source_not_fresh", "hard"): 1})

    def test_legacy_complete_is_soft_observed_and_inherited_without_promotion(self):
        _, before, _ = self.seed_source()
        _, answer = self.ask()
        self.assertTrue(answer["cache"]["hit"])
        self.assertEqual(self.counts("observe"), {("change_seq_unavailable", "soft"): 1})
        with db.connect() as connection:
            after = dict(connection.execute("SELECT * FROM answer_freshness WHERE answer_message_id=?", (answer["id"],)).fetchone())
        for field in cache_gate.INHERITED_FIELDS:
            self.assertEqual(after[field], before[field], field)

    def test_nonfresh_complete_is_soft_observed_without_improving_state(self):
        answer_id, _, _ = self.seed_source(trusted=True)
        with db.connect() as connection:
            connection.execute("UPDATE answer_freshness SET status='pending_review' WHERE answer_message_id=?", (answer_id,))
        with patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})):
            _, answer = self.ask()
        self.assertTrue(answer["cache"]["hit"])
        self.assertEqual(self.counts("observe"), {("source_not_fresh", "soft"): 1})
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT status FROM answer_freshness WHERE answer_message_id=?", (answer["id"],)).fetchone()[0], "pending_review")

    def test_enforce_soft_rejection_generates_full_nonempty_answer_with_one_done(self):
        self.seed_source()
        room = self.call("POST", "/api/conversations", status=201, json={"kb_id": "kb"}).json()["id"]
        with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"}):
            response = self.call("POST", f"/api/conversations/{room}/stream", json={"content": self.question})
        events = [event for event in response.text.split("\n\n") if event.startswith("event:")]
        done = [event for event in events if event.startswith("event: done\n")]
        self.assertEqual(len(done), 1)
        self.assertFalse(any(event.startswith("event: error\n") for event in events))
        answer = json.loads(done[0].split("\ndata: ", 1)[1])
        self.assertTrue(answer["content"].strip())
        self.assertNotIn("cache", answer)
        self.assertEqual(self.model_calls, 2)
        self.assertEqual(self.counts("enforce"), {("change_seq_unavailable", "soft"): 1})
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT status FROM messages WHERE id=?", (answer["id"],)).fetchone()[0], "done")
            deps = connection.execute("SELECT * FROM answer_dependencies WHERE answer_message_id=?", (answer["id"],)).fetchall()
            self.assertEqual(len(deps), 1)
            self.assertEqual((deps[0]["dependency_type"], deps[0]["version"]), ("generated", 1))
            self.assertEqual(len(deps[0]["chunk_digest"]), 64)
            self.assertIn("start", json.loads(deps[0]["locator"]))
            fresh = connection.execute("SELECT * FROM answer_freshness WHERE answer_message_id=?", (answer["id"],)).fetchone()
            self.assertEqual((fresh["status"], fresh["seq_source"]), ("fresh", "legacy_unverified"))

    def test_enforce_hard_rejection_remains_hard_not_action_derived(self):
        answer_id, _, _ = self.seed_source()
        with db.connect() as connection:
            connection.execute("DELETE FROM answer_dependencies WHERE answer_message_id=?", (answer_id,))
        with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"}):
            _, answer = self.ask()
        self.assertTrue(answer["content"])
        self.assertNotIn("cache", answer)
        self.assertEqual(self.counts("enforce"), {("change_seq_unavailable", "hard"): 1})

    def test_uninheritible_source_metadata_is_hard_before_any_cache_write(self):
        answer_id, _, _ = self.seed_source()
        with db.connect() as connection:
            connection.execute("UPDATE answer_freshness SET reason_codes='not-json' WHERE answer_message_id=?", (answer_id,))
        _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.counts("observe"), {("change_seq_unavailable", "hard"): 1})

    def test_illegal_protocol_combination_is_hard_in_observe(self):
        answer_id, _, _ = self.seed_source(trusted=True)
        with db.connect() as connection:
            connection.execute("UPDATE answer_freshness SET seq_epoch=NULL WHERE answer_message_id=?", (answer_id,))
        _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.counts("observe"), {("change_seq_unavailable", "hard"): 1})

    def test_dangling_change_reference_prevents_publication_copy(self):
        answer_id, _, _ = self.seed_source()
        with db.connect() as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("UPDATE answer_freshness SET change_id='missing' WHERE answer_message_id=?", (answer_id,))
        _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.counts("observe"), {("change_seq_unavailable", "hard"): 1})

    def test_caller_relabel_attempt_rejected_by_primitive_without_blocking_generation(self):
        answer_id, _, _ = self.seed_source(trusted=True)
        with db.connect() as connection:
            connection.execute("UPDATE answer_freshness SET status='pending_review' WHERE answer_message_id=?", (answer_id,))
            connection.execute("DELETE FROM answer_dependencies WHERE answer_message_id=?", (answer_id,))
        original = observation.record_fallback
        observed = []
        def relabel(connection, kb_id, reason, **kwargs):
            observed.append(tuple(kwargs["decision"]))
            kwargs["decision_kind"] = "soft"  # deliberate caller bug, not a mocked write
            return original(connection, kb_id, reason, **kwargs)
        with (patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})),
              patch.object(observation, "record_fallback", side_effect=relabel),
              self.assertLogs(observation.log, level="WARNING")):
            _, answer = self.ask()
        self.assertEqual(observed, [("source_not_fresh", "hard")])
        self.assertNotIn("cache", answer)
        self.assertEqual(self.counts("observe"), {})


class DecisionKindQueryTests(unittest.TestCase):
    def test_nine_mode_kind_rows_separate_unknown_and_correct_denominators(self):
        with TemporaryDirectory() as directory, patch.object(db, "DATA", Path(directory)):
            db.init()
            with db.connect() as connection:
                for mode, attempts, candidates in (("pre_b_gate", 20, 10), ("observe", 40, 20), ("enforce", 80, 40)):
                    for metric, count in (("lookup_attempt", attempts), ("candidate_hit", candidates)):
                        connection.execute("""INSERT INTO cache_fallback_daily_counts
                            (bucket_date,kb_id,mode,metric_type,decision_kind,reason_code,attempt_count)
                            VALUES('2026-11-18','kb',?,?,'unknown','none',?)""", (mode, metric, count))
                    for kind, count in (("soft", 2), ("hard", 3), ("unknown", 5)):
                        connection.execute("""INSERT INTO cache_fallback_daily_counts
                            (bucket_date,kb_id,mode,metric_type,decision_kind,reason_code,attempt_count)
                            VALUES('2026-11-18','kb',?,'fallback',?,'change_seq_unavailable',?)""", (mode, kind, count))
                sql = (Path(db.__file__).parent / "cache_metrics_queries.sql").read_text(encoding="utf-8")
                rows = {(row["mode"], row["decision_kind"]): dict(row) for row in connection.execute(sql)}
                self.assertEqual(len(rows), 9)
                for mode in ("pre_b_gate", "observe", "enforce"):
                    self.assertEqual(rows[(mode, "unknown")]["candidate_rate"], 0.5)
                    self.assertEqual(rows[(mode, "unknown")]["unrecoverable_fallbacks"], 5)
                    self.assertIsNone(rows[(mode, "unknown")]["would_fallback_rate"])
                    self.assertIsNone(rows[(mode, "unknown")]["enforced_fallback_rate"])
                for kind in ("soft", "hard", "unknown"):
                    for metric in ("would_fallback_rate", "hard_fallback_rate", "enforced_fallback_rate"):
                        self.assertIsNone(rows[("pre_b_gate", kind)][metric])
                self.assertEqual(rows[("observe", "soft")]["would_fallback_rate"], 0.1)
                self.assertEqual(rows[("observe", "hard")]["hard_fallback_rate"], 0.15)
                self.assertIsNone(rows[("observe", "hard")]["would_fallback_rate"])
                self.assertEqual(rows[("enforce", "soft")]["enforced_fallback_rate"], 0.05)
                self.assertEqual(rows[("enforce", "hard")]["enforced_fallback_rate"], 0.075)

    def test_no_candidate_denominator_returns_null_and_keeps_kind_rows(self):
        with TemporaryDirectory() as directory, patch.object(db, "DATA", Path(directory)):
            db.init()
            with db.connect() as connection:
                connection.execute("""INSERT INTO cache_fallback_daily_counts
                    (bucket_date,kb_id,mode,metric_type,decision_kind,reason_code,attempt_count)
                    VALUES('2026-11-18','kb','observe','fallback','hard','source_not_fresh',3)""")
                sql = (Path(db.__file__).parent / "cache_metrics_queries.sql").read_text(encoding="utf-8")
                rows = list(connection.execute(sql))
                self.assertEqual(len(rows), 3)
                self.assertTrue(all(row["candidate_rate"] is None and row["would_fallback_rate"] is None
                                    and row["hard_fallback_rate"] is None for row in rows))

    def test_fresh_legacy_stock_query_does_not_bless_or_double_count_answers(self):
        with TemporaryDirectory() as directory, patch.object(db, "DATA", Path(directory)):
            db.init()
            with db.connect() as connection:
                connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'u','x','user')")
                connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','kb','')")
                connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('room',1,'kb')")
                for number, state, origin in ((1, "fresh", "legacy_unverified"), (2, "fresh", "legacy_unverified"),
                                              (3, "pending_review", "legacy_unverified"), (4, "fresh", "generated_verified")):
                    connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(?,'room','assistant','x')", (number,))
                    connection.execute("INSERT INTO answer_freshness(answer_message_id,status,seq_source) VALUES(?,?,?)", (number, state, origin))
                sql = (Path(db.__file__).parent / "cache_fresh_legacy_queries.sql").read_text(encoding="utf-8")
                self.assertEqual([tuple(row) for row in connection.execute(sql)], [("local", "fresh", "legacy_unverified", 2)])


if __name__ == "__main__":
    unittest.main()

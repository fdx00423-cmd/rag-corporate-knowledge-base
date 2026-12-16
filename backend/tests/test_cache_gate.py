import json
import os
import sqlite3
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cache_gate
import cache_observation as observation
import db
import freshness
import test_cache
import test_cache_gate_migrations as migration_fixture


class GateDecisionTests(unittest.TestCase):
    def source(self, **changes):
        return dict(tenant_id="local", reason_codes="[]", checked_at=None, change_id=None,
                    seq_source="generated_verified", seq_protocol_version=2, seq_epoch=1,
                    status="fresh", checked_change_seq=3, **changes)

    def dependencies(self):
        return [freshness.DependencySnapshot("doc", "chunk", 1, "a" * 64,
                '{"kind":"text","start":0,"end":10}')]

    def protocol(self):
        return dict(protocol_version=2, epoch=1, ready=1, change_seq=3)

    def check(self, source, protocol=None, complete=True):
        return cache_gate.evaluate(source, self.protocol() if protocol is None else protocol, complete,
                                   wired_protocols=frozenset({2}), dependencies=self.dependencies(), publication_copyable=True).reason_code

    def test_both_provenance_types_take_all_four_comparison_branches(self):
        for origin in ("generated_verified", "backfilled"):
            source = self.source()
            source["seq_source"] = origin
            for current, expected in ((3, None), (4, "knowledge_changed_since_snapshot"),
                                      (2, "change_seq_regressed"), (None, "change_seq_unavailable")):
                with self.subTest(source=origin, current=current):
                    self.assertEqual(self.check(source, {**self.protocol(), "change_seq": current}), expected)

    def test_whitelist_missing_legacy_and_future_unknown(self):
        for origin in (None, "legacy_unverified", "future_unknown_v3", "anything"):
            source = self.source()
            source["seq_source"] = origin
            self.assertEqual(self.check(source), "change_seq_unavailable")
        source = self.source()
        del source["seq_source"]
        self.assertEqual(self.check(source), "change_seq_unavailable")

    def test_protocol_and_epoch_mismatches_and_disabled_state(self):
        for changes in ({"ready": 0}, {"protocol_version": 1}, {"epoch": 2}, {"epoch": None}, {"epoch": True}, {"ready": None}):
            with self.subTest(changes=changes):
                self.assertEqual(self.check(self.source(), {**self.protocol(), **changes}), "change_seq_unavailable")
        self.assertEqual(cache_gate.evaluate(self.source(), self.protocol(), True, dependencies=self.dependencies(), publication_copyable=True).reason_code, "change_seq_unavailable")

    def test_nonfresh_wins_over_missing_dependencies(self):
        for state in ("pending_review", "invalid", "unknown"):
            source = self.source()
            source["status"] = state
            self.assertEqual(self.check(source, complete=False), "source_not_fresh")
        self.assertEqual(self.check(self.source(), complete=False), "missing_dependency_snapshot")
        self.assertEqual(self.check(None), "missing_dependency_snapshot")

    def test_missing_invalid_and_zero_baseline(self):
        for value in (None, -1, "3", True):
            source = self.source()
            source["checked_change_seq"] = value
            self.assertEqual(self.check(source), "change_seq_unavailable")
        source = self.source()
        source["checked_change_seq"] = 0
        self.assertIsNone(self.check(source, {**self.protocol(), "change_seq": 0}))

    def test_default_observe_and_explicit_enforce(self):
        with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "false"}):
            self.assertEqual(cache_gate.Settings.from_env().mode, "observe")
        with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"}):
            self.assertEqual(cache_gate.Settings.from_env().mode, "enforce")
        with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "invalid"}), self.assertRaises(ValueError):
            cache_gate.Settings.from_env()


class GateSchemaAndQueryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def schema(self, directory):
        result = {}
        with patch.object(db, "DATA", directory), db.connect() as connection:
            for table in ("answer_freshness", "knowledge_bases", "cache_fallback_daily_counts"):
                table_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
                indexes = []
                for index in connection.execute(f"PRAGMA index_list({table})").fetchall():
                    columns = [tuple(row) for row in connection.execute("SELECT * FROM pragma_index_info(?)", (index["name"],))]
                    definition = connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (index["name"],)).fetchone()
                    sql = definition[0] if definition else None  # WITHOUT ROWID implicit PK
                    indexes.append((tuple(index), columns, sql))
                result[table] = (table_sql, [tuple(row) for row in connection.execute(f"PRAGMA table_info({table})")],
                                 sorted(indexes, key=lambda item: item[0][1]))
        return result

    def test_creation_and_legacy_rebuild_have_byte_identical_schema(self):
        fresh, rebuilt = self.root / "fresh", self.root / "rebuilt"
        with patch.object(db, "DATA", fresh):
            db.init()
        with patch.object(db, "DATA", rebuilt):
            migration_fixture.CacheGateMigrationTests.legacy(self)
            db.init()
        # Full sqlite_master CHECK text, ordered type/null/default/PK metadata,
        # and ALL index names/column orders/SQL are compared, not just field names.
        self.assertEqual(self.schema(fresh), self.schema(rebuilt))

    def test_modes_are_mandatory_and_conflicts_never_cross_modes(self):
        with patch.object(db, "DATA", self.root):
            db.init()
            with db.connect() as connection:
                with self.assertRaises(TypeError):
                    observation.record_metric(connection, "kb", "lookup_attempt")
                with self.assertRaises(TypeError):
                    observation.record_fallback(connection, "kb", "change_seq_unavailable")
                for mode in ("pre_b_gate", "observe", "enforce"):
                    for _ in range(2):
                        self.assertTrue(observation.record_metric(connection, "kb", "lookup_attempt", mode=mode, decision_kind="unknown"))
                self.assertEqual([tuple(row) for row in connection.execute(
                    "SELECT mode,attempt_count FROM cache_fallback_daily_counts ORDER BY mode")],
                    [("enforce", 2), ("observe", 2), ("pre_b_gate", 2)])

    def test_query_modes_do_not_mix_and_pre_b_never_has_gate_rates(self):
        with patch.object(db, "DATA", self.root):
            db.init()
            with db.connect() as connection:
                for mode, counts in (("pre_b_gate", (10, 8, 7)), ("observe", (20, 10, 3)), ("enforce", (40, 20, 5))):
                    for metric, count in zip(("lookup_attempt", "candidate_hit", "fallback"), counts):
                        reason = "change_seq_unavailable" if metric == "fallback" else "none"
                        connection.execute("""
                            INSERT INTO cache_fallback_daily_counts(bucket_date,kb_id,mode,metric_type,reason_code,attempt_count,decision_kind)
                            VALUES('2026-11-18','kb',?,?,?,?,?)
                        """, (mode, metric, reason, count, "soft" if metric == "fallback" and mode != "pre_b_gate" else "unknown"))
                sql = (Path(db.__file__).parent / "cache_metrics_queries.sql").read_text(encoding="utf-8")
                rows = {(row["mode"], row["decision_kind"]): dict(row) for row in connection.execute(sql)}
                self.assertEqual(len(rows), 9)
                self.assertEqual((rows[("pre_b_gate", "unknown")]["lookup_attempts"], rows[("pre_b_gate", "unknown")]["candidate_hits"]), (10, 8))
                self.assertIsNone(rows[("pre_b_gate", "unknown")]["would_fallback_rate"])
                self.assertIsNone(rows[("pre_b_gate", "unknown")]["enforced_fallback_rate"])
                self.assertEqual(rows[("observe", "soft")]["would_fallback_rate"], 0.3)
                self.assertIsNone(rows[("observe", "soft")]["enforced_fallback_rate"])
                self.assertEqual(rows[("enforce", "soft")]["enforced_fallback_rate"], 0.25)
                self.assertIsNone(rows[("enforce", "soft")]["would_fallback_rate"])


class CacheGateIntegrationTests(unittest.TestCase):
    quote = test_cache.CacheTests.quote
    question = test_cache.CacheTests.question
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call
    ask = test_cache.CacheTests.ask

    def seed_source(self, trusted=False, origin="generated_verified"):
        room, answer = self.ask()
        with db.connect() as connection:
            if trusted:
                connection.execute("UPDATE knowledge_bases SET protocol_version=2,epoch=1,ready=1 WHERE id='kb'")
                connection.execute("""
                    UPDATE answer_freshness SET seq_source=?,seq_protocol_version=2,seq_epoch=1
                    WHERE answer_message_id=?
                """, (origin, answer["id"]))
            source = dict(connection.execute("SELECT * FROM answer_freshness WHERE answer_message_id=?", (answer["id"],)).fetchone())
            deps = [dict(row) for row in connection.execute("SELECT * FROM answer_dependencies WHERE answer_message_id=?", (answer["id"],))]
        self.assertEqual(len(deps), 1)
        return answer["id"], source, deps

    def row(self, answer_id):
        with db.connect() as connection:
            return dict(connection.execute("SELECT * FROM answer_freshness WHERE answer_message_id=?", (answer_id,)).fetchone())

    def rejections(self, mode):
        with db.connect() as connection:
            return {row["reason_code"]: row["count"] for row in connection.execute("""
                SELECT reason_code,sum(attempt_count) AS count FROM cache_fallback_daily_counts
                WHERE mode=? AND metric_type='fallback' GROUP BY reason_code
            """, (mode,))}

    def test_observe_legacy_reuse_inherits_every_basis_field_and_evidence(self):
        source_id, source, source_deps = self.seed_source()
        _, answer = self.ask()
        self.assertTrue(answer["cache"]["hit"])
        inherited = self.row(answer["id"])
        for field in cache_gate.INHERITED_FIELDS:
            self.assertEqual(inherited[field], source[field], field)
        self.assertEqual(inherited["seq_source"], "legacy_unverified")
        self.assertEqual(self.rejections("observe"), {"change_seq_unavailable": 1})
        with db.connect() as connection:
            dep = dict(connection.execute("SELECT * FROM answer_dependencies WHERE answer_message_id=?", (answer["id"],)).fetchone())
        self.assertEqual(dep["dependency_type"], "cache_reuse")
        for field in ("document_id", "chunk_id", "version", "chunk_digest", "locator", "tenant_id"):
            self.assertEqual(dep[field], source_deps[0][field])

    def test_enforce_legacy_rejects_then_new_generation_stays_unverified(self):
        self.seed_source()
        with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"}):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.model_calls, 2)
        self.assertEqual(self.row(answer["id"])["seq_source"], "legacy_unverified")
        self.assertEqual(self.rejections("enforce"), {"change_seq_unavailable": 1})

    def test_observe_nonfresh_never_improves_source_state_or_baseline(self):
        source_id, _, _ = self.seed_source()
        for state in ("pending_review", "invalid", "unknown"):
            with self.subTest(state=state), db.connect() as connection:
                connection.execute("UPDATE answer_freshness SET status=?,checked_change_seq=7 WHERE answer_message_id=?", (state, source_id))
            # Always mutate the original generated source, never a reuse copy.
            _, answer = self.ask()
            row = self.row(answer["id"])
            self.assertEqual((row["status"], row["checked_change_seq"], row["seq_source"]), (state, 7, "legacy_unverified"))

    def test_prior_reuse_cannot_hide_original_source_becoming_nonfresh(self):
        source_id, _, _ = self.seed_source(trusted=True)
        with patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})):
            _, reused = self.ask()
            self.assertTrue(reused["cache"]["hit"])
            with db.connect() as connection:
                connection.execute("UPDATE answer_freshness SET status='invalid' WHERE answer_message_id=?", (source_id,))
            with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"}):
                _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.rejections("enforce"), {"source_not_fresh": 1})

    def test_unready_protocol_never_grants_generated_verified(self):
        with db.connect() as connection:
            connection.execute("UPDATE knowledge_bases SET protocol_version=2,epoch=1,ready=0")
        with patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})):
            _, answer = self.ask()
        self.assertEqual(self.row(answer["id"])["seq_source"], "legacy_unverified")
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT ready FROM knowledge_bases").fetchone()[0], 0)

    def test_qualified_backfilled_compares_and_inherits(self):
        _, source, _ = self.seed_source(trusted=True, origin="backfilled")
        with (patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})),
              patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"})):
            _, answer = self.ask()
        self.assertTrue(answer["cache"]["hit"])
        self.assertEqual(self.row(answer["id"])["seq_source"], "backfilled")
        for field in cache_gate.INHERITED_FIELDS:
            self.assertEqual(self.row(answer["id"])[field], source[field])

    def test_backfilled_protocol_mismatch_rejects(self):
        source_id, _, _ = self.seed_source(trusted=True, origin="backfilled")
        with db.connect() as connection:
            connection.execute("UPDATE answer_freshness SET seq_protocol_version=1 WHERE answer_message_id=?", (source_id,))
        with (patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})),
              patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"})):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.rejections("enforce"), {"change_seq_unavailable": 1})

    def test_nonfresh_and_missing_dependencies_choose_source_not_fresh(self):
        source_id, _, _ = self.seed_source(trusted=True)
        with db.connect() as connection:
            connection.execute("UPDATE answer_freshness SET status='pending_review' WHERE answer_message_id=?", (source_id,))
            connection.execute("DELETE FROM answer_dependencies WHERE answer_message_id=?", (source_id,))
        with (patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})),
              patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"})):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.rejections("enforce"), {"source_not_fresh": 1})

    def test_no_original_dependencies_remains_hard_even_in_observe(self):
        source_id, _, _ = self.seed_source(trusted=True)
        with db.connect() as connection:
            connection.execute("DELETE FROM answer_dependencies WHERE answer_message_id=?", (source_id,))
        with patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.rejections("observe"), {"missing_dependency_snapshot": 1})

    def test_numeric_change_without_namespace_change_rejects(self):
        self.seed_source(trusted=True)
        with db.connect() as connection:
            connection.execute("UPDATE knowledge_bases SET change_seq=1 WHERE id='kb'")
        with (patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})),
              patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"})):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.rejections("enforce"), {"knowledge_changed_since_snapshot": 1})

    def test_core_write_failures_rollback_then_generate_not_partial_hit(self):
        self.seed_source()
        for table in ("answer_dependencies", "answer_freshness"):
            with self.subTest(table=table):
                with db.connect() as connection:
                    clause = "new.dependency_type='cache_reuse'" if table == "answer_dependencies" else "EXISTS(SELECT 1 FROM answer_dependencies d WHERE d.answer_message_id=new.answer_message_id AND d.dependency_type='cache_reuse')"
                    connection.execute(f"""
                        CREATE TRIGGER block_reuse BEFORE INSERT ON {table} WHEN {clause}
                        BEGIN SELECT RAISE(ABORT,'PRIVATE_CACHE_ERROR'); END
                    """)
                with self.assertLogs(test_cache.main.log, level="WARNING") as logs:
                    _, answer = self.ask()
                self.assertNotIn("cache", answer)
                self.assertNotIn("PRIVATE_CACHE_ERROR", " ".join(logs.output))
                with db.connect() as connection:
                    self.assertEqual([row[0] for row in connection.execute("SELECT dependency_type FROM answer_dependencies WHERE answer_message_id=?", (answer["id"],))], ["generated"])
                    self.assertEqual(connection.execute("SELECT count(*) FROM answer_freshness WHERE answer_message_id=?", (answer["id"],)).fetchone()[0], 1)
                    self.assertEqual(connection.execute("SELECT outcome FROM cache_events WHERE message_id=?", (answer["id"],)).fetchone()[0], "miss")
                    connection.execute("DROP TRIGGER block_reuse")

    def test_message_write_failure_is_real_sqlite_denial_then_generates(self):
        self.seed_source()
        original_connect = db.connect
        denied = []

        @contextmanager
        def guarded():
            with original_connect() as connection:
                def authorizer(action, table, column, *rest):
                    if action == sqlite3.SQLITE_UPDATE and table == "messages" and column == "status" and not denied:
                        denied.append(True)
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                connection.set_authorizer(authorizer)
                yield connection

        with patch.object(db, "connect", guarded), self.assertLogs(test_cache.main.log, level="WARNING"):
            _, answer = self.ask()
        self.assertEqual(denied, [True])
        self.assertNotIn("cache", answer)
        self.assertEqual(self.model_calls, 2)

    def test_commit_failure_rolls_back_cached_body_and_metadata_before_generation(self):
        self.seed_source()
        with db.connect() as connection:
            connection.execute("CREATE TABLE test_commit_parent(id INTEGER PRIMARY KEY)")
            connection.execute("""
                CREATE TABLE test_commit_deferred(
                    parent_id INTEGER REFERENCES test_commit_parent(id) DEFERRABLE INITIALLY DEFERRED)
            """)
            connection.execute("""
                CREATE TRIGGER fail_cache_commit AFTER INSERT ON answer_dependencies
                WHEN new.dependency_type='cache_reuse' BEGIN
                    INSERT INTO test_commit_deferred VALUES(-1);
                END
            """)
        # Statements succeed; the real SQLite COMMIT fails on the deferred FK.
        with self.assertLogs(test_cache.main.log, level="WARNING"):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.model_calls, 2)
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM test_commit_deferred").fetchone()[0], 0)
            self.assertEqual([row[0] for row in connection.execute("SELECT dependency_type FROM answer_dependencies WHERE answer_message_id=?", (answer["id"],))], ["generated"])

    def test_cache_id_alone_cannot_bind_a_different_payload_to_source(self):
        self.seed_source()
        with db.connect() as connection:
            row = connection.execute("SELECT id,payload FROM semantic_cache_entries").fetchone()
            payload = json.loads(row["payload"])
            payload["content"] = "PRIVATE_WRONG_CACHE_BODY"
            connection.execute("UPDATE semantic_cache_entries SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
        _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertNotIn("PRIVATE_WRONG_CACHE_BODY", answer["content"])
        self.assertEqual(self.rejections("observe"), {"missing_dependency_snapshot": 1})

    def test_protocol_read_failure_falls_back_without_exception(self):
        self.seed_source(trusted=True)
        original_connect = db.connect
        denied = []
        armed = []
        original_read = cache_gate.read_protocol

        def arm_protocol_read(connection, kb_id):
            armed.append(True)
            return original_read(connection, kb_id)  # actual SQLite query still runs/fails

        @contextmanager
        def guarded():
            with original_connect() as connection:
                def authorizer(action, table, column, *rest):
                    if action == sqlite3.SQLITE_READ and table == "knowledge_bases" and column == "change_seq" and armed and not denied:
                        denied.append(True)
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                connection.set_authorizer(authorizer)
                yield connection

        with (patch.object(db, "connect", guarded),
              patch.object(cache_gate, "read_protocol", side_effect=arm_protocol_read),
              patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})),
              patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"})):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.rejections("enforce"), {"change_seq_unavailable": 1})

    def test_observation_failure_does_not_block_both_modes(self):
        self.seed_source()
        with db.connect() as connection:
            connection.execute("""
                CREATE TRIGGER block_observation BEFORE INSERT ON cache_fallback_daily_counts
                WHEN new.metric_type='fallback' BEGIN SELECT RAISE(ABORT,'PRIVATE_OBSERVATION_ERROR'); END
            """)
        for enforce in ("false", "true"):
            with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": enforce}), self.assertLogs(observation.log, level="WARNING"):
                _, answer = self.ask()
            self.assertEqual(bool(answer.get("cache")), enforce == "false")
            self.assertTrue(answer["content"])

    def test_unknown_future_source_fails_closed_without_crashing(self):
        source_id, _, _ = self.seed_source(trusted=True)
        with db.connect() as connection:
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute("UPDATE answer_freshness SET seq_source='future_unknown_v3' WHERE answer_message_id=?", (source_id,))
        with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"}):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertEqual(self.rejections("enforce"), {"change_seq_unavailable": 1})


if __name__ == "__main__":
    unittest.main()

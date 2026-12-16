import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cache_observation as observation
import db


# a-step DDL, unchanged five-dimensional key; genuine old-fixture schema.
LEGACY_COUNTS = """
    CREATE TABLE cache_fallback_daily_counts (
        tenant_id TEXT NOT NULL DEFAULT 'local',bucket_date TEXT NOT NULL,kb_id TEXT NOT NULL,
        metric_type TEXT NOT NULL CHECK(metric_type IN ('lookup_attempt','candidate_hit','fallback')),
        reason_code TEXT NOT NULL,attempt_count INTEGER NOT NULL DEFAULT 0
            CHECK(typeof(attempt_count)='integer' AND attempt_count>=0),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        CHECK((metric_type IN ('lookup_attempt','candidate_hit') AND reason_code='none')
            OR (metric_type='fallback' AND reason_code IN ('missing_dependency_snapshot',
                'knowledge_changed_since_snapshot','change_seq_unavailable','change_seq_regressed','source_not_fresh'))),
        PRIMARY KEY(tenant_id,bucket_date,kb_id,metric_type,reason_code)
    ) WITHOUT ROWID
"""


class CacheGateMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.enterContext(patch.object(db, "DATA", self.data))

    def legacy(self):
        def old_observation(connection):
            connection.execute(LEGACY_COUNTS)
            connection.execute("CREATE INDEX cache_fallback_daily_expiry ON cache_fallback_daily_counts(bucket_date)")
            connection.execute("CREATE INDEX cache_fallback_daily_kb_date ON cache_fallback_daily_counts(tenant_id,kb_id,bucket_date)")
        with (patch.object(db, "_init_cache_gate_fields"),
              patch.object(db, "_init_cache_observation", side_effect=old_observation)):
            db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'test','unused','user')")
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','test','')")
            connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('room',1,'kb')")
            connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(2,'room','assistant','PRIVATE_ANSWER')")
            connection.execute("""
                INSERT INTO answer_freshness(answer_message_id,status,checked_change_seq,checked_at,reason_codes)
                VALUES(2,'fresh',0,'2026-11-18T00:00:00.000Z','[]')
            """)
            connection.execute("""
                INSERT INTO cache_fallback_daily_counts VALUES('local','2026-11-18','kb','lookup_attempt','none',7,'2026-11-18T01:00:00.000Z')
            """)

    def snapshot(self):
        with db.connect() as connection:
            schema = [tuple(row) for row in connection.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")]
            data = {table: [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]
                    for table in ("knowledge_bases", "answer_freshness", "cache_fallback_daily_counts")}
        return schema, data

    def loose_counts(self, mode=False):
        with db.connect() as connection:
            connection.execute("DROP TABLE cache_fallback_daily_counts")
            mode_sql = ",mode TEXT" if mode else ""
            connection.execute(f"""
                CREATE TABLE cache_fallback_daily_counts(
                    tenant_id TEXT,bucket_date TEXT,kb_id TEXT,metric_type TEXT,reason_code TEXT,
                    attempt_count INTEGER,updated_at TEXT{mode_sql})
            """)

    def insert_loose(self, connection, mode=None, with_mode=False):
        if with_mode:
            connection.execute("""
                INSERT INTO cache_fallback_daily_counts VALUES('local','2026-11-18','kb','lookup_attempt','none',2,'2026-11-18T00:00:00Z',?)
            """, (mode,))
        else:
            connection.execute("""
                INSERT INTO cache_fallback_daily_counts VALUES('local','2026-11-18','kb','lookup_attempt','none',2,'2026-11-18T00:00:00Z')
            """)

    def test_empty_database_creation_and_three_idempotent_runs(self):
        for _ in range(3):
            db.init()
        with db.connect() as connection:
            mode = next(row for row in connection.execute("PRAGMA table_info(cache_fallback_daily_counts)") if row["name"] == "mode")
            self.assertEqual((mode["notnull"], mode["dflt_value"]), (1, "'pre_b_gate'"))
            key = [row["name"] for row in sorted(connection.execute("PRAGMA table_info(cache_fallback_daily_counts)"), key=lambda row: row["pk"]) if row["pk"]]
            self.assertEqual(key, ["tenant_id", "bucket_date", "kb_id", "mode", "metric_type", "decision_kind", "reason_code"])
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_readonly_preflight_reports_missing_fields_without_ddl(self):
        self.legacy()
        before = self.snapshot()
        with db.connect() as connection:
            connection.execute("PRAGMA query_only=ON")
            report = db.preflight_cache_gate_schema(connection)
            self.assertEqual(connection.total_changes, 0)
            self.assertFalse(connection.in_transaction)
        self.assertFalse(report["blocking"])
        self.assertEqual(report["fields"]["answer_freshness"]["missing_columns"], ["seq_source", "seq_protocol_version", "seq_epoch"])
        self.assertEqual(report["fields"]["knowledge_bases"]["missing_columns"], ["protocol_version", "epoch", "ready"])
        self.assertEqual((report["mode"]["rows"], report["mode"]["conflicting_groups"]), (1, 0))
        self.assertFalse(report["mode"]["has_mode"])
        self.assertEqual(db.preflight_cache_gate_schema(), report)
        self.assertEqual(self.snapshot(), before)

    def test_legacy_upgrade_preserves_answers_sequences_counts_and_timestamps(self):
        self.legacy()
        original = self.snapshot()[1]
        for _ in range(3):
            db.init()
        current = self.snapshot()[1]
        for table, rows in original.items():
            self.assertEqual([{key: row[key] for key in rows[0]} for row in current[table]], rows)
        self.assertEqual(current["answer_freshness"][0]["seq_source"], "legacy_unverified")
        self.assertIsNone(current["answer_freshness"][0]["seq_protocol_version"])
        self.assertIsNone(current["answer_freshness"][0]["seq_epoch"])
        kb = current["knowledge_bases"][0]
        self.assertEqual((kb["protocol_version"], kb["epoch"], kb["ready"], kb["change_seq"]), (None, None, 0, 0))
        self.assertEqual(current["cache_fallback_daily_counts"][0]["mode"], "pre_b_gate")

    def test_current_schema_skips_table_swap_and_keeps_disabled_protocol(self):
        self.legacy()
        db.init()
        with db.connect() as connection:
            connection.execute("UPDATE knowledge_bases SET protocol_version=2,epoch=1,ready=0")
        before = self.snapshot()
        migrate = db._migrate_cache_observation_mode
        statements = []

        def traced(connection):
            connection.set_trace_callback(statements.append)
            migrate(connection)

        with patch.object(db, "_migrate_cache_observation_mode", side_effect=traced):
            db.init()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(any(sql.startswith("DROP TABLE") for sql in statements))

    def test_new_mode_rows_coexist_and_old_writer_stays_pre_b(self):
        db.init()
        instant = datetime(2026, 11, 18, 8, tzinfo=timezone.utc)
        with db.connect() as connection:
            for mode, count in (("observe", 3), ("enforce", 5)):
                connection.execute("""
                    INSERT INTO cache_fallback_daily_counts(bucket_date,kb_id,mode,metric_type,reason_code,attempt_count)
                    VALUES('2026-11-18','kb',?,'lookup_attempt','none',?)
                """, (mode, count))
            self.assertTrue(observation.record_metric(connection, "kb", "lookup_attempt", now=instant, mode="pre_b_gate", decision_kind="unknown"))
            self.assertTrue(observation.record_metric(connection, "kb", "lookup_attempt", now=instant, mode="pre_b_gate", decision_kind="unknown"))
            rows = connection.execute("SELECT mode,attempt_count FROM cache_fallback_daily_counts ORDER BY mode").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("enforce", 5), ("observe", 3), ("pre_b_gate", 2)])

    def test_mode_conflict_stops_all_ddl_and_keeps_original_rows(self):
        self.legacy()
        self.loose_counts()
        with db.connect() as connection:
            self.insert_loose(connection)
            self.insert_loose(connection)
        before = self.snapshot()
        report = db.preflight_cache_gate_schema()
        self.assertEqual((report["mode"]["conflicting_groups"], report["mode"]["conflicting_rows"], report["mode"]["excess_rows"]), (1, 2, 1))
        with self.assertRaises(db.CacheGateMigrationConflict) as caught:
            db.init()
        self.assertEqual(caught.exception.report, report)
        self.assertNotIn("PRIVATE_ANSWER", str(caught.exception))
        self.assertEqual(self.snapshot(), before)

    def test_null_mode_mapping_conflict_is_not_silently_merged(self):
        self.legacy()
        self.loose_counts(mode=True)
        with db.connect() as connection:
            self.insert_loose(connection, mode=None, with_mode=True)
            self.insert_loose(connection, mode="pre_b_gate", with_mode=True)
        report = db.preflight_cache_gate_schema()
        self.assertEqual(report["mode"]["null_mode_rows"], 1)
        self.assertEqual(report["mode"]["conflicting_groups"], 1)
        with self.assertRaises(db.CacheGateMigrationConflict):
            db.init()

    def test_single_null_historical_mode_is_copied_without_changing_count(self):
        self.legacy()
        self.loose_counts(mode=True)
        with db.connect() as connection:
            self.insert_loose(connection, with_mode=True)
        db.init()
        with db.connect() as connection:
            self.assertEqual(tuple(connection.execute("SELECT mode,attempt_count FROM cache_fallback_daily_counts").fetchone()), ("pre_b_gate", 2))

    def test_invalid_mode_is_observable_without_echoing_its_value(self):
        self.legacy()
        self.loose_counts(mode=True)
        with db.connect() as connection:
            self.insert_loose(connection, mode="PRIVATE_INVALID_MODE", with_mode=True)
        report = db.preflight_cache_gate_schema()
        self.assertEqual(report["mode"]["invalid_mode_rows"], 1)
        with self.assertRaises(db.CacheGateMigrationConflict) as caught:
            db.init()
        self.assertNotIn("PRIVATE_INVALID_MODE", str(caught.exception))

    def test_table_swap_and_field_addition_failure_roll_back_together(self):
        self.legacy()
        before = self.snapshot()
        fields = db._init_cache_gate_fields

        def interrupted(connection):
            fields(connection)
            raise RuntimeError("after_field_ddl")

        with patch.object(db, "_init_cache_gate_fields", side_effect=interrupted), self.assertRaises(RuntimeError):
            db.init()
        self.assertEqual(self.snapshot(), before)
        with db.connect() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='cache_fallback_daily_counts_v2'").fetchone())
        db.init()

    def test_explicit_indexes_triggers_and_counts_survive_without_replaying_trigger(self):
        self.legacy()
        with db.connect() as connection:
            connection.execute("CREATE TABLE metric_test_audit(n INTEGER)")
            connection.execute("CREATE INDEX metric_test_index ON cache_fallback_daily_counts(updated_at)")
            connection.execute("""
                CREATE TRIGGER metric_test_trigger AFTER INSERT ON cache_fallback_daily_counts
                BEGIN INSERT INTO metric_test_audit VALUES(new.attempt_count); END
            """)
        db.init()
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM metric_test_audit").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('metric_test_index','metric_test_trigger')").fetchone()[0], 2)
            observation.record_metric(connection, "new-kb", "lookup_attempt", mode="pre_b_gate", decision_kind="unknown")
            self.assertEqual(connection.execute("SELECT count(*) FROM metric_test_audit").fetchone()[0], 1)

    def test_field_constraints_and_backfilled_storage_without_trust_assignment(self):
        self.legacy()
        db.init()
        with db.connect() as connection:
            for source in ("legacy_unverified", "generated_verified", "backfilled"):
                connection.execute("UPDATE answer_freshness SET seq_source=?", (source,))
            for sql in ("UPDATE answer_freshness SET seq_source='invalid'", "UPDATE answer_freshness SET seq_epoch=0",
                        "UPDATE knowledge_bases SET epoch=0", "UPDATE knowledge_bases SET ready=2",
                        "UPDATE knowledge_bases SET protocol_version='invalid'"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(sql)
            self.assertEqual(connection.execute("SELECT ready FROM knowledge_bases").fetchone()[0], 0)

    def test_forward_unknown_source_is_reported_and_preserved(self):
        self.legacy()
        with db.connect() as connection:
            connection.execute("ALTER TABLE answer_freshness ADD COLUMN seq_source TEXT")
            connection.execute("UPDATE answer_freshness SET seq_source='future_unknown_v3'")
        report = db.preflight_cache_gate_schema()
        self.assertFalse(report["blocking"])
        self.assertEqual(report["fields"]["answer_freshness"]["unknown_source_answer_ids"], [2])
        db.init()
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT seq_source FROM answer_freshness").fetchone()[0], "future_unknown_v3")

    def test_mode_aware_cleanup_still_deletes_no_more_than_200_rows(self):
        db.init()
        now = datetime(2026, 11, 18, 8, tzinfo=timezone.utc)
        old = (now - timedelta(days=90)).date().isoformat()
        with db.connect() as connection:
            for number in range(70):
                for mode in ("pre_b_gate", "observe", "enforce"):
                    connection.execute("""
                        INSERT INTO cache_fallback_daily_counts(bucket_date,kb_id,mode,metric_type,reason_code)
                        VALUES(?, ?, ?, 'lookup_attempt','none')
                    """, (old, f"kb-{number}", mode))
            self.assertEqual(observation.prune_expired(connection, now=now), 200)
            self.assertEqual(connection.execute("SELECT count(*) FROM cache_fallback_daily_counts").fetchone()[0], 10)
            self.assertEqual(observation.prune_expired(connection, now=now), 10)

    def test_preflight_rechecks_under_write_lock_before_any_schema_mutation(self):
        self.legacy()
        preflight = db.preflight_cache_gate_schema
        calls = []

        def checked(connection=None):
            self.assertTrue(connection.in_transaction)
            self.assertNotIn("ready", {row[1] for row in connection.execute("PRAGMA table_info(knowledge_bases)")})
            calls.append(1)
            return preflight(connection)

        with patch.object(db, "preflight_cache_gate_schema", side_effect=checked):
            db.init()
        self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()

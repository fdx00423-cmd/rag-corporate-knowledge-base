import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cache_observation as observation
import db
import test_cache


class CacheObservationPrimitiveTests(unittest.TestCase):
    now = datetime(2026, 11, 18, 8, tzinfo=timezone.utc)

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(directory.name)))
        db.init()

    def test_absent_table_created_then_repeat_migration_preserves_counts(self):
        with db.connect() as connection:
            connection.execute("DROP TABLE cache_fallback_daily_counts")
        for _ in range(3):
            db.init()
        with db.connect() as connection:
            self.assertTrue(observation.record_metric(connection, "kb", "lookup_attempt", now=self.now, mode="pre_b_gate", decision_kind="unknown"))
        for _ in range(3):
            db.init()
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT attempt_count FROM cache_fallback_daily_counts").fetchone()[0], 1)

    def test_new_schema_failure_rolls_back_its_table_and_indexes(self):
        with db.connect() as connection:
            connection.execute("DROP TABLE cache_fallback_daily_counts")
        init_observation = db._init_cache_observation

        def interrupted(connection):
            init_observation(connection)
            raise RuntimeError("schema_interrupted")

        with patch.object(db, "_init_cache_observation", side_effect=interrupted), self.assertRaises(RuntimeError):
            db.init()
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE 'cache_fallback_daily%'").fetchone()[0], 0)

    def test_null_context_aggregates_under_reserved_sentinel(self):
        with db.connect() as connection:
            for _ in range(3):
                self.assertTrue(observation.record_metric(connection, None, "lookup_attempt", now=self.now, mode="pre_b_gate", decision_kind="unknown"))
            rows = connection.execute("SELECT kb_id,attempt_count FROM cache_fallback_daily_counts").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("__unknown__", 3)])
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    INSERT INTO cache_fallback_daily_counts(bucket_date,kb_id,metric_type,reason_code)
                    VALUES('2026-11-18',NULL,'lookup_attempt','none')
                """)

    def test_all_reason_codes_and_scope_dimensions_aggregate(self):
        with db.connect() as connection:
            for reason in observation.FALLBACK_REASONS:
                for _ in range(2):
                    self.assertTrue(observation.record_fallback(connection, "kb", reason, now=self.now, mode="pre_b_gate", decision_kind="unknown"))
            self.assertTrue(observation.record_metric(connection, "other", "lookup_attempt", now=self.now, mode="pre_b_gate", decision_kind="unknown"))
            self.assertEqual(connection.execute("SELECT count(*) FROM cache_fallback_daily_counts WHERE kb_id='kb'").fetchone()[0], 5)
            self.assertEqual(connection.execute("SELECT sum(attempt_count) FROM cache_fallback_daily_counts WHERE metric_type='fallback'").fetchone()[0], 10)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    INSERT INTO cache_fallback_daily_counts(bucket_date,kb_id,metric_type,reason_code)
                    VALUES('2026-11-18','kb','fallback','invalid_reason')
                """)

    def test_shanghai_midnight_buckets_and_utc_updated_at(self):
        before = datetime(2026, 11, 18, 15, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc)
        with db.connect() as connection:
            observation.record_metric(connection, "kb", "lookup_attempt", now=before, mode="pre_b_gate", decision_kind="unknown")
            observation.record_metric(connection, "kb", "lookup_attempt", now=after, mode="pre_b_gate", decision_kind="unknown")
            rows = connection.execute("SELECT bucket_date,updated_at FROM cache_fallback_daily_counts ORDER BY bucket_date").fetchall()
            self.assertEqual([tuple(row) for row in rows], [
                ("2026-11-18", "2026-11-18T15:59:00.000Z"),
                ("2026-11-19", "2026-11-18T16:00:00.000Z"),
            ])

    def test_91_days_retain_today_and_previous_89_days(self):
        with db.connect() as connection:
            for offset in range(91):
                observation.record_metric(connection, "kb", "lookup_attempt", now=self.now - timedelta(days=offset), mode="pre_b_gate", decision_kind="unknown")
            self.assertEqual(observation.prune_expired(connection, now=self.now), 1)
            rows = connection.execute("SELECT bucket_date FROM cache_fallback_daily_counts ORDER BY bucket_date").fetchall()
            today = self.now.astimezone(observation.SHANGHAI).date()
            self.assertEqual(len(rows), 90)
            self.assertEqual(rows[0][0], (today - timedelta(days=89)).isoformat())
            self.assertEqual(rows[-1][0], today.isoformat())

    def test_cleanup_index_and_batch_limit_200(self):
        with db.connect() as connection:
            for number in range(405):
                observation.record_metric(connection, f"kb-{number}", "lookup_attempt", now=self.now - timedelta(days=90), mode="pre_b_gate", decision_kind="unknown")
            observation.record_metric(connection, "current", "lookup_attempt", now=self.now, mode="pre_b_gate", decision_kind="unknown")
            plan = connection.execute("EXPLAIN QUERY PLAN " + observation.CLEANUP_SQL, ("2026-01-01",)).fetchall()
            self.assertTrue(any("cache_fallback_daily_expiry" in row[3] and "SEARCH" in row[3] for row in plan), plan)
            self.assertEqual([observation.prune_expired(connection, now=self.now) for _ in range(4)], [200, 200, 5, 0])
            self.assertEqual(connection.execute("SELECT kb_id FROM cache_fallback_daily_counts").fetchone()[0], "current")

    def test_each_metric_failure_preserves_outer_transaction_and_normal_answer(self):
        # All three primitive failures are exercised, including the reserved
        # fallback hook. This does not pretend production already has a gate.
        with db.connect() as connection:
            connection.execute("CREATE TABLE normal_answers(id INTEGER PRIMARY KEY,content TEXT)")
        for metric in ("lookup_attempt", "candidate_hit", "fallback"):
            with self.subTest(metric=metric), db.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("""
                    CREATE TEMP TRIGGER block_metric BEFORE INSERT ON cache_fallback_daily_counts
                    BEGIN SELECT RAISE(ABORT,'PRIVATE_SQL_ERROR'); END
                """)
                connection.execute("INSERT INTO normal_answers(content) VALUES('before')")
                with self.assertLogs(observation.log, level="WARNING") as logs:
                    reason = "missing_dependency_snapshot" if metric == "fallback" else "none"
                    if metric == "fallback":
                        success = observation.record_fallback(connection, "kb", reason, now=self.now, mode="pre_b_gate", decision_kind="unknown")
                    else:
                        success = observation.record_metric(connection, "kb", metric, reason, now=self.now, mode="pre_b_gate", decision_kind="unknown")
                self.assertFalse(success)
                self.assertTrue(connection.in_transaction)
                connection.execute("INSERT INTO normal_answers(content) VALUES('normal-answer')")
                self.assertNotIn("PRIVATE_SQL_ERROR", " ".join(logs.output))
                self.assertIn(f"metric_type={metric} reason_code={reason} kb_id=kb error_code=metric_write_failed", logs.output[0])
                connection.execute("DROP TRIGGER block_metric")
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM normal_answers WHERE content='normal-answer'").fetchone()[0], 3)

    def test_savepoint_does_not_commit_outer_core_transaction(self):
        with db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.assertTrue(observation.record_metric(connection, "kb", "candidate_hit", now=self.now, mode="pre_b_gate", decision_kind="unknown"))
            connection.rollback()
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM cache_fallback_daily_counts").fetchone()[0], 0)

    def test_failed_cleanup_is_isolated_from_successful_counter(self):
        with db.connect() as connection:
            observation.record_metric(connection, "kb", "lookup_attempt", now=self.now - timedelta(days=90), mode="pre_b_gate", decision_kind="unknown")
            connection.execute("""
                CREATE TEMP TRIGGER block_cleanup BEFORE DELETE ON cache_fallback_daily_counts
                BEGIN SELECT RAISE(ABORT,'PRIVATE_CLEANUP_ERROR'); END
            """)
            with self.assertLogs(observation.log, level="WARNING") as logs:
                self.assertIsNone(observation.prune_expired(connection, "kb", now=self.now))
            self.assertNotIn("PRIVATE_CLEANUP_ERROR", " ".join(logs.output))
            self.assertTrue(observation.record_metric(connection, "kb", "candidate_hit", now=self.now, mode="pre_b_gate", decision_kind="unknown"))


class CacheObservationCallTests(unittest.TestCase):
    # Reuse the supplied cache integration fixture without inheriting/re-running
    # its seven test methods. b assertions preserve counts and add exact mode/rejections.
    quote = test_cache.CacheTests.quote
    question = test_cache.CacheTests.question
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call
    ask = test_cache.CacheTests.ask

    def counters(self):
        with db.connect() as connection:
            return {(row["mode"], row["metric_type"], row["decision_kind"]): row["count"] for row in connection.execute("""
                SELECT mode,metric_type,decision_kind,sum(attempt_count) AS count FROM cache_fallback_daily_counts GROUP BY mode,metric_type,decision_kind
            """)}

    def test_one_miss_counts_only_one_attempt(self):
        self.ask()
        # Before: {'lookup_attempt': 1}; now explicit observe bucket, same count.
        self.assertEqual(self.counters(), {("observe", "lookup_attempt", "unknown"): 1})

    def test_candidate_counts_after_lookup_and_null_cache_kb_uses_request_scope(self):
        self.ask()
        with db.connect() as connection:
            # New entries have a KB ID. Simulate an existing legacy entry with no ID.
            connection.execute("UPDATE semantic_cache_entries SET kb_id=NULL")
            self.assertIsNone(connection.execute("SELECT kb_id FROM semantic_cache_entries").fetchone()[0])
        _, hit = self.ask()
        self.assertTrue(hit["cache"]["hit"])
        # Before: attempt=2,candidate=1. Preserve both; ADD exact would-reject=1
        # because the unchanged legacy source is now observed by the b gate.
        self.assertEqual(self.counters(), {("observe", "lookup_attempt", "unknown"): 2,
                                          ("observe", "candidate_hit", "unknown"): 1, ("observe", "fallback", "soft"): 1})
        with db.connect() as connection:
            self.assertEqual([row[0] for row in connection.execute("SELECT DISTINCT kb_id FROM cache_fallback_daily_counts")], ["kb"])

    def test_attempt_and_candidate_failures_do_not_block_sse_answers(self):
        self.ask()
        for metric in ("lookup_attempt", "candidate_hit"):
            with self.subTest(metric=metric):
                with db.connect() as connection:
                    connection.execute(f"""
                        CREATE TRIGGER block_metric BEFORE INSERT ON cache_fallback_daily_counts
                        WHEN new.metric_type='{metric}' BEGIN SELECT RAISE(ABORT,'PRIVATE_SQL_ERROR'); END
                    """)
                with self.assertLogs(observation.log, level="WARNING"):
                    _, hit = self.ask()
                self.assertTrue(hit["cache"]["hit"])
                with db.connect() as connection:
                    connection.execute("DROP TRIGGER block_metric")

    def test_reserved_fallback_failure_then_normal_generation(self):
        # Preserve a-step primitive failure regression. Actual b gate fallback
        # failures are covered by test_cache_gate, not mocked into this request.
        with db.connect() as connection:
            connection.execute("""
                CREATE TRIGGER block_fallback BEFORE INSERT ON cache_fallback_daily_counts
                WHEN new.metric_type='fallback' BEGIN SELECT RAISE(ABORT,'PRIVATE_SQL_ERROR'); END
            """)
            with self.assertLogs(observation.log, level="WARNING"):
                self.assertFalse(observation.record_fallback(connection, "kb", "missing_dependency_snapshot", mode="pre_b_gate", decision_kind="unknown"))
        _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertTrue(answer["content"])
        # Before: {'lookup_attempt': 1}; explicit observe bucket, same count.
        self.assertEqual(self.counters(), {("observe", "lookup_attempt", "unknown"): 1})

    def test_independent_failure_skews_candidate_ratio_as_documented(self):
        self.ask()
        with db.connect() as connection:
            connection.execute("""
                CREATE TRIGGER block_candidate BEFORE INSERT ON cache_fallback_daily_counts
                WHEN new.metric_type='candidate_hit' BEGIN SELECT RAISE(ABORT,'PRIVATE_SQL_ERROR'); END
            """)
        with self.assertLogs(observation.log, level="WARNING"):
            _, answer = self.ask()
        self.assertTrue(answer["cache"]["hit"])
        # Before: attempt=2, candidate absent. Both facts retained; ADD exact
        # would-reject=1, never hide it by filtering fallback rows away.
        self.assertEqual(self.counters(), {("observe", "lookup_attempt", "unknown"): 2,
                                          ("observe", "fallback", "soft"): 1})


if __name__ == "__main__":
    unittest.main()

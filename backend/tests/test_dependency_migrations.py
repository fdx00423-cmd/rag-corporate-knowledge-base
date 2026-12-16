import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import db


# Exact v1 contract from round 1. The old key permitted multiple locators/types
# for one answer/chunk/version; none of these rows may be silently discarded.
LEGACY_DEPENDENCIES = """
    CREATE TABLE answer_dependencies (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL DEFAULT 'local',
        answer_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        document_id TEXT NOT NULL,
        chunk_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version >= 1),
        chunk_digest TEXT NOT NULL,
        locator TEXT NOT NULL,
        dependency_type TEXT NOT NULL DEFAULT 'citation'
            CHECK(dependency_type IN ('citation','retrieval')),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE(tenant_id, answer_message_id, document_id, chunk_id, version, locator, dependency_type)
    )
"""


class DependencyMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.enterContext(patch.object(db, "DATA", self.data))

    def seed(self, legacy=True):
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'test','unused','user')")
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','test','')")
            connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('room',1,'kb')")
            connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(2,'room','assistant','PRIVATE_ANSWER')")
            connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(4,'room','assistant','PRIVATE_ANSWER')")
            if legacy:
                connection.execute("DROP TABLE answer_dependencies")
                connection.execute(LEGACY_DEPENDENCIES)
                connection.execute("CREATE INDEX answer_dependencies_source ON answer_dependencies(tenant_id,document_id,version)")

    def insert(self, connection, *, answer=2, chunk="chunk", locator="PRIVATE_LOCATOR", kind="citation", version=1):
        connection.execute("""
            INSERT INTO answer_dependencies(answer_message_id,document_id,chunk_id,version,chunk_digest,
                                            locator,dependency_type,created_at)
            VALUES(?,'deleted-source',?,?,'PRIVATE_DIGEST',?,?,'2026-01-01T00:00:00.000Z')
        """, (answer, chunk, version, locator, kind))

    def snapshot(self):
        with db.connect() as connection:
            schema = [tuple(row) for row in connection.execute("""
                SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name
            """)]
            dependencies = [dict(row) for row in connection.execute("SELECT * FROM answer_dependencies ORDER BY id")]
            return schema, dependencies

    def test_preflight_without_table_is_read_only(self):
        with db.connect() as connection:
            connection.execute("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")
        before = (self.data / "app.sqlite3").read_bytes()
        report = db.preflight_answer_dependencies()
        self.assertEqual(report, {"table_exists": False, "conflicting_groups": 0,
                                  "conflicting_rows": 0, "excess_rows": 0, "answers": []})
        self.assertEqual((self.data / "app.sqlite3").read_bytes(), before)
        with db.connect() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone())

    def test_preflight_missing_database_never_creates_one(self):
        with self.assertRaises(sqlite3.OperationalError):
            db.preflight_answer_dependencies()
        self.assertEqual(list(self.data.iterdir()), [])

    def test_preflight_reports_all_conflicting_answers_and_counts_only(self):
        self.seed()
        with db.connect() as connection:
            for locator in ("PRIVATE_A", "PRIVATE_B", "PRIVATE_C"):
                self.insert(connection, locator=locator)
            self.insert(connection, chunk="other", locator="PRIVATE_A")
            self.insert(connection, chunk="other", locator="PRIVATE_B", kind="retrieval")
            self.insert(connection, answer=4, locator="PRIVATE_A")
            self.insert(connection, answer=4, locator="PRIVATE_B")
            self.insert(connection, answer=4, chunk="nonconflicting")
        before = self.snapshot()
        with db.connect() as connection:
            connection.execute("PRAGMA query_only=ON")
            self.assertFalse(connection.in_transaction)
            report = db.preflight_answer_dependencies(connection)
            self.assertFalse(connection.in_transaction)
            self.assertEqual(connection.total_changes, 0)
        self.assertEqual(report, {
            "table_exists": True, "conflicting_groups": 3, "conflicting_rows": 7, "excess_rows": 4,
            "answers": [
                {"answer_message_id": 2, "conflicting_groups": 2, "conflicting_rows": 5, "excess_rows": 3},
                {"answer_message_id": 4, "conflicting_groups": 1, "conflicting_rows": 2, "excess_rows": 1},
            ],
        })
        self.assertNotIn("PRIVATE", json.dumps(report))
        self.assertEqual(self.snapshot(), before)

    def test_conflicts_abort_init_before_schema_or_data_changes(self):
        self.seed()
        with db.connect() as connection:
            self.insert(connection)
            self.insert(connection, kind="retrieval")
            # init would normally recreate this index; conflict must stop it first.
            connection.execute("DROP INDEX semantic_cache_expiry")
        before = self.snapshot()
        with patch.object(db, "_init_freshness", wraps=db._init_freshness) as migrate:
            with self.assertRaises(db.DependencyMigrationConflict) as caught:
                db.init()
            migrate.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        report = json.loads(str(caught.exception))
        self.assertEqual(report["error_code"], "dependency_migration_conflict")
        self.assertEqual(report["answers"][0]["answer_message_id"], 2)
        self.assertEqual(report["conflicting_rows"], 2)
        self.assertEqual(report["excess_rows"], 1)
        self.assertNotIn("PRIVATE", str(caught.exception))
        self.assertEqual(caught.exception.report, db.preflight_answer_dependencies())

    def test_clean_upgrade_keeps_every_column_id_index_and_trigger(self):
        self.seed()
        with db.connect() as connection:
            self.insert(connection, kind="citation")
            self.insert(connection, answer=4, chunk="other", kind="retrieval")
            connection.execute("UPDATE answer_dependencies SET id=42 WHERE answer_message_id=2")
            connection.execute("CREATE INDEX dependency_digest_test ON answer_dependencies(chunk_digest)")
            connection.execute("CREATE TABLE dependency_insert_counts(id INTEGER PRIMARY KEY)")
            connection.execute("""
                CREATE TRIGGER dependency_insert_test AFTER INSERT ON answer_dependencies BEGIN
                    INSERT INTO dependency_insert_counts(id) VALUES(new.id);
                END
            """)
        original_rows = self.snapshot()[1]
        self.assertEqual(db.preflight_answer_dependencies()["conflicting_groups"], 0)
        for _ in range(3):
            db.init()
        self.assertEqual(self.snapshot()[1], original_rows)
        with db.connect() as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
            self.assertTrue({"answer_dependencies_source", "dependency_digest_test", "dependency_insert_test"} <= names)
            self.assertNotIn("answer_dependencies_v2", names)
            # Rebuilding must not replay the source table's insertion trigger.
            self.assertEqual(connection.execute("SELECT count(*) FROM dependency_insert_counts").fetchone()[0], 0)
            self.insert(connection, chunk="after-upgrade", kind="generated")
            self.assertEqual(connection.execute("SELECT id FROM dependency_insert_counts").fetchone()[0], 43)

    def test_new_types_and_new_unique_key_are_enforced_by_sqlite(self):
        self.seed()
        db.init()
        with db.connect() as connection:
            for number, kind in enumerate(("citation", "retrieval", "generated", "cache_reuse", "history_backfill")):
                self.insert(connection, chunk=f"chunk-{number}", kind=kind)
            with self.assertRaises(sqlite3.IntegrityError):
                self.insert(connection, chunk="bad", kind="unsupported")
            with self.assertRaises(sqlite3.IntegrityError):
                self.insert(connection, chunk="chunk-2", locator="DIFFERENT", kind="cache_reuse")
            self.insert(connection, chunk="chunk-2", version=2, kind="generated")
            self.insert(connection, answer=4, chunk="chunk-2", kind="generated")

    def test_empty_new_database_already_has_target_schema(self):
        self.seed(legacy=False)
        with db.connect() as connection:
            self.insert(connection, kind="cache_reuse")
            with self.assertRaises(sqlite3.IntegrityError):
                self.insert(connection, kind="history_backfill", locator="DIFFERENT")
        before = self.snapshot()
        db.init()
        self.assertEqual(self.snapshot(), before)

    def test_failure_after_table_swap_rolls_back_whole_init(self):
        self.seed()
        with db.connect() as connection:
            self.insert(connection)
            connection.execute("DROP INDEX semantic_cache_expiry")
        before = self.snapshot()
        migrate = db._migrate_answer_dependencies

        def interrupted(connection):
            migrate(connection)
            raise RuntimeError("migration_interrupted")

        with patch.object(db, "_migrate_answer_dependencies", side_effect=interrupted):
            with self.assertRaises(RuntimeError):
                db.init()
        self.assertEqual(self.snapshot(), before)
        db.init()
        with db.connect() as connection:
            self.insert(connection, chunk="new", kind="history_backfill")

    def test_migration_rechecks_after_an_earlier_clean_preflight(self):
        self.seed()
        with db.connect() as connection:
            self.insert(connection)
        self.assertEqual(db.preflight_answer_dependencies()["conflicting_groups"], 0)
        with db.connect() as connection:
            self.insert(connection, locator="LATER_LOCATOR")
        with self.assertRaises(db.DependencyMigrationConflict):
            db.init()

    def test_init_holds_immediate_transaction_across_preflight_and_ddl(self):
        self.seed()
        statements = []
        preflight = db.preflight_answer_dependencies

        def traced(connection=None):
            self.assertTrue(connection.in_transaction)
            connection.set_trace_callback(statements.append)
            # Competing writers cannot alter dependencies between check and swap.
            with closing(sqlite3.connect(self.data / "app.sqlite3", timeout=0)) as competing:
                with self.assertRaises(sqlite3.OperationalError):
                    competing.execute("BEGIN IMMEDIATE")
            return preflight(connection)

        with patch.object(db, "preflight_answer_dependencies", side_effect=traced):
            db.init()
        self.assertTrue(statements[0].lstrip().startswith("SELECT 1 FROM sqlite_master"))
        commits = [index for index, sql in enumerate(statements) if sql == "COMMIT"]
        self.assertEqual(commits, [len(statements) - 1])
        self.assertTrue(any(sql.startswith("DROP TABLE answer_dependencies") for sql in statements))

    def test_message_delete_cascade_and_missing_source_preservation(self):
        self.seed()
        with db.connect() as connection:
            self.insert(connection)
        db.init()
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM answer_dependencies").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM documents").fetchone()[0], 0)
            connection.execute("DELETE FROM messages WHERE id=2")
            self.assertEqual(connection.execute("SELECT count(*) FROM answer_dependencies").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()

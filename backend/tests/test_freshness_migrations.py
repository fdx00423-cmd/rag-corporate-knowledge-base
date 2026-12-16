import hashlib
import importlib
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import db
import freshness
import migrate_document_digest


class FreshnessMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.enterContext(patch.object(db, "DATA", self.data))

    def seed(self):
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'member','unused','user')")
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','test','')")
            connection.execute("INSERT INTO documents(id,kb_id,filename,content) VALUES('doc','kb','a.txt',?)", (b"source",))
            connection.execute("""
                INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                VALUES('chunk','doc',1,'{"start":0,"end":6}','source',?)
            """, (self.digest(),))
            connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('room',1,'kb')")
            connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(1,'room','user','question')")
            connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(2,'room','assistant','answer')")

    @staticmethod
    def digest():
        return hashlib.sha256(b"source").hexdigest()

    def event(self, connection, **overrides):
        values = dict(kb_id="kb", document_id="doc", change_type="document_added",
                      prev_version_hash=freshness.ABSENT_VERSION_HASH,
                      new_version_hash=freshness.version_hash(1, self.digest(), "shared", 0),
                      new_version=1)
        values.update(overrides)
        return freshness.record_change(connection, **values)

    def dependency(self, connection, chunk_id="chunk"):
        connection.execute("""
            INSERT INTO answer_dependencies(answer_message_id,document_id,chunk_id,version,chunk_digest,locator)
            VALUES(2,'doc',?,1,?,'{"start":0,"end":6}')
        """, (chunk_id, self.digest()))

    def legacy_database(self):
        # These are the pre-freshness table definitions from the supplied db.py.
        with db.connect() as connection:
            connection.executescript("""
                CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,role TEXT NOT NULL CHECK(role IN ('admin','user')));
                CREATE TABLE knowledge_bases(id TEXT PRIMARY KEY,name TEXT NOT NULL,
                    description TEXT NOT NULL,deleting INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE documents(id TEXT PRIMARY KEY,
                    kb_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
                    filename TEXT NOT NULL,content BLOB NOT NULL,status TEXT NOT NULL DEFAULT 'queued',
                    error TEXT,chunk_count INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE semantic_cache_entries(id TEXT PRIMARY KEY,namespace TEXT NOT NULL,
                    query_fingerprint TEXT NOT NULL,semantic_fingerprint TEXT NOT NULL,guard TEXT NOT NULL,
                    embedding TEXT NOT NULL,payload TEXT NOT NULL,tokens INTEGER NOT NULL,
                    token_basis TEXT NOT NULL,created_at REAL NOT NULL,expires_at REAL NOT NULL);
                INSERT INTO users VALUES(1,'legacy','hash','user');
                INSERT INTO knowledge_bases VALUES('kb','legacy kb','description',0);
                INSERT INTO documents VALUES('doc','kb','legacy.txt',X'616263','queued',NULL,0);
                INSERT INTO semantic_cache_entries VALUES('old','opaque-hash','q','s','{}','[]','{}',1,'estimated',1,2);
            """)
        migrate_document_digest.migrate_sqlite(self.data / "app.sqlite3")

    def test_empty_database_schema_defaults_and_no_automatic_backfill(self):
        self.seed()
        with db.connect() as connection:
            tables = {row["name"] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"knowledge_changes", "answer_dependencies", "answer_freshness", "freshness_review_tasks",
                             "freshness_review_task_items", "document_versions", "document_version_chunks",
                             "freshness_migration_progress"} <= tables)
            row = connection.execute("SELECT tenant_id,change_seq FROM knowledge_bases").fetchone()
            self.assertEqual(tuple(row), ("local", 0))
            self.assertEqual(connection.execute("SELECT change_revision FROM documents").fetchone()[0], 0)
            self.dependency(connection)
            connection.execute("INSERT INTO answer_freshness(answer_message_id) VALUES(2)")
            for table in ("answer_dependencies", "answer_freshness"):
                self.assertEqual(connection.execute(f"SELECT tenant_id FROM {table}").fetchone()[0], "local")
            self.assertEqual(connection.execute("SELECT status FROM answer_freshness").fetchone()[0], "unknown")
            for table in ("knowledge_changes", "freshness_review_tasks", "freshness_migration_progress"):
                self.assertEqual(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_legacy_upgrade_is_repeatable_and_keeps_cache_unassigned(self):
        self.legacy_database()
        with db.connect() as connection:
            originals = {table: dict(connection.execute(f"SELECT * FROM {table}").fetchone())
                         for table in ("users", "knowledge_bases", "documents", "semantic_cache_entries")}
        for _ in range(3):
            db.init()
        with db.connect() as connection:
            for table, original in originals.items():
                current = dict(connection.execute(f"SELECT * FROM {table}").fetchone())
                self.assertEqual({key: current[key] for key in original}, original)
            old = connection.execute("SELECT tenant_id,kb_id FROM semantic_cache_entries WHERE id='old'").fetchone()
            self.assertEqual(tuple(old), ("local", None))
            self.assertEqual(connection.execute("SELECT tenant_id,change_seq FROM knowledge_bases").fetchone()[:], ("local", 0))
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_freshness_migration_failure_rolls_back_columns_and_tables(self):
        self.legacy_database()
        migrate = db._init_freshness

        def fail_after_ddl(connection):
            migrate(connection)
            raise RuntimeError("migration_failed")

        with patch.object(db, "_init_freshness", side_effect=fail_after_ddl):
            with self.assertRaises(RuntimeError):
                db.init()
        with db.connect() as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(knowledge_bases)")}
            self.assertNotIn("tenant_id", columns)
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_changes'").fetchone())
            self.assertEqual(connection.execute("SELECT content FROM documents").fetchone()[0], b"abc")
        db.init()  # An interrupted upgrade can be retried.

    def test_reinitialization_preserves_events_freshness_and_sequences(self):
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            event = self.event(connection)
            connection.execute("INSERT INTO answer_freshness(answer_message_id,status,change_id) VALUES(2,'invalid',?)",
                               (event["id"],))
            before = dict(connection.execute("SELECT * FROM knowledge_changes").fetchone())
        for _ in range(3):
            db.init()
        with db.connect() as connection:
            self.assertEqual(dict(connection.execute("SELECT * FROM knowledge_changes").fetchone()), before)
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT status FROM answer_freshness").fetchone()[0], "invalid")

    def test_event_replay_does_not_increment_sequence_or_create_tasks(self):
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            first = self.event(connection)
            second = self.event(connection)
            self.assertEqual(first, second)
            self.assertEqual(first["status"], "recorded_only")
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM freshness_review_tasks").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM answer_freshness").fetchone()[0], 0)
            with self.assertRaises(ValueError):
                self.event(connection, kb_id="wrong")

    def test_four_field_unique_constraint_is_enforced_by_sqlite(self):
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            event = self.event(connection)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    INSERT INTO knowledge_changes(id,kb_id,document_id,change_type,prev_version_hash,new_version_hash,change_seq)
                    VALUES('duplicate','kb',?,?,?,?,2)
                """, (event["document_id"], event["change_type"], event["prev_version_hash"], event["new_version_hash"]))
            unique_columns = []
            for index in connection.execute("PRAGMA index_list(knowledge_changes)"):
                if index["unique"]:
                    unique_columns.append([row["name"] for row in connection.execute(f'PRAGMA index_info({index["name"]})')])
            self.assertIn(["document_id", "change_type", "prev_version_hash", "new_version_hash"], unique_columns)
            for bad_hash in (None, "", " "):
                with self.subTest(bad_hash=bad_hash), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute("""
                        INSERT INTO knowledge_changes(id,kb_id,document_id,change_type,prev_version_hash,new_version_hash,change_seq)
                        VALUES('bad','kb','other','document_added',?,'new',2)
                    """, (bad_hash,))

    def test_add_delete_boundaries_and_pending_analysis_status(self):
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            added = self.event(connection)
            deleted = self.event(connection, change_type="document_deleted", prev_version=1, new_version=None,
                                 prev_version_hash=added["new_version_hash"], new_version_hash=freshness.ABSENT_VERSION_HASH)
            self.assertEqual(deleted["status"], "pending_analysis")
            for status in freshness.CHANGE_STATUSES:
                connection.execute("UPDATE knowledge_changes SET status=? WHERE id=?", (status, added["id"]))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE knowledge_changes SET status='unsupported'")

    def test_acl_cycles_have_distinct_state_hashes(self):
        self.seed()
        hashes = [freshness.version_hash(1, self.digest(), level, revision)
                  for revision, level in enumerate(("shared", "restricted", "shared", "restricted"))]
        self.assertEqual(len(set(hashes)), 4)
        with db.connect() as connection, freshness.write_transaction(connection):
            for before, after in zip(hashes, hashes[1:]):
                self.event(connection, change_type="classification_changed", prev_version=1,
                           prev_version_hash=before, new_version_hash=after)
            self.assertEqual(connection.execute("SELECT count(*) FROM knowledge_changes").fetchone()[0], 3)

    def test_sequence_requires_transaction_and_rolls_back_with_event(self):
        self.seed()
        with db.connect() as connection:
            with self.assertRaises(ValueError):
                freshness.next_change_seq(connection, "kb")
            statements = []
            connection.set_trace_callback(statements.append)
            with self.assertRaises(RuntimeError):
                with freshness.write_transaction(connection):
                    self.event(connection)
                    raise RuntimeError("interrupted")
            self.assertEqual(statements[0], "BEGIN IMMEDIATE")
            self.assertTrue(any("RETURNING change_seq" in sql for sql in statements))
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM knowledge_changes").fetchone()[0], 0)
            with freshness.write_transaction(connection):
                with self.assertRaises(ValueError):
                    with freshness.write_transaction(connection):
                        pass

    def test_concurrent_sequences_and_event_replays(self):
        self.seed()

        def increment(_):
            with db.connect() as connection, freshness.write_transaction(connection):
                return freshness.next_change_seq(connection, "kb")

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(sorted(executor.map(increment, range(12))), list(range(1, 13)))

        def replay(_):
            with db.connect() as connection, freshness.write_transaction(connection):
                return self.event(connection)["id"]

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(len(set(executor.map(replay, range(8)))), 1)
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 13)

    def test_source_deletion_and_history_retention_keep_dependencies(self):
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            self.dependency(connection)
            event = self.event(connection)
            connection.execute("""
                INSERT INTO document_versions(document_id,kb_id,version,filename,classification,content_digest,
                                              content_size,storage_path)
                VALUES('doc','kb',1,'a.txt','shared',?,6,'versions/local/doc/1/source.txt')
            """, (self.digest(),))
            version_id = connection.execute("SELECT id FROM document_versions").fetchone()[0]
            connection.execute("INSERT INTO document_version_chunks VALUES(?,'chunk','{}','source',?)",
                               (version_id, self.digest()))
            before = dict(connection.execute("SELECT * FROM answer_dependencies").fetchone())
            connection.execute("UPDATE document_versions SET storage_status='purged',storage_path=NULL")
            connection.execute("DELETE FROM document_versions")
            connection.execute("DELETE FROM documents WHERE id='doc'")
            self.assertEqual(connection.execute("SELECT count(*) FROM document_chunks").fetchone()[0], 0)
            self.assertEqual(dict(connection.execute("SELECT * FROM answer_dependencies").fetchone()), before)
            self.assertEqual(connection.execute("SELECT id FROM knowledge_changes").fetchone()[0], event["id"])
            columns = {row["name"]: row["type"] for row in connection.execute("PRAGMA table_info(document_versions)")}
            self.assertNotIn("BLOB", columns.values())

    def test_review_group_and_items_deduplicate_and_enforce_event_scope(self):
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            event_id = self.event(connection)["id"]
            connection.execute("INSERT INTO freshness_review_tasks(id,event_id,kb_id) VALUES('task',?,'kb')", (event_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO freshness_review_tasks(id,event_id,kb_id) VALUES('duplicate',?,'kb')", (event_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO freshness_review_tasks(id,event_id,kb_id) VALUES('wrong',?,'other')", (event_id,))
            values = (event_id, "local", "kb", "task", 2, 1, "direct")
            connection.execute("INSERT INTO freshness_review_task_items VALUES(?,?,?,?,?,?,?)", values)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO freshness_review_task_items VALUES(?,?,?,?,?,?,?)", values)

    def test_backfill_resume_fixed_upper_bound_and_stale_cursor(self):
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            initial = freshness.start_progress(connection, "dependencies", "v1")
            self.assertEqual(initial["upper_message_id"], 2)
            freshness.advance_progress(connection, "dependencies", "v1", expected_cursor=0,
                                       last_message_id=1, scanned_count=1, written_count=0)
        with db.connect() as connection:
            connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(3,'room','user','later')")
        with db.connect() as connection, freshness.write_transaction(connection):
            resumed = freshness.start_progress(connection, "dependencies", "v1")
            self.assertEqual((resumed["last_message_id"], resumed["upper_message_id"]), (1, 2))
            with self.assertRaises(ValueError):
                freshness.advance_progress(connection, "dependencies", "v1", expected_cursor=0,
                                           last_message_id=1, scanned_count=1, written_count=0)
            with self.assertRaises(ValueError):
                freshness.advance_progress(connection, "dependencies", "v1", expected_cursor=1,
                                           last_message_id=1, scanned_count=1, written_count=0)
            with self.assertRaises(ValueError):
                freshness.advance_progress(connection, "dependencies", "v1", expected_cursor=1,
                                           last_message_id=3, scanned_count=1, written_count=0)
            self.dependency(connection)
            freshness.advance_progress(connection, "dependencies", "v1", expected_cursor=1,
                                       last_message_id=2, scanned_count=1, written_count=1, completed=True)
        with db.connect() as connection, freshness.write_transaction(connection):
            finished = freshness.start_progress(connection, "dependencies", "v1")
            self.assertEqual((finished["status"], finished["scanned_count"], finished["written_count"]), ("completed", 2, 1))
            self.assertEqual(freshness.start_progress(connection, "dependencies", "v2")["upper_message_id"], 3)

    def test_backfill_dependency_and_checkpoint_rollback_together(self):
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            freshness.start_progress(connection, "dependencies", "v1")
        with db.connect() as connection:
            with self.assertRaises(RuntimeError):
                with freshness.write_transaction(connection):
                    self.dependency(connection)
                    freshness.advance_progress(connection, "dependencies", "v1", expected_cursor=0,
                                               last_message_id=2, scanned_count=2, written_count=1, completed=True)
                    raise RuntimeError("interrupted")
            self.assertEqual(connection.execute("SELECT count(*) FROM answer_dependencies").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT last_message_id FROM freshness_migration_progress").fetchone()[0], 0)

    def test_configuration_and_import_have_no_business_side_effects(self):
        with patch.dict(os.environ, {"KB_HISTORY_VERSIONS": "5"}):
            self.assertEqual(freshness.Settings.from_env().history_versions, 5)
        self.assertEqual(freshness.Settings().history_versions, 3)
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                freshness.Settings(history_versions=value)
        with patch.object(db, "connect", side_effect=AssertionError("no_database_on_import")):
            importlib.reload(freshness)
        self.assertEqual(list(self.data.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

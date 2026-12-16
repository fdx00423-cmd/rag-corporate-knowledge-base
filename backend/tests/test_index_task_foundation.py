import hashlib
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import db
import freshness
import index_tasks


class IndexTaskFoundationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(temporary.name)))

    def seed(self):
        with db.connect() as connection:
            connection.executemany("INSERT INTO knowledge_bases(id,name,description) VALUES(?,?,'')",
                                   [("kb", "first"), ("other", "second")])
            connection.execute("""
                INSERT INTO documents(id,kb_id,filename,content,content_digest,status,source_indexed,index_generation)
                VALUES('d','kb','d.txt',?,?,'ready',1,'legacy-uuid')
            """, (b"document", hashlib.sha256(b"document").hexdigest()))

    def legacy(self):
        with patch.object(index_tasks, "init_schema"):
            db.init()
        self.seed()

    def reserve(self, connection, **options):
        return index_tasks.reserve(connection, **({"kb_id": "kb", "document_id": "d",
                                                   "hash_rule_version": 2} | options))

    def seq(self, connection):
        return dict(connection.execute("SELECT id,change_seq FROM knowledge_bases"))

    def event(self, document_id, kb_id="kb", **options):
        return dict(kb_id=kb_id, document_id=document_id, change_type="reindexed",
                    prev_version_hash="before", new_version_hash="after", prev_version=1, new_version=1) | options

    def test_empty_legacy_and_repeat_migration_match_schema_preserving_existing_docs(self):
        def schema(connection):
            return [tuple(row) for row in connection.execute("""
                SELECT type,name,sql FROM sqlite_master WHERE name LIKE 'document_index%'
                OR name LIKE 'index_%' OR name='documents' ORDER BY name
            """)]
        with TemporaryDirectory() as fresh, patch.object(db, "DATA", Path(fresh)):
            db.init()
            with db.connect() as connection:
                expected = schema(connection)
        self.legacy()
        with db.connect() as connection:
            before = dict(connection.execute("SELECT * FROM documents").fetchone())
        for _ in range(3):
            db.init()
        with db.connect() as connection:
            after = dict(connection.execute("SELECT * FROM documents").fetchone())
            self.assertEqual(after, before | {"current_task_generation": 0, "published_index_attempt_no": None})
            self.assertEqual(schema(connection), expected)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 0)

    def test_second_table_failure_rolls_back_first_table_and_document_columns(self):
        self.legacy()
        with patch.object(index_tasks, "ATTEMPT_DDL", "CREATE TABLE invalid ("), self.assertRaises(sqlite3.Error):
            db.init()
        with db.connect() as connection:
            self.assertFalse(index_tasks.preflight(connection)["ledger_tables"]["document_index_tasks"])
            self.assertNotIn("current_task_generation", [row[1] for row in connection.execute("PRAGMA table_info(documents)")])
        db.init()
        self.assertEqual(index_tasks.preflight()["schema_errors"], [])

    def test_preflight_detects_incompatible_existing_ledger_and_aborts(self):
        self.legacy()
        with db.connect() as connection:
            connection.execute("CREATE TABLE document_index_tasks(operation_id TEXT PRIMARY KEY)")
        self.assertEqual(index_tasks.preflight()["schema_errors"], ["document_index_tasks"])
        with self.assertRaises(index_tasks.IndexTaskMigrationConflict):
            db.init()
        with db.connect() as connection:
            self.assertNotIn("current_task_generation", [row[1] for row in connection.execute("PRAGMA table_info(documents)")])

    def test_preflight_readonly_and_cutover_recheck_flags_missing_inputs(self):
        self.legacy()
        with db.connect() as connection:
            connection.execute("UPDATE documents SET status='queued' WHERE id='d'")
            connection.execute("INSERT INTO documents(id,kb_id,filename,content,status) VALUES('bad','kb','bad.txt',X'','indexing')")
        before = index_tasks.preflight()
        self.assertEqual(before["legacy_candidates"], [
            {"document_id": "bad", "status": "indexing", "classification": "source_snapshot_unavailable"},
            {"document_id": "d", "status": "queued", "classification": "takeover_v2"},
        ])
        self.assertTrue(before["cutover_blocked"])
        db.init()
        with db.connect() as connection, freshness.write_transaction(connection):
            connection.execute("UPDATE documents SET content=X'61' WHERE id='bad'")
            report = index_tasks.preflight(connection)
            self.assertEqual((report["queued"], report["indexing"], report["cutover_blocked"]), (1, 1, False))
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 0)

    def test_takeover_is_idempotent_and_leaves_seq_and_visibility_untouched(self):
        db.init()
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            connection.execute("UPDATE documents SET status='indexing', source_indexed=0")
            task = self.reserve(connection, origin="legacy_takeover")
            self.assertEqual(self.reserve(connection, origin="legacy_takeover"), task)
            self.assertEqual((task["hash_rule_version"], task["anchor_change_revision"], task["task_generation"]), (2, 1, 1))
            self.assertEqual(task["source_content_digest"], hashlib.sha256(b"document").hexdigest())
            self.assertEqual(task["previous_index_generation"], "legacy-uuid")
            self.assertEqual(self.seq(connection), {"kb": 0, "other": 0})
            self.assertEqual(tuple(connection.execute("SELECT status,source_indexed,index_generation FROM documents").fetchone()),
                             ("indexing", 0, "legacy-uuid"))
            self.assertEqual(index_tasks.preflight(connection)["legacy_candidates"][0]["classification"], "registered_v2")

    def test_ready_document_cannot_be_claimed_as_legacy_takeover(self):
        db.init()
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            with self.assertRaisesRegex(ValueError, "index_source_not_legacy_queued"):
                self.reserve(connection, origin="legacy_takeover")
            self.assertEqual(connection.execute("SELECT change_revision FROM documents").fetchone()[0], 0)

    def test_reservations_freeze_v2_hash_and_increment_both_document_counters(self):
        db.init()
        self.seed()
        with db.connect() as connection:
            with self.assertRaises(ValueError):
                self.reserve(connection)
        with db.connect() as connection, freshness.write_transaction(connection):
            with self.assertRaises(ValueError):
                self.reserve(connection, hash_rule_version=1)
            first = self.reserve(connection)
            second = self.reserve(connection)
            self.assertNotEqual(first["operation_id"], second["operation_id"])
            self.assertNotEqual(first["new_version_hash"], second["new_version_hash"])
            self.assertEqual((second["task_generation"], second["anchor_change_revision"]), (2, 2))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE document_index_tasks SET hash_rule_version=1")
            self.assertEqual(self.seq(connection)["kb"], 0)

    def test_hash_rule_v1_compatibility_and_generation_sensitive_v2(self):
        args = (1, "a" * 64, "shared", 0)
        expected = hashlib.sha256(json.dumps(list(args), separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(freshness.version_hash(*args), expected)
        self.assertEqual(freshness.version_hash(*args, hash_rule_version=1), expected)
        old = freshness.version_hash(*args, hash_rule_version=2)
        new = freshness.version_hash(*args, hash_rule_version=2, index_generation="operation")
        self.assertTrue(old.startswith("state-v2:"))
        self.assertNotEqual(old, new)
        with self.assertRaises(ValueError):
            freshness.version_hash(*args, hash_rule_version=3)

    def test_registered_v1_task_keeps_original_rule_and_identity_at_takeover(self):
        db.init()
        self.seed()
        digest = hashlib.sha256(b"document").hexdigest()
        prior = freshness.version_hash(1, digest, "shared", 0)
        after = freshness.version_hash(1, digest, "shared", 1)
        with db.connect() as connection, freshness.write_transaction(connection):
            connection.execute("UPDATE documents SET status='queued',current_task_generation=1,change_revision=1")
            connection.execute("""
                INSERT INTO document_index_tasks(operation_id,tenant_id,kb_id,document_id,task_generation,
                    anchor_change_revision,hash_rule_version,origin,source_version,source_classification,
                    source_content_digest,source_filename,prev_version_hash,new_version_hash)
                VALUES('old-op','local','kb','d',1,1,1,'managed',1,'shared',?,'d.txt',?,?)
            """, (digest, prior, after))
            self.assertEqual(index_tasks.preflight(connection)["legacy_candidates"][0]["classification"], "registered_v1")
            task = self.reserve(connection, origin="legacy_takeover")
            self.assertEqual((task["operation_id"], task["hash_rule_version"], task["prev_version_hash"], task["new_version_hash"]),
                             ("old-op", 1, prior, after))
            self.assertEqual(self.seq(connection)["kb"], 0)

    def test_failed_reservation_rolls_back_document_revision_and_ledger(self):
        db.init()
        self.seed()
        with db.connect() as connection:
            connection.execute("""CREATE TRIGGER reject_index_task BEFORE INSERT ON document_index_tasks
                                   BEGIN SELECT RAISE(ABORT,'fixture_abort'); END""")
        with self.assertRaises(sqlite3.IntegrityError), db.connect() as connection, freshness.write_transaction(connection):
            self.reserve(connection)
        with db.connect() as connection:
            self.assertEqual(tuple(connection.execute("SELECT change_revision,current_task_generation FROM documents").fetchone()), (0, 0))
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 0)

    def test_attempt_constraints_protect_current_pointer_and_cleanup_fence(self):
        db.init()
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            operation = self.reserve(connection)["operation_id"]
            connection.execute("INSERT INTO document_index_attempts(operation_id,attempt_no,state) VALUES(?,1,'prepared')", (operation,))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE documents SET index_generation=?,published_index_attempt_no=1", (operation,))
            connection.execute("UPDATE document_index_attempts SET state='published'")
            connection.execute("UPDATE document_index_tasks SET state='published',published_attempt_no=1")
            connection.execute("UPDATE documents SET index_generation=?,published_index_attempt_no=1", (operation,))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE document_index_attempts SET state='cleanup_pending'")
            connection.execute("UPDATE documents SET published_index_attempt_no=NULL")
            connection.execute("UPDATE document_index_attempts SET state='cleanup_pending',cleanup_lease='owner',cleanup_lease_until=10")
            connection.execute("UPDATE document_index_attempts SET cleanup_lease=NULL,cleanup_lease_until=NULL")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE document_index_attempts SET state='published'")

    def test_batch_groups_per_kb_and_retains_replay_sequence_in_input_order(self):
        db.init()
        self.seed()
        event = self.event("d")
        with db.connect() as connection, freshness.write_transaction(connection):
            original = freshness.record_change(connection, **event)
        group = [self.event("d2"), event, self.event("other-doc", "other"), self.event("d3"), self.event("d2")]
        with db.connect() as connection, freshness.write_transaction(connection):
            results = freshness.record_changes(connection, group)
            self.assertEqual([item["change_seq"] for item in results], [2, 1, 1, 2, 2])
            self.assertEqual(results[1], original)
            self.assertEqual(results[0], results[4])
            self.assertEqual(freshness.record_changes(connection, group), results)
            self.assertEqual(self.seq(connection), {"kb": 2, "other": 1})

    def test_batch_conflicting_duplicate_is_rejected_before_allocating_sequence(self):
        db.init()
        self.seed()
        with db.connect() as connection, freshness.write_transaction(connection):
            with self.assertRaises(ValueError):
                freshness.record_changes(connection, [self.event("d"), self.event("d", "other")])
            self.assertEqual(self.seq(connection), {"kb": 0, "other": 0})

    def test_batch_failure_rolls_back_reservation_events_and_all_sequences(self):
        db.init()
        self.seed()
        with db.connect() as connection:
            connection.execute("""CREATE TRIGGER fail_second_event BEFORE INSERT ON knowledge_changes
                WHEN NEW.kb_id='other' BEGIN SELECT RAISE(ABORT,'fixture_abort'); END""")
        with self.assertRaises(sqlite3.IntegrityError), db.connect() as connection, freshness.write_transaction(connection):
            self.reserve(connection)
            freshness.record_changes(connection, [self.event("d"), self.event("d2", "other")])
        with db.connect() as connection:
            self.assertEqual(self.seq(connection), {"kb": 0, "other": 0})
            self.assertEqual(connection.execute("SELECT count(*) FROM knowledge_changes").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT change_revision FROM documents").fetchone()[0], 0)

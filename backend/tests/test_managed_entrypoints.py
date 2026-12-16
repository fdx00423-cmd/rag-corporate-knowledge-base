import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient

import db
import freshness
import index_cutover
import index_publish
import index_runtime
import vector_integrity
from test_managed_index_publish import WritableVectors
import main
import rag
from vector_test_support import FixtureStore


class ManagedEntryPointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.stop_path = self.root / "stop.json"
        self.backup_path = self.root / "verified.json"
        self.enterContext(patch.object(db, "DATA", self.data))
        self.enterContext(patch.object(index_cutover, "process_snapshot", return_value=[]))
        self.enterContext(patch.dict(os.environ, {"JWT_SECRET": "a" * 32, "KB_CACHE_ENABLED": "false"}))
        for key in ("CUTOVER_MODE", "CUTOVER_APPLY_ID", "CUTOVER_STOP_RECORD", "CUTOVER_VERIFIED_BACKUP"):
            os.environ.pop(key, None)
        self.vectors = WritableVectors()
        self.enterContext(patch.object(vector_integrity.QdrantVectorStore, 'list_points',
            side_effect=lambda: FixtureStore(self.vectors).list_points()))
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','test',''),('other','other','')")
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'operator','unused','admin')")
        token = jwt.encode({"sub": "1", "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
                           os.environ["JWT_SECRET"], algorithm="HS256")
        self.headers = {"Authorization": "Bearer " + token}

    def prepare_activation(self):
        backup = self.root / "backup"
        isolated = self.root / "isolated"
        isolated.mkdir()
        shutil.copytree(self.data, backup)
        stop = dict(previous_worker="legacy", data_dir=str(self.data), pid=123, process_started_at="old",
                    process_tree=[dict(pid=123, ppid=1, started="old")], exited=True, queued=0, indexing=0,
                    recorded_at_utc=int(time.time()), manual_verification="manual_ps",
                    manual_verification_note="isolated process fixture", remote_hosts=[])
        verified = index_cutover.verify_backup(backup, isolated / "restored", isolated, stop)
        index_cutover.write_record(self.stop_path, stop)
        index_cutover.write_record(self.backup_path, verified)
        os.environ.update(CUTOVER_STOP_RECORD=str(self.stop_path), CUTOVER_VERIFIED_BACKUP=str(self.backup_path))

    @contextmanager
    def running(self, embed=None):
        with (patch.object(rag, 'vector_store', side_effect=lambda references=(): FixtureStore(self.vectors, references)),
              patch.object(rag, 'embeddings') as provider):
            provider.return_value.embed_documents.side_effect = embed or (lambda parts: [[1., 0.] for _ in parts])
            with TestClient(main.app) as http:
                yield http, self.vectors

    def read(self, sql, args=()):
        with db.connect() as connection:
            return [tuple(row) for row in connection.execute(sql, args)]

    def wait_for(self, condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.05)
        self.fail("managed_worker_did_not_reach_expected_state")

    def upload(self, http):
        response = http.post("/api/kbs/kb/documents", headers=self.headers,
                             files={"file": ("guide.txt", b"Keep backups for thirty days.", "text/plain")})
        self.assertEqual(response.status_code, 202)
        return response.json()["id"]

    def events(self):
        return self.read("SELECT change_type,change_seq FROM knowledge_changes ORDER BY change_seq")

    def test_default_auto_activation_and_http_upload_rebuild_delete(self):
        self.assertEqual(index_runtime.mode_from_env(), "legacy")
        self.prepare_activation()
        self.assertEqual(index_runtime.mode_from_env(), "new")
        with self.running() as (http, vectors):
            self.assertEqual(http.get("/api/health").json(), {"status": "ok"})
            doc = self.upload(http)
            url = f"/api/kbs/kb/documents/{doc}"
            self.wait_for(lambda: len(self.events()) == 2)
            self.assertEqual(self.events(), [("document_added", 1), ("reindexed", 2)])
            with db.connect() as connection:
                chunk = connection.execute("SELECT chunk_id FROM document_chunks WHERE document_id=?", (doc,)).fetchone()[0]
                connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('conv',1,'kb')")
                connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(1,'conv','assistant','x')")
                connection.execute("INSERT INTO answer_freshness(answer_message_id,status) VALUES(1,'fresh')")
                connection.execute("""
                    INSERT INTO answer_dependencies(answer_message_id,document_id,chunk_id,version,chunk_digest,locator)
                    VALUES(1,?,?,1,'digest','{}')
                """, (doc, chunk))
                connection.executemany("""
                    INSERT INTO semantic_cache_entries(id,kb_id,namespace,query_fingerprint,semantic_fingerprint,guard,
                        embedding,payload,tokens,token_basis,created_at,expires_at)
                    VALUES(?,?,'n','q','s','{}','[]','{}',0,'fixture',0,?)
                """, [("target", "kb", time.time() + 300), ("other", "other", time.time() + 300),
                      ("legacy", None, time.time() + 300)])
            self.assertEqual(http.get(f"{url}/versions/1/chunks/{chunk}/source", headers=self.headers).status_code, 200)
            self.assertEqual(http.post(url + "/reindex", headers=self.headers).status_code, 202)
            self.wait_for(lambda: len(self.events()) == 4)
            # Publication commits before physical retirement; wait for the
            # acknowledged cleanup boundary before asserting storage purity.
            self.wait_for(lambda: not self.read(
                'SELECT id FROM vector_retirement_jobs WHERE document_id=? AND finished_at IS NULL',(doc,)))
            chunk = self.read("SELECT chunk_id FROM document_chunks WHERE document_id=?", (doc,))[0][0]
            self.assertEqual(vectors.count(), 1)
            self.assertEqual(http.delete(url, headers=self.headers).status_code, 204)
            self.assertEqual(http.get(f"{url}/versions/1/chunks/{chunk}/source", headers=self.headers).status_code, 404)
            self.assertEqual(self.events(), [("document_added", 1), ("reindexed", 2), ("reindexed", 3),
                                             ("reindexed", 4), ("document_deleted", 5)])
            self.assertEqual(self.read("SELECT id FROM semantic_cache_entries ORDER BY id"), [("legacy",), ("other",)])
            self.assertEqual(self.read("SELECT status FROM answer_freshness"), [("invalid",)])
            self.wait_for(lambda: not self.read("SELECT id FROM documents WHERE id=?", (doc,)))
            self.assertEqual(vectors.count(), 0)
            self.assertEqual(self.read("SELECT count(*) FROM answer_dependencies"), [(1,)])
            self.assertEqual(self.read("SELECT DISTINCT state FROM document_index_attempts"), [("cleaned",)])
            self.assertEqual(self.read("SELECT change_seq FROM knowledge_bases WHERE id='kb'"), [(5,)])
        apply_id = index_runtime.committed_cutover()["apply_id"]
        os.environ.pop("CUTOVER_STOP_RECORD")
        os.environ.pop("CUTOVER_VERIFIED_BACKUP")
        with self.running() as (http, _):
            self.assertEqual(http.get("/api/health").status_code, 200)
        self.assertEqual(index_runtime.committed_cutover()["apply_id"], apply_id)

    def test_empty_document_fails_once_with_a_visible_reason(self):
        self.prepare_activation()
        with self.running() as (http, _):
            response = http.post("/api/kbs/kb/documents", headers=self.headers,
                                 files={"file": ("blank.txt", b" \n ", "text/plain")})
            self.assertEqual(response.status_code, 202)
            document_id = response.json()["id"]
            fields = "SELECT status,error FROM documents WHERE id=?"
            self.wait_for(lambda: self.read(fields, (document_id,))[0][0] == "failed")
            self.assertIn("未提取到文字", self.read(fields, (document_id,))[0][1])
            self.assertEqual(self.read("SELECT attempt_no,error_code FROM document_index_attempts"),
                             [(1, "invalid_document")])

    def test_auto_activation_rejects_missing_or_changed_backup(self):
        self.prepare_activation()
        backup_path = os.environ.pop("CUTOVER_VERIFIED_BACKUP")
        with self.assertRaisesRegex(index_runtime.CutoverRejected, "activation_records_required"), self.running():
            pass
        os.environ["CUTOVER_VERIFIED_BACKUP"] = backup_path
        (self.root / "backup" / "changed").write_text("changed")
        with self.assertRaisesRegex(index_runtime.CutoverRejected, "verified_backup_required"), self.running():
            pass
        self.assertIsNone(index_runtime.committed_cutover())

    def test_first_activation_migration_and_task_registration_roll_back_together(self):
        with db.connect() as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            triggers = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'index_%'")]
            for name in triggers:
                connection.execute(f'DROP TRIGGER "{name}"')
            connection.execute("DROP TABLE document_index_attempts")
            connection.execute("DROP TABLE document_index_tasks")
            connection.execute("""
                INSERT INTO documents(id,kb_id,filename,content,status,source_indexed)
                VALUES('hidden','kb','guide.txt',?,'ready',0)
            """, (b"Keep backups for thirty days.",))
        self.prepare_activation()
        with (patch.object(index_publish, "enqueue", side_effect=RuntimeError("injected_registration_failure")),
              self.assertRaisesRegex(RuntimeError, "injected_registration_failure"), self.running()):
            pass
        self.assertIsNone(index_runtime.committed_cutover())
        self.assertEqual(self.read("SELECT name FROM sqlite_master WHERE name='document_index_tasks'"), [])
        self.assertEqual(self.read("SELECT status,source_indexed FROM documents"), [("ready", 0)])
        self.assertEqual(self.events(), [])
        with self.running():
            self.wait_for(lambda: self.events() == [("reindexed", 1)])

    def test_delete_fences_an_inflight_index_attempt_and_is_idempotent(self):
        self.prepare_activation()
        started, release = threading.Event(), threading.Event()

        def paused(parts):
            started.set()
            if not release.wait(8):
                raise RuntimeError("test_worker_wait_timeout")
            return [[1., 0.] for _ in parts]

        with self.running(paused) as (http, vectors):
            try:
                doc = self.upload(http)
                self.assertTrue(started.wait(5))
                url = f"/api/kbs/kb/documents/{doc}"
                for _ in range(2):
                    self.assertEqual(http.delete(url, headers=self.headers).status_code, 204)
                self.assertEqual(self.read("SELECT status FROM documents"), [("deleting",)])
                self.assertEqual(self.read("SELECT state FROM document_index_tasks"), [("superseded",)])
                self.assertEqual(self.events(), [("document_added", 1), ("document_deleted", 2)])
            finally:
                release.set()
            self.wait_for(lambda: not self.read("SELECT id FROM documents"))
            self.assertEqual(vectors.count(), 0)
            self.assertEqual(self.read("SELECT state FROM document_index_attempts"), [("cleaned",)])
            self.assertEqual(self.events(), [("document_added", 1), ("document_deleted", 2)])

    def test_delete_event_failure_rolls_back_and_vector_failure_is_retryable(self):
        self.prepare_activation()
        with self.running() as (http, vectors):
            doc = self.upload(http)
            self.wait_for(lambda: len(self.events()) == 2)
            url = f"/api/kbs/kb/documents/{doc}"
            with (patch.object(freshness, "record_change", side_effect=RuntimeError("injected_event_failure")),
                  self.assertRaisesRegex(RuntimeError, "injected_event_failure")):
                http.delete(url, headers=self.headers)
            self.assertEqual(self.read("SELECT status,source_indexed FROM documents"), [("ready", 1)])
            self.assertEqual(self.read("SELECT state FROM document_index_tasks"), [("published",)])
            self.assertEqual(len(self.events()), 2)
            failed = threading.Event()

            def failed_collection():
                failed.set()
                raise RuntimeError("injected_vector_failure")

            with patch.object(rag, "vector_store", side_effect=failed_collection):
                self.assertEqual(http.delete(url, headers=self.headers).status_code, 204)
                self.assertTrue(failed.wait(5))
                self.assertEqual(self.read("SELECT status,source_indexed FROM documents"), [("deleting", 0)])
                self.assertEqual(vectors.count(), 1)
            self.wait_for(lambda: not self.read("SELECT id FROM documents"))
            self.assertEqual(vectors.count(), 0)
            self.assertEqual(self.events()[-1], ("document_deleted", 3))

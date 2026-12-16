import contextlib
import io
import json
import os
import shutil
import sqlite3
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient

import db
import freshness
import index_cutover as cutover
import index_publish as publish
import index_runtime as runtime
import main
import rag
from vector_test_support import FixtureStore
from test_managed_index_publish import WritableVectors


class CutoverTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.data = self.root / "live"
        self.enterContext(patch.object(db, "DATA", self.data))
        self.enterContext(patch.dict(os.environ, {"JWT_SECRET": "n" * 32, "KB_CACHE_ENABLED": "false",
                                                 "CUTOVER_MODE": "legacy", "CUTOVER_APPLY_ID": ""}))
        self.processes = self.enterContext(patch.object(cutover, "process_snapshot", return_value=[]))
        self.payloads = self.enterContext(patch.object(cutover.vector_integrity.QdrantVectorStore, 'list_points', return_value=[]))
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','knowledge','')")
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'operator','unused','admin')")
        self.stop_record = dict(
            previous_worker="legacy", data_dir=str(self.data), pid=123, process_started_at="old",
            process_tree=[dict(pid=123, ppid=1, started="old"), dict(pid=124, ppid=123, started="child")],
            exited=True, queued=0, indexing=0, recorded_at_utc=int(time.time()),
            manual_verification="manual_ps", manual_verification_note="fixture process inventory", remote_hosts=[],
        )
        self.stop_path = self.root / "stop.json"
        self.backup_path = self.root / "verified.json"
        self.isolation = self.root / "isolation"
        self.isolation.mkdir()
        self.backup = self.root / "backup"

    def cli(self, *args, expected=0):
        out, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(error):
            code = cutover.main(list(args))
        self.assertEqual(code, expected, error.getvalue())
        return json.loads((out if code == 0 else error).getvalue())

    def create_backup(self):
        shutil.copytree(self.data, self.backup)
        cutover.write_record(self.stop_path, self.stop_record)
        with patch.object(cutover, "_verify_restored", wraps=cutover._verify_restored) as verify:
            result = self.cli("verify-backup", "--legacy-stop-record", str(self.stop_path),
                              "--backup", str(self.backup), "--restore-dir", str(self.isolation / "restored"),
                              "--isolation-root", str(self.isolation), "--output", str(self.backup_path))
        verify.assert_called_once_with(self.isolation / "restored")
        self.assertEqual(result["manifest"], cutover.manifest(self.backup))
        self.assertTrue(result["restore_verified"])
        return result

    def apply_cli(self, expected=0):
        return self.cli("apply", "--legacy-stop-record", str(self.stop_path),
                        "--verified-backup", str(self.backup_path), expected=expected)

    def seed_document(self, *, status="queued"):
        with db.connect() as connection:
            connection.execute("""
                INSERT INTO documents(id,kb_id,filename,content,status,source_indexed)
                VALUES('doc','kb','guide.txt',? ,?,0)
            """, (b"Keep backups for thirty days.", status))

    def auth(self):
        return {"Authorization": "Bearer " + jwt.encode({"sub": "1", "exp": datetime.now(timezone.utc)
                                                           + timedelta(minutes=5)}, os.environ["JWT_SECRET"],
                                                          algorithm="HS256")}

    def upload(self, client):
        return client.post("/api/kbs/kb/documents", headers=self.auth(),
                           files={"file": ("guide.txt", b"Keep backups for thirty days.", "text/plain")})

    def wait_ready(self, client, document_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = client.get("/api/kbs/kb/documents", headers=self.auth())
            doc = next((item for item in result.json() if item["id"] == document_id), None)
            if doc and doc["status"] == "ready":
                return
            time.sleep(.05)
        self.fail("index_worker_did_not_finish")

    def test_stop_record_generated_from_observed_process_tree(self):
        self.processes.side_effect = [self.stop_record["process_tree"], self.stop_record["process_tree"], []]
        before = int(time.time())
        with patch.object(cutover.time, "sleep"):
            result = self.cli("record-stop", "--legacy-pid", "123", "--manual-verification", "manual_ps",
                              "--manual-verification-note", "fixture inventory", "--output", str(self.stop_path))
        after = int(time.time())
        generated = cutover.read_record(self.stop_path)
        self.assertTrue(result["legacy_stopped"])
        self.assertEqual(generated["process_tree"], self.stop_record["process_tree"])
        self.assertGreaterEqual(generated["recorded_at_utc"], before)
        self.assertLessEqual(generated["recorded_at_utc"], after)

    def test_stop_record_expired_missing_fields_or_active_indexing_are_rejected(self):
        invalid = [(self.stop_record | {"recorded_at_utc": int(time.time()) - 301}, "stop_record_expired"),
                   (self.stop_record | {"process_tree": None}, "invalid_stop_record"),
                   (self.stop_record | {"indexing": 1}, "legacy_queue_not_drained"),
                   (self.stop_record | {"manual_verification_note": " "}, "invalid_manual_verification")]
        for report, reason in invalid:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(runtime.CutoverRejected, reason):
                    cutover.preflight(report)
                with self.assertRaisesRegex(runtime.CutoverRejected, reason):
                    cutover.apply(report, None)
        self.assertIsNone(runtime.committed_cutover())

    def test_apply_requires_stop_record_and_refuses_active_legacy_child(self):
        with self.assertRaisesRegex(runtime.CutoverRejected, "stop_record_required"):
            cutover.apply(None, None)
        self.processes.return_value = [self.stop_record["process_tree"][1]]
        with self.assertRaisesRegex(runtime.CutoverRejected, "active_legacy_worker"):
            cutover.apply(self.stop_record, None)
        self.assertIsNone(runtime.committed_cutover())

    def test_apply_refuses_live_data_directory_lock(self):
        with runtime.worker_lock(), self.assertRaisesRegex(runtime.CutoverRejected, "active_index_worker"):
            cutover.apply(self.stop_record, None)
        self.assertIsNone(runtime.committed_cutover())

    def test_late_queued_row_and_unexpected_tasks_block_apply(self):
        self.seed_document()
        with self.assertRaisesRegex(runtime.CutoverRejected, "cutover_preflight_blocked"):
            cutover.apply(self.stop_record, None)
        with db.connect() as connection, freshness.write_transaction(connection):
            publish.enqueue(connection, kb_id="kb", document_id="doc", purpose="rebuild")
            connection.execute("UPDATE documents SET status='failed' WHERE id='doc'")
        with self.assertRaisesRegex(runtime.CutoverRejected, "unexpected_tasks_from_legacy_worker"):
            cutover.apply(self.stop_record, None)
        self.assertIsNone(runtime.committed_cutover())

    def test_preflight_apply_and_start_commands_use_only_isolated_path(self):
        self.create_backup()
        result = self.cli("preflight", "--legacy-stop-record", str(self.stop_path))
        self.assertEqual((result["queued"], result["indexing"], result["committed"]), (0, 0, False))
        applied = self.apply_cli()
        self.assertEqual((applied["committed"], applied["registered"], applied["lease_wait"]), (True, 0, 0))
        self.assertEqual(self.apply_cli(expected=1)["error"], "already_applied_use_start_or_restore_backup")
        with self.assertRaisesRegex(runtime.CutoverRejected, "already_applied_use_start_or_restore_backup"):
            cutover.apply(self.stop_record | {"recorded_at_utc": int(time.time()) - 301}, None)
        with patch.object(cutover.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as launch:
            self.assertEqual(cutover.main(["start", "--apply-record", applied["apply_id"], "--port", "8109"]), 0)
        args, options = launch.call_args
        self.assertEqual(args[0][-5:], ["127.0.0.1", "--port", "8109", "--workers", "1"])
        self.assertFalse(options["shell"])
        self.assertEqual(options["env"]["KB_DATA_DIR"], str(self.data))
        self.assertEqual(options["env"]["CUTOVER_MODE"], "new")
        self.assertEqual(options["env"]["CUTOVER_APPLY_ID"], applied["apply_id"])
        with patch.object(cutover.subprocess, "run") as forbidden:
            with self.assertRaisesRegex(runtime.CutoverRejected, "committed_apply_required"):
                cutover.start("wrong", 8109)
        forbidden.assert_not_called()

    def test_apply_requeues_hidden_legacy_rows_without_sequence_bump(self):
        self.seed_document(status="ready")
        self.create_backup()
        applied = self.apply_cli()
        self.assertEqual((applied["registered"], applied["lease_wait"]), (1, 0))
        with db.connect() as connection:
            self.assertEqual(tuple(connection.execute("SELECT status,source_indexed FROM documents").fetchone()), ("queued", 0))
            self.assertEqual(connection.execute("SELECT origin FROM document_index_tasks").fetchone()[0], "legacy_takeover")
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 0)

    def test_apply_failure_rolls_back_managed_admission_and_marker(self):
        self.seed_document(status="ready")
        self.create_backup()
        original = publish.enqueue
        def fail_after_admission(connection, **kwargs):
            original(connection, **kwargs)
            raise sqlite3.IntegrityError("fixture rollback")
        with patch.object(publish, "enqueue", side_effect=fail_after_admission):
            self.assertEqual(self.apply_cli(expected=1)["error"], "cutover_operation_failed")
        self.assertIsNone(runtime.committed_cutover())
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT status FROM documents").fetchone()[0], "ready")
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 0)

    def test_verified_backup_refuses_live_nested_path(self):
        with self.assertRaisesRegex(runtime.CutoverRejected, "restore_not_isolated"):
            cutover.verify_backup(self.backup, self.data / "restored", self.data, self.stop_record)

    def test_verify_backup_compares_isolated_sql_and_qdrant(self):
        self.seed_document(status="ready")
        with db.connect() as connection:
            connection.execute("UPDATE documents SET source_indexed=1")
            connection.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                                  VALUES('c','doc',1,'{}','sample','fixture')""")
        self.payloads.return_value = [dict(physical_id='c', excerpt='sample', metadata=dict(
            chunk_id='c', document_id='doc', kb_id='kb', version=1, digest='fixture'))]
        shutil.copytree(self.data, self.backup)
        before = cutover.manifest(self.data)
        report = cutover.verify_backup(self.backup, self.isolation / "real", self.isolation, self.stop_record)
        self.assertEqual((report["ready_documents"], report["verified_chunks"], report["vector_backend"]),
                         (1, 1, "qdrant"))
        self.assertEqual((cutover.manifest(self.data), cutover.manifest(self.backup)), (before, before))

    def test_explicit_legacy_routes_call_managed_enqueue_zero_times(self):
        self.assertEqual(os.environ["CUTOVER_MODE"], "legacy")
        vectors = WritableVectors()
        with (patch.object(rag, "vector_store", side_effect=lambda references=(): FixtureStore(vectors, references)), patch.object(rag, "embeddings") as embedding,
              patch.object(publish, "enqueue", wraps=publish.enqueue) as enqueue, TestClient(main.app) as client):
            embedding.return_value.embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]
            response = self.upload(client)
            self.assertEqual(response.status_code, 202)
            doc = response.json()["id"]
            self.wait_ready(client, doc)
            self.assertEqual(client.post(f"/api/kbs/kb/documents/{doc}/reindex", headers=self.auth()).status_code, 202)
            self.wait_ready(client, doc)
        enqueue.assert_not_called()
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 0)

    def test_new_routes_wait_for_apply_then_real_http_upload_and_rebuild_publish(self):
        with patch.dict(os.environ, {"CUTOVER_MODE": "new"}):
            with self.assertRaisesRegex(runtime.CutoverRejected, "committed_apply_required"), TestClient(main.app):
                pass
        self.create_backup()
        applied = self.apply_cli()
        with self.assertRaisesRegex(runtime.CutoverRejected, "legacy_disabled_after_apply"), TestClient(main.app):
            pass
        vectors = WritableVectors()
        with (patch.dict(os.environ, {"CUTOVER_MODE": "new", "CUTOVER_APPLY_ID": applied["apply_id"]}),
              patch.object(rag, "vector_store", side_effect=lambda references=(): FixtureStore(vectors, references)), patch.object(rag, "embeddings") as embedding,
              patch.object(publish, "enqueue", wraps=publish.enqueue) as enqueue, TestClient(main.app) as client):
            embedding.return_value.embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]
            response = self.upload(client)
            self.assertEqual(response.status_code, 202)
            doc = response.json()["id"]
            self.wait_ready(client, doc)
            self.assertEqual(client.post(f"/api/kbs/kb/documents/{doc}/reindex", headers=self.auth()).status_code, 202)
            self.wait_ready(client, doc)
        self.assertEqual([call.kwargs["purpose"] for call in enqueue.call_args_list], ["upload", "rebuild"])
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks WHERE state='published'").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT published_index_attempt_no FROM documents").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 4)

    def test_reclaim_waits_for_expiry_and_fences_stale_renewal(self):
        self.seed_document()
        with db.connect() as connection, freshness.write_transaction(connection):
            task = publish.enqueue(connection, kb_id="kb", document_id="doc", purpose="legacy_takeover")
            operation = task["operation_id"]
            self.assertEqual(runtime.claim(connection), (operation, 1))
            self.assertIsNone(runtime.claim(connection))
            self.assertTrue(runtime.renew(connection, operation, 1))
            connection.execute("UPDATE document_index_attempts SET lease_until=unixepoch()")
            self.assertFalse(runtime.renew(connection, operation, 1))
            self.assertEqual(runtime.claim(connection), (operation, 2))
            self.assertFalse(runtime.renew(connection, operation, 1))
            self.assertEqual(connection.execute("SELECT state FROM document_index_attempts WHERE attempt_no=1").fetchone()[0],
                             "cleanup_pending")
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 0)

    def test_third_expiry_moves_current_document_to_dead_letter(self):
        self.seed_document()
        with db.connect() as connection, freshness.write_transaction(connection):
            task = publish.enqueue(connection, kb_id="kb", document_id="doc", purpose="legacy_takeover")
            for attempt in range(1, 4):
                self.assertEqual(runtime.claim(connection), (task["operation_id"], attempt))
                connection.execute("UPDATE document_index_attempts SET lease_until=unixepoch() WHERE attempt_no=?", (attempt,))
            self.assertIsNone(runtime.claim(connection))
            self.assertEqual(connection.execute("SELECT state FROM document_index_tasks").fetchone()[0], "dead_letter")
            self.assertEqual(connection.execute("SELECT status FROM documents").fetchone()[0], "failed")
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 0)

import hashlib
import io
import json
import sqlite3
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import UploadFile

import citations
import db
import freshness
import index_publish as managed
import index_tasks
import main
import rag
from vector_test_support import FixtureStore
import sources
import closure
from test_index_read_adapter import VectorFixture


class WritableVectors(VectorFixture):
    def __init__(self):
        super().__init__()
        self.writes = []
        self.removals = []

    def count(self):
        return len(self.records)

    def upsert(self, *, ids, documents, metadatas, embeddings):
        self.writes.append(ids)
        for key, text, metadata in zip(ids, documents, metadatas, strict=True):
            self.records[key] = text, metadata, 0.05

    def delete(self, *, where):
        self.removals.append(where)
        self.records = {key: row for key, row in self.records.items()
                        if row[1]["document_id"] != where["document_id"]}


class ManagedIndexPublishTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(folder.name)))
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','KB','')")
        self.vectors = WritableVectors()

    @staticmethod
    def embeddings(texts):
        return [[1.0, 0.0] for _ in texts]

    def document(self, connection, doc="doc", *, status="queued", content=None):
        raw = b"Backups are retained for thirty days." if content is None else content
        connection.execute("""
            INSERT INTO documents(id,kb_id,filename,content,status,source_indexed)
            VALUES(?,'kb','guide.txt',?,?,?)
        """, (doc, raw, status, int(status == "ready")))

    def enqueue(self, connection, doc="doc", purpose="rebuild"):
        return managed.enqueue(connection, kb_id="kb", document_id=doc, purpose=purpose)

    def start_attempt(self, connection, task, number=1, *, seconds=180):
        op = task["operation_id"]
        connection.execute("UPDATE document_index_tasks SET state='running' WHERE operation_id=?", (op,))
        connection.execute("""
            INSERT INTO document_index_attempts(operation_id,attempt_no,state,lease_until)
            VALUES(?,?,'preparing',unixepoch()+?)
        """, (op, number, seconds))

    def load(self, task, number=1):
        with db.connect() as connection:
            return managed.load_source(connection, task["operation_id"], number)

    def prepare(self, task, number=1):
        return managed.prepare_vectors(self.load(task, number),
                                       store=FixtureStore(self.vectors),
                                       embed_documents=self.embeddings)

    def publish(self, prepared):
        with db.connect() as connection, freshness.write_transaction(connection):
            return managed.publish(connection, prepared)

    def snapshot(self):
        with db.connect() as connection:
            return {table: sorted([tuple(row) for row in connection.execute(f"SELECT * FROM {table}")], key=repr)
                    for table in ("documents", "document_chunks", "ontology_passages", "ontology_links", "document_index_tasks",
                                  "document_index_attempts", "knowledge_changes", "knowledge_bases")}

    def test_placeholder_reviews_withdraw_generated_sources_only(self):
        with db.connect() as conn, freshness.write_transaction(conn):
            for doc_id in ("generated", "independent"):
                self.document(conn, doc=doc_id, status="ready", content="测试".encode())
                conn.execute("""INSERT INTO closure_reviews(kind,source_id,outcome,note,document_id,reviewer,reviewed_at)
                                VALUES('ticket',?,'publish','',?,'admin','2026-12-09')""", (doc_id, doc_id))
            conn.execute("UPDATE documents SET filename=? WHERE id='generated'",
                         ("工单经验-ticket-" + "a" * 32 + ".md",))
            self.document(conn, doc="previous", status="ready", content="已归档".encode())
            conn.execute("UPDATE documents SET filename=? WHERE id='previous'",
                         ("工单经验-alarm-" + "b" * 32 + ".md",))
            closure.reopen_placeholder_reviews(conn, managed=True)
            closure.reopen_placeholder_reviews(conn, managed=True)
            states = {r["id"]: (r["status"], r["source_indexed"]) for r in conn.execute("SELECT * FROM documents")}
            self.assertEqual(states, {"generated": ("queued", 0), "previous": ("queued", 0),
                                      "independent": ("ready", 1)})
            self.assertEqual(conn.execute("SELECT count(*) FROM closure_reviews WHERE outcome IS NULL").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 2)
            task, = conn.execute("SELECT * FROM document_index_tasks WHERE document_id='generated'")
            self.start_attempt(conn, task)
        with self.assertRaises(sources.DocumentContentError):
            self.prepare(task)

    def test_upload_enqueue_and_frozen_inputs_share_the_caller_transaction(self):
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "rollback_fixture"), db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection)
            task = self.enqueue(connection, purpose="upload")
            self.assertEqual(task["anchor_change_revision"], 1)
            self.assertEqual(task["task_generation"], 1)
            self.assertEqual(task["source_filename"], "guide.txt")
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT change_type FROM knowledge_changes").fetchone()[0], "document_added")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE document_index_tasks SET source_filename='changed.txt'")
            raise RuntimeError("rollback_fixture")
        self.assertEqual(self.snapshot(), before)

    def test_rebuild_withdrawal_and_publication_each_bump_sequence_once(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection, status="ready")
            task = self.enqueue(connection)
            self.assertEqual(tuple(connection.execute("SELECT status,source_indexed FROM documents").fetchone()), ("queued", 0))
            self.start_attempt(connection, task)
        receipt = self.prepare(task)
        self.assertEqual(self.publish(receipt)["change_seq"], 2)
        self.assertTrue(self.publish(receipt)["replayed"])
        with db.connect() as connection:
            self.assertEqual([tuple(row) for row in connection.execute("SELECT change_type,change_seq FROM knowledge_changes ORDER BY change_seq")],
                             [("reindexed", 1), ("reindexed", 2)])
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 2)

    def test_business_facts_follow_managed_publication(self):
        with db.connect() as conn, freshness.write_transaction(conn):
            self.document(conn, content="采购申请由采购部审批。".encode())
            task = self.enqueue(conn, purpose="upload")
            self.start_attempt(conn, task)
        prepared = self.prepare(task)
        self.assertIn("BusinessEntity:kb:", next(iter(self.vectors.records.values()))[1]["ontology_entities"])
        self.publish(prepared)
        self.assertTrue(self.publish(prepared)["replayed"])
        with db.connect() as conn:
            self.assertEqual([tuple(r) for r in conn.execute("SELECT subject,predicate,target FROM ontology_links")],
                             [("采购申请", "审批方", "采购部")])

    def test_legacy_takeover_only_bumps_on_publish_and_is_idempotent(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection, status="indexing")
            task = self.enqueue(connection, purpose="legacy_takeover")
            self.assertEqual(self.enqueue(connection, purpose="legacy_takeover"), task)
            self.start_attempt(connection, task)
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 0)
        self.assertEqual(self.publish(self.prepare(task))["change_seq"], 1)

    def test_atomic_publish_and_readback_preserve_canonical_chunk_identity(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection)
            task = self.enqueue(connection, purpose="upload")
            self.start_attempt(connection, task)
        before = self.snapshot()
        receipt = self.prepare(task)
        self.assertEqual(self.snapshot(), before)
        source = receipt.source
        chunk = receipt.chunks[0]
        legacy_part = rag.document_parts(dict(id=source.document_id, version=source.version,
                                              filename=source.filename, content=source.content))[0]
        self.assertEqual(chunk.chunk_id, legacy_part[0])
        physical_id = f"{source.operation_id}:1:{chunk.chunk_id}"
        self.assertEqual(self.vectors.writes, [[physical_id]])
        self.assertEqual(self.vectors.removals, [])
        self.assertEqual(self.vectors.records[physical_id][1]["format"], "v2")
        with db.connect() as observer, db.connect() as writer, freshness.write_transaction(writer):
            result = managed.publish(writer, receipt)
            self.assertEqual(result["change_seq"], 2)
            self.assertEqual(observer.execute("SELECT status FROM documents").fetchone()[0], "queued")
            self.assertEqual(observer.execute("SELECT count(*) FROM document_chunks").fetchone()[0], 0)
            self.assertEqual(observer.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 1)
        with db.connect() as connection, patch.object(rag, "vector_store", side_effect=lambda references=(): FixtureStore(self.vectors, references)):
            self.assertEqual(tuple(connection.execute("""SELECT status,source_indexed,index_generation,published_index_attempt_no
                                                         FROM documents""").fetchone()), ("ready", 1, source.operation_id, 1))
            candidates, _ = citations.retrieve(connection, "kb", "user", [1.0])
            raw = json.dumps({"segments": [{"citations": [1], "text": chunk.excerpt}]})
            body, references, status, *_ = citations.validate(connection, "kb", "user", raw, candidates)
            self.assertEqual((body, references[0]["chunk_id"], status),
                             (chunk.excerpt + " [1]", chunk.chunk_id, "verified"))
            self.assertEqual(self.vectors.gets[-1], [physical_id])

    def test_publication_event_error_rolls_back_chunks_pointers_task_attempt_and_sequence(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection)
            task = self.enqueue(connection)
            self.start_attempt(connection, task)
            connection.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                                  VALUES('old','doc',1,'{}','old','old')""")
            connection.execute("""CREATE TRIGGER fail_reindex BEFORE INSERT ON knowledge_changes
                                  BEGIN SELECT RAISE(ABORT,'test_failure'); END""")
        receipt = self.prepare(task)
        before = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError):
            self.publish(receipt)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.vectors.removals, [])

    def test_expired_late_attempt_cannot_write_after_new_attempt_prepares_or_publishes(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection)
            task = self.enqueue(connection)
            self.start_attempt(connection, task)
        old = self.prepare(task)
        with db.connect() as connection, freshness.write_transaction(connection):
            connection.execute("UPDATE document_index_attempts SET lease_until=unixepoch()")
        with self.assertRaisesRegex(managed.IndexRejected, "index_attempt_not_publishable"):
            self.publish(old)
        with db.connect() as connection, freshness.write_transaction(connection):
            self.start_attempt(connection, task, 2)
        new = self.prepare(task, 2)
        before = self.snapshot()
        with self.assertRaisesRegex(managed.IndexRejected, "stale_index_attempt"):
            self.publish(old)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.publish(new)["change_seq"], 1)
        with self.assertRaisesRegex(managed.IndexRejected, "stale_index_attempt"):
            self.publish(old)
        self.assertNotEqual(self.vectors.writes[0], self.vectors.writes[1])

    def test_newest_enqueue_wins_even_when_old_task_finishes_first(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection)
            first = self.enqueue(connection)
            self.start_attempt(connection, first)
        late = self.prepare(first)
        with db.connect() as connection, freshness.write_transaction(connection):
            newest = self.enqueue(connection)
            self.start_attempt(connection, newest)
        before = self.snapshot()
        with self.assertRaisesRegex(managed.IndexRejected, "stale_index_attempt"):
            self.publish(late)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.publish(self.prepare(newest))["change_seq"], 1)

    def test_original_bytes_changed_after_preparation_reject_publication(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection)
            task = self.enqueue(connection)
            self.start_attempt(connection, task)
        receipt = self.prepare(task)
        with db.connect() as connection:
            connection.execute("UPDATE documents SET content=X'31' WHERE id='doc'")
        before = self.snapshot()
        with self.assertRaisesRegex(managed.IndexRejected, "index_source_changed"):
            self.publish(receipt)
        self.assertEqual(self.snapshot(), before)

    def test_managed_pointer_to_prior_attempt_retires_only_after_replacement(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection)
            first = self.enqueue(connection)
            self.start_attempt(connection, first)
        self.publish(self.prepare(first))
        with db.connect() as connection, freshness.write_transaction(connection):
            second = self.enqueue(connection)
            self.start_attempt(connection, second)
        second_receipt = self.prepare(second)
        self.assertEqual(self.publish(second_receipt)["change_seq"], 3)
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT state FROM document_index_attempts WHERE operation_id=?",
                                                (first["operation_id"],)).fetchone()[0], "retired")
            self.assertEqual(connection.execute("SELECT index_generation FROM documents").fetchone()[0], second["operation_id"])
        self.assertEqual(self.vectors.removals, [])

    def test_partial_chroma_failure_and_incomplete_readback_never_create_receipt(self):
        content = "\n\n".join(f"Separate retention paragraph {i}." for i in range(34)).encode()
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection, content=content)
            task = self.enqueue(connection)
            self.start_attempt(connection, task)
        before = self.snapshot()
        actual_upsert = self.vectors.upsert
        def partial(**batch):
            if self.vectors.writes:
                raise RuntimeError("fixture_partial_chroma_write")
            actual_upsert(**batch)
        with patch.object(self.vectors, "upsert", side_effect=partial), self.assertRaises(RuntimeError):
            self.prepare(task)
        self.assertEqual(len(self.vectors.records), 32)
        self.assertEqual(self.snapshot(), before)
        with patch.object(self.vectors, "get", return_value={"ids": [], "documents": [], "metadatas": []}):
            with self.assertRaisesRegex(managed.IndexRejected, "index_vector_readback_mismatch"):
                self.prepare(task)
        self.assertEqual(self.snapshot(), before)

    def test_v1_existing_event_identity_cannot_be_replayed_as_new_publication(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            self.document(connection, content=b"Old registered source.")
            digest = hashlib.sha256(b"Old registered source.").hexdigest()
            prev, after = [freshness.version_hash(1, digest, "shared", rev) for rev in range(2)]
            connection.execute("UPDATE documents SET current_task_generation=1,change_revision=1")
            connection.execute("""
                INSERT INTO document_index_tasks(operation_id,tenant_id,kb_id,document_id,task_generation,
                    anchor_change_revision,hash_rule_version,origin,source_version,source_classification,
                    source_content_digest,source_filename,prev_version_hash,new_version_hash)
                VALUES('v1-operation','local','kb','doc',1,1,1,'managed',1,'shared',?,'guide.txt',?,?)
            """, (digest, prev, after))
            task = {"operation_id": "v1-operation"}
            self.start_attempt(connection, task)
        receipt = self.prepare(task)
        self.assertEqual((receipt.source.hash_rule_version, receipt.source.published_hash), (1, after))
        with db.connect() as connection, freshness.write_transaction(connection):
            freshness.record_change(connection, kb_id="kb", document_id="doc", change_type="reindexed",
                                    prev_version_hash=prev, new_version_hash=after, prev_version=1, new_version=1)
        before = self.snapshot()
        with self.assertRaisesRegex(managed.IndexRejected, "legacy_identity_ambiguous"):
            self.publish(receipt)
        self.assertEqual(self.snapshot(), before)

    def test_legacy_delayed_retry_allows_other_files_to_finish(self):
        with db.connect() as conn:
            for key in ("slow", "bad", "ok"):
                self.document(conn, key)
        stop = threading.Event()
        with (patch.object(main.time, "monotonic", return_value=0) as now,
              patch.object(rag, "index_document", side_effect=[TimeoutError(), ValueError("bad"), 1, 2]) as index):
            def tick(_):
                if now.return_value:
                    stop.set()
                now.return_value = 6
            with patch.object(stop, "wait", side_effect=tick):
                main.worker(stop)
        self.assertEqual([call.args[0]["id"] for call in index.call_args_list], ["slow", "bad", "ok", "slow"])
        with db.connect() as conn:
            rows = conn.execute("SELECT status,error,chunk_count FROM documents ORDER BY rowid")
            self.assertEqual(list(map(tuple, rows)), [("ready", None, 2), ("failed", "bad", 0), ("ready", None, 1)])

    def test_legacy_transport_retry_is_bounded(self):
        with db.connect() as conn:
            self.document(conn)
        stop = threading.Event()
        with (patch.object(main, "LEGACY_INDEX_DELAYS", (0, 0)),
              patch.object(rag, "index_document", side_effect=ConnectionError()) as index,
              patch.object(stop, "wait", side_effect=lambda _: stop.set())):
            main.worker(stop)
        self.assertEqual(index.call_count, 3)
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT status FROM documents").fetchone()[0], "failed")

    def test_legacy_production_upload_rebuild_and_worker_call_no_new_primitives(self):
        stop = threading.Event()
        def legacy_embed(texts):
            stop.set()
            return self.embeddings(texts)
        with (patch.object(managed, "enqueue", wraps=managed.enqueue) as enqueue,
              patch.object(managed, "prepare_vectors", wraps=managed.prepare_vectors) as prepare,
              patch.object(managed, "publish", wraps=managed.publish) as publish,
              patch.object(index_tasks, "reserve", wraps=index_tasks.reserve) as reserve,
              patch.object(rag, "vector_store", side_effect=lambda references=(): FixtureStore(self.vectors, references)),
              patch.object(rag, "embeddings") as embeddings):
            with db.connect() as connection:
                connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'operator','unused','admin')")
            actor = {"id": 1, "username": "operator", "token_version": 0}
            file = UploadFile(file=io.BytesIO(b"Legacy worker document."), filename="legacy.txt")
            document = main.upload_document("kb", file, "shared", None, actor)["id"]
            embeddings.return_value.embed_documents.side_effect = legacy_embed
            main.worker(stop)
            main.rebuild("kb", document, actor)
            stop.clear()
            main.worker(stop)
        self.assertEqual([call.call_count for call in (enqueue, prepare, publish, reserve)], [0, 0, 0, 0])
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 0)
            self.assertEqual(tuple(connection.execute("SELECT status,published_index_attempt_no FROM documents").fetchone()),
                             ("ready", None))
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases").fetchone()[0], 0)

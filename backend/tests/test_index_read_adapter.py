import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import citations
import db
import freshness
import index_tasks
import rag
from vector_test_support import FixtureStore
import sources


class VectorFixture:
    """Apply IDs and scope before Top-K, as verified on the Chroma replica."""

    def __init__(self):
        self.records = {}
        self.queries = []
        self.gets = []

    def query(self, *, query_embeddings, n_results, where, include, ids=None):
        self.queries.append((ids, n_results))
        allowed = set(where["document_id"]["$in"])
        selected = self.records if ids is None else (item for item in ids if item in self.records)
        ranked = [
            (item, *self.records[item]) for item in selected
            if self.records[item][1]["document_id"] in allowed
        ]
        ranked.sort(key=lambda row: row[3])
        ranked = ranked[:n_results]
        return {key: [[row[i] for row in ranked]]
                for i, key in enumerate(("ids", "documents", "metadatas", "distances"))}

    def get(self, *, ids, include):
        self.gets.append(ids)
        keys = [item for item in ids if item in self.records]
        return {"ids": keys, "documents": [self.records[item][0] for item in keys],
                "metadatas": [self.records[item][1] for item in keys]}


class IndexReadAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(tmp.name)))
        self.enterContext(patch.dict(os.environ, {"RAG_MAX_DISTANCE": "0.75"}))
        self.vectors = VectorFixture()
        self.enterContext(patch.object(rag, "vector_store", side_effect=lambda references=(): FixtureStore(self.vectors, references)))
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','knowledge','')")

    def add(self, connection, number, *, chunk_id=None, classification="shared", status="ready"):
        doc = f"doc-{number}"
        quote = f"Document {number} records retention for {number + 10} days."
        name = f"doc-{number}.txt"
        chunk_id = f"chunk-{number}" if chunk_id is None else chunk_id
        locator = {"kind": "paragraph", "paragraph_no": 1, "start": 0, "end": len(quote)}
        connection.execute("""INSERT INTO documents
            (id,kb_id,filename,content,status,classification,source_indexed,index_generation)
            VALUES(?,'kb',?,?,?,?,1,'legacy-uuid')
        """, (doc, name, quote.encode(), status, classification))
        connection.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
            VALUES(?,?,1,?,?,?)""", (chunk_id, doc, json.dumps(locator), quote, sources.digest(quote)))
        self.vectors.records[chunk_id] = (quote, {"document_id": doc, "kb_id": "kb", "version": 1}, 0.01 * number)
        return doc, chunk_id, quote

    def publish(self, connection, doc, chunk_id):
        task = index_tasks.reserve(connection, kb_id="kb", document_id=doc, hash_rule_version=2)
        operation = task["operation_id"]
        connection.execute("INSERT INTO document_index_attempts(operation_id,attempt_no,state) VALUES(?,1,'published')",
                           (operation,))
        connection.execute("UPDATE document_index_tasks SET published_attempt_no=1,state='published' WHERE operation_id=?",
                           (operation,))
        connection.execute("UPDATE documents SET index_generation=?,published_index_attempt_no=1 WHERE id=?", (operation, doc))
        ref = rag.VectorReference(chunk_id, doc, "kb", 1, operation, 1)
        text, old_metadata, distance = self.vectors.records[chunk_id]
        metadata = {**old_metadata, "format": "v2", "operation_id": operation, "attempt_no": 1, "chunk_id": chunk_id}
        self.vectors.records[ref.physical_id] = text, metadata, distance
        return ref

    def validate_first(self, connection, candidates, text, role="user"):
        raw = json.dumps({"segments": [{"text": text, "citations": [1]}]})
        return citations.validate(connection, "kb", role, raw, candidates)

    def test_eleven_legacy_documents_same_count_and_exact_answer_bytes(self):
        with db.connect() as connection:
            docs = [self.add(connection, number) for number in range(1, 12)]
        with db.connect() as connection:
            old_result = self.vectors.query(query_embeddings=[[1]], n_results=5,
                where={"document_id": {"$in": [doc[0] for doc in docs]}}, include=[])
            before = old_result["documents"][0][0].encode() + b" [1]"
            candidates, _ = citations.retrieve(connection, "kb", "user", [1])
            body, refs, status, *_ = self.validate_first(connection, candidates, docs[0][2])
        ids, count = self.vectors.queries[-1]
        self.assertEqual(set(ids), {doc[1] for doc in docs})
        self.assertEqual((count, len(candidates)), (10, len(old_result["ids"][0])))
        self.assertEqual([c["chunk_id"] for c in candidates.values()], old_result["ids"][0])
        self.assertEqual((body.encode(), status, refs[0]["chunk_id"]), (before, "verified", docs[0][1]))
        self.assertEqual(self.vectors.gets[-1], [docs[0][1]])

    def test_mixed_eleven_documents_pre_rank_excludes_legacy_residue_and_unpublished_attempts(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            docs = [self.add(connection, number) for number in range(1, 12)]
            doc, chunk, text = docs[0]
            ref = self.publish(connection, doc, chunk)
        _, metadata, _ = self.vectors.records[ref.physical_id]
        self.vectors.records[chunk] = ("obsolete", self.vectors.records[chunk][1], -1)
        # More than Top-2K residual records at better distances.
        for i in range(20):
            self.vectors.records[f"{ref.operation_id}:2:residual-{i}"] = "obsolete", {**metadata, "attempt_no": 2}, -1
        with db.connect() as connection:
            trace = {}
            candidates, _ = citations.retrieve(connection, "kb", "user", [1], trace=trace, limit=11)
            body, refs, status, *_ = self.validate_first(connection, candidates, text)
        ids, count = self.vectors.queries[-1]
        self.assertEqual((len(self.vectors.queries), count, len(candidates)), (1, 22, 11))
        self.assertEqual(set(ids), {ref.physical_id, *(item[1] for item in docs[1:])})
        self.assertEqual([item["chunk_id"] for item in candidates.values()], [item[1] for item in docs])
        self.assertEqual((body, refs[0]["chunk_id"], status), (text + " [1]", chunk, "verified"))
        self.assertEqual(self.vectors.gets[-1], [ref.physical_id])
        self.assertEqual(len(trace["recalled"]), 11)

    def test_merge_prefers_verified_managed_even_if_legacy_distance_is_better(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            doc, chunk, _ = self.add(connection, 1)
            managed = self.publish(connection, doc, chunk)
        legacy = rag.VectorReference(chunk, doc, "kb", 1)
        text, metadata, _ = self.vectors.records[chunk]
        self.vectors.records[chunk] = text, metadata, -1
        hits = rag.search([1], [doc], limit=2, references=[legacy, managed])
        self.assertEqual([(hit["chunk_id"], hit["metadata"]["format"]) for hit in hits], [(chunk, "v2")])
        self.assertEqual(len(self.vectors.queries), 1)

    def test_legacy_id_matching_new_shape_still_uses_legacy_identity(self):
        old_id = "a" * 32 + ":1:" + "b" * 64
        with db.connect() as connection:
            _, _, quote = self.add(connection, 1, chunk_id=old_id)
        self.assertIsNotNone(rag.PUBLISHED_VECTOR_ID.fullmatch(old_id))
        with db.connect() as connection:
            candidates, _ = citations.retrieve(connection, "kb", "user", [1])
            body, refs, status, *_ = self.validate_first(connection, candidates, quote)
        self.assertEqual((body, refs[0]["chunk_id"], status), (quote + " [1]", old_id, "verified"))

    def test_publication_faults_are_distinct_and_excluded_before_query(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            doc, chunk, _ = self.add(connection, 1)
            ref = self.publish(connection, doc, chunk)
            healthy = self.add(connection, 2)
        for fault, reason in ((None, "index_operation_invalid"), ("absent", "index_task_missing"),
                              (ref.operation_id, "index_attempt_cleanup")):
            with self.subTest(reason=reason), db.connect() as connection:
                connection.execute("DROP TRIGGER IF EXISTS index_publication_update")
                connection.execute("DROP TRIGGER IF EXISTS index_attempt_transition")
                connection.execute("PRAGMA ignore_check_constraints=ON")
                candidate = sources.public_citation(citations.chunk(connection, chunk), 1)
                connection.execute("UPDATE documents SET index_generation=? WHERE id=?", (fault, doc))
                if fault == ref.operation_id:
                    connection.execute("UPDATE document_index_attempts SET state='cleanup_pending' WHERE operation_id=?", (fault,))
                candidates, _ = citations.retrieve(connection, "kb", "user", [1])
                self.assertEqual([item["chunk_id"] for item in candidates.values()], [healthy[1]])
                self.assertEqual(self.vectors.queries[-1][0], [healthy[1]])
                before = len(self.vectors.gets)
                _, _, _, checks, _ = self.validate_first(connection, {1: candidate}, candidate["excerpt"])
                self.assertEqual(checks, [(1, chunk, reason)])
                self.assertEqual(len(self.vectors.gets), before)

    def test_missing_managed_vector_excludes_only_that_chunk_without_legacy_fallback(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            doc, chunk, quote = self.add(connection, 1)
            other, other_chunk, _ = self.add(connection, 2)
            ref = self.publish(connection, doc, chunk)
            connection.execute("UPDATE document_chunks SET document_id=? WHERE chunk_id=?", (doc, other_chunk))
            other_text, _, _ = self.vectors.records[other_chunk]
            _, metadata, _ = self.vectors.records[ref.physical_id]
            self.vectors.records[ref.operation_id + ":1:" + other_chunk] = (other_text, {**metadata, "chunk_id": other_chunk}, 0.02)
            # Give both equivalent canonical chunks valid original text/locator.
            locator = connection.execute("SELECT locator FROM document_chunks WHERE chunk_id=?", (chunk,)).fetchone()[0]
            connection.execute("UPDATE document_chunks SET excerpt=?,digest=?,locator=? WHERE chunk_id=?",
                               (quote, sources.digest(quote), locator, other_chunk))
            self.vectors.records[ref.operation_id + ":1:" + other_chunk] = (quote, {**metadata, "chunk_id": other_chunk}, 0.02)
            original = sources.public_citation(citations.chunk(connection, chunk), 1)
        del self.vectors.records[ref.physical_id]
        with db.connect() as connection:
            candidates, _ = citations.retrieve(connection, "kb", "user", [1])
            self.assertEqual([item["chunk_id"] for item in candidates.values()], [other_chunk])
            _, _, _, checks, _ = self.validate_first(connection, {1: original}, quote)
        self.assertEqual(checks, [(1, chunk, "index_vector_missing")])
        self.assertEqual(self.vectors.gets[-1], [ref.physical_id])

    def test_deleting_and_forbidden_candidates_never_reach_vector_get(self):
        with db.connect() as connection:
            deleting = self.add(connection, 1, status="deleting")
            restricted = self.add(connection, 2, classification="restricted")
        with db.connect() as connection:
            for (doc, chunk, quote), reason in ((deleting, "version_unavailable"), (restricted, "forbidden")):
                candidate = sources.public_citation(citations.chunk(connection, chunk), 1)
                _, _, _, checks, _ = self.validate_first(connection, {1: candidate}, quote)
                self.assertEqual(checks, [(1, chunk, reason)])
        self.assertEqual(self.vectors.gets, [])

    def test_managed_metadata_for_wrong_attempt_is_rejected(self):
        with db.connect() as connection, freshness.write_transaction(connection):
            doc, chunk, _ = self.add(connection, 1)
            ref = self.publish(connection, doc, chunk)
        text, metadata, distance = self.vectors.records[ref.physical_id]
        self.vectors.records[ref.physical_id] = text, {**metadata, "attempt_no": 2}, distance
        with db.connect() as connection:
            candidates, _ = citations.retrieve(connection, "kb", "user", [1])
        self.assertEqual(candidates, {})

    def test_original_k_and_distance_threshold_are_preserved_with_trace_limit(self):
        with db.connect() as connection:
            docs = [self.add(connection, number) for number in range(1, 7)]
        for _, chunk, _ in docs:
            text, metadata, distance = self.vectors.records[chunk]
            self.vectors.records[chunk] = text, metadata, distance + 0.70
        with db.connect() as connection:
            trace = {}
            candidates, _ = citations.retrieve(connection, "kb", "user", [1], trace, limit=6)
        self.assertEqual(self.vectors.queries[-1][1], 12)
        self.assertEqual((len(trace["recalled"]), len(candidates)), (6, 5))

    def test_empty_and_over_limit_never_open_vector_store(self):
        with patch.object(self.vectors, "query") as query:
            self.assertEqual(rag.search([1], ["d"], references=[]), [])
            with self.assertLogs(rag.log, level="WARNING") as events:
                refs = (rag.VectorReference(str(i), "d", "kb", 1) for i in range(50_001))
                self.assertEqual(rag.search([1], ["d"], references=refs), [])
            query.assert_not_called()
        self.assertIn("reason=index_query_id_limit count=50001 limit=50000", events.output[0])

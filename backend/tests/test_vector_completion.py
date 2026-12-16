import json
import os
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import qdrant_connection
import citations
import db
import freshness
import index_tasks
import rag
import sources
import vector_store as storage


class VectorCompletionTests(unittest.TestCase):
    def test_qdrant_chunks_omit_missing_ids_and_preserve_complete_payload(self):
        payload = {"physical_id": "op:1:chunk", "chunk_id": "chunk", "document_id": "doc", "kb_id": "kb",
                   "version": 1, "excerpt": "original excerpt", "format": "v2"}
        connection = Mock()
        connection.retrieve.return_value = [SimpleNamespace(id=storage.point_id("op:1:chunk"), payload=payload)]
        with patch.object(qdrant_connection, "client", return_value=nullcontext(connection)):
            chunks = storage.QdrantVectorStore(None).get_chunks(["op:1:chunk", "missing", "op:1:chunk"])
        self.assertEqual(chunks, {"op:1:chunk": ("original excerpt", payload)})
        self.assertNotIn("missing", chunks)
        self.assertTrue(all(value is not None for value in chunks.values()))
        connection.retrieve.assert_called_once_with(storage.COLLECTION_NAME,
            ids=[storage.point_id("op:1:chunk"), storage.point_id("missing")], with_payload=True, with_vectors=False)
        connection.scroll.assert_not_called()

    def test_qdrant_chunk_keys_follow_requested_uuid_mapping_even_when_payload_is_inconsistent(self):
        connection = Mock()
        wrong = {"document_id": "wrong-doc", "version": 2, "excerpt": "text"}
        connection.retrieve.return_value = [SimpleNamespace(id=storage.point_id("physical"), payload=wrong)]
        with patch.object(qdrant_connection, "client", return_value=nullcontext(connection)):
            self.assertEqual(storage.QdrantVectorStore(None).get_chunks(["physical"]), {"physical": ("text", wrong)})

    def test_qdrant_get_chunks_batches_retrieve_without_scanning_collection(self):
        ids = [str(i) for i in range(260)]
        connection = Mock()
        connection.retrieve.return_value = []
        with patch.object(qdrant_connection, "client", return_value=nullcontext(connection)):
            self.assertEqual(storage.QdrantVectorStore(None).get_chunks(iter(ids)), {})
        self.assertEqual([len(call.kwargs["ids"]) for call in connection.retrieve.call_args_list], [128, 128, 4])
        connection.scroll.assert_not_called()

    def test_empty_chunk_request_performs_no_storage_io(self):
        with patch.object(qdrant_connection, "client") as client:
            self.assertEqual(storage.QdrantVectorStore(None).get_chunks([]), {})
        client.assert_not_called()

    def test_delete_by_kb_counts_exact_scope_then_deletes_and_waits(self):
        connection = Mock()
        connection.count.return_value.count = 3
        with patch.object(qdrant_connection, "client", return_value=nullcontext(connection)):
            self.assertEqual(storage.QdrantVectorStore(None).delete_by_kb("kb"), 3)
        counted = connection.count.call_args
        deleted = connection.delete.call_args
        self.assertTrue(counted.kwargs["exact"])
        scope = counted.kwargs["count_filter"]
        self.assertEqual(scope.must[0].key, "kb_id")
        self.assertEqual(scope.must[0].match.value, "kb")
        self.assertEqual(scope, deleted.kwargs["points_selector"].filter)
        self.assertTrue(deleted.kwargs["wait"])
        self.assertEqual([call[0] for call in connection.method_calls], ["count", "delete"])



    def test_qdrant_null_payload_is_rejected_instead_of_normalized(self):
        connection = Mock()
        connection.retrieve.return_value = [SimpleNamespace(id=storage.point_id("exists"), payload=None)]
        with patch.object(qdrant_connection, "client", return_value=nullcontext(connection)):
            with self.assertRaisesRegex(ValueError, "qdrant_payload_not_dict"):
                storage.QdrantVectorStore(None).get_chunks(["exists"])


class CitationReadbackReasonTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DATA", Path(folder)))
        self.enterContext(patch.dict(os.environ, {"KB_SQL_BACKEND": "sqlite"}))
        db.init()
        self.quote = "Backups are retained for thirty days."
        self.references = {}
        with db.connect() as connection:
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','test','')")
            for kind in ['legacy', 'managed']:
                locator = json.dumps({"kind": "paragraph", "paragraph_no": 1, "start": 0, "end": len(self.quote)})
                connection.execute("""INSERT INTO documents(id,kb_id,filename,content,status,source_indexed)
                    VALUES(?,'kb','manual.txt',?,'ready',1)""", (kind, self.quote.encode()))
                connection.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                    VALUES(?,?,1,?,?,?)""", (kind + '-chunk', kind, locator, self.quote, sources.digest(self.quote)))
                operation = None
                if kind == 'managed':
                    connection.commit()
                    with freshness.write_transaction(connection):
                        task = index_tasks.reserve(connection, kb_id='kb', document_id=kind, hash_rule_version=2)
                        operation = task['operation_id']
                        connection.execute("INSERT INTO document_index_attempts(operation_id,attempt_no,state) VALUES(?,1,'published')", (operation,))
                        connection.execute("UPDATE document_index_tasks SET published_attempt_no=1,state='published' WHERE operation_id=?", (operation,))
                        connection.execute("UPDATE documents SET index_generation=?,published_index_attempt_no=1 WHERE id=?", (operation, kind))
                self.references[kind] = rag.VectorReference(kind + '-chunk', kind, 'kb', 1, operation, 1 if operation else None)

    def check(self, kind, fault):
        reference = self.references[kind]
        payload = {"document_id": kind, "kb_id": "kb", "version": 1}
        if kind == 'managed':
            payload.update(format='v2', operation_id=reference.operation_id, attempt_no=1, chunk_id=reference.chunk_id)
        text = self.quote
        if fault == 'missing_document_id':
            payload.pop('document_id')
        elif fault == 'payload_mismatch':
            payload['version'] = 2
        elif fault == 'excerpt_mismatch':
            text = 'Changed vector excerpt.'
        connection = Mock()
        connection.retrieve.return_value = [] if fault == 'missing' else [SimpleNamespace(
            id=storage.point_id(reference.physical_id), payload={**payload, 'physical_id': reference.physical_id, 'excerpt': text})]
        store = storage.QdrantVectorStore(None)
        binding = patch.object(qdrant_connection, 'client', return_value=nullcontext(connection))
        with binding, patch.object(rag, 'vector_store', return_value=store), db.connect() as connection:
            candidate = sources.public_citation(citations.chunk(connection, reference.chunk_id), 1)
            output = citations.validate(connection, 'kb', 'user', json.dumps({"segments": [{"text": self.quote, "citations": [1]}]}), {1: candidate})
        return output

    def test_missing_physical_ids_preserve_managed_and_legacy_error_attribution(self):
        for kind, reason in [('managed', 'index_vector_missing'), ('legacy', 'chunk_missing')]:
            with self.subTest(kind=kind):
                self.assertEqual(self.check(kind, 'missing')[3][0][2], reason)


    def test_dict_missing_document_id_is_mismatch_for_both_cohorts(self):
        for kind in ['legacy', 'managed']:
            with self.subTest(kind=kind):
                self.assertEqual(self.check(kind, 'missing_document_id')[3][0][2], 'index_vector_mismatch')

    def test_payload_and_excerpt_mismatch_keep_existing_reasons(self):
        for kind in ['legacy', 'managed']:
            for fault, reason in [('payload_mismatch', 'index_vector_mismatch'), ('excerpt_mismatch', 'content_mismatch')]:
                with self.subTest(kind=kind, fault=fault):
                    self.assertEqual(self.check(kind, fault)[3][0][2], reason)


if __name__ == "__main__":
    unittest.main()

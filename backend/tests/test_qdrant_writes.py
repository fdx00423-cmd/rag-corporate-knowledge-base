import os
import subprocess
import sys
import unittest
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from qdrant_client.models import Distance, PayloadSchemaType, VectorParams

import qdrant_connection
import vector_store as storage


class QdrantWriteTests(unittest.TestCase):
    def test_collection_override_is_startup_only_and_default_is_unchanged(self):
        script = 'import vector_store; print(vector_store.COLLECTION_NAME)'
        environment = dict(os.environ)
        environment.pop('QDRANT_COLLECTION_NAME', None)
        default = subprocess.check_output([sys.executable, '-B', '-c', script], env=environment, text=True).strip()
        environment['QDRANT_COLLECTION_NAME'] = 'eval_hard_isolated_fixture'
        isolated = subprocess.check_output([sys.executable, '-B', '-c', script], env=environment, text=True).strip()
        self.assertEqual(default, 'enterprise_documents_v2')
        self.assertEqual(isolated, 'eval_hard_isolated_fixture')

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"EMBED_MODEL": "configured-model", "QDRANT_URL": "http://qdrant:6333"}))
        self.connection = Mock()
        self.enterContext(patch.object(qdrant_connection, "client", return_value=nullcontext(self.connection)))
        self.dimension = Mock(return_value=7)
        self.store = storage.QdrantVectorStore(self.dimension)

    def info(self, *, size=7, metadata=None, count=1):
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(vectors=VectorParams(size=size, distance=Distance.COSINE)),
                                                      metadata=metadata if metadata is not None else {"embed_model": "configured-model", "dimension": 7}),
                               payload_schema={}, points_count=count)

    @staticmethod
    def payload(**extra):
        return {"chunk_id": "canonical-chunk", "document_id": "doc", "kb_id": "kb", "version": 1,
                "filename": "file.txt", "classification": "shared", "locator": '{"kind":"paragraph","paragraph":1}',
                "format": "v2", **extra}

    def test_point_id_is_exact_uuid5_and_identical_for_1000_calls(self):
        physical = "operation:1:canonical-chunk"
        expected = str(uuid.uuid5(uuid.NAMESPACE_URL, physical))
        self.assertEqual({storage.point_id(physical) for _ in range(1000)}, {expected})
        self.assertNotEqual(storage.point_id(physical), storage.point_id("operation:2:canonical-chunk"))
        script = "from vector_store import point_id; print(point_id('operation:1:canonical-chunk'))"
        for _ in range(2):
            result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), expected)

    def test_payload_preserves_both_ids_and_scalar_fields_without_mutating_input(self):
        payload = self.payload()
        original = payload.copy()
        self.store.upsert(["operation:1:canonical-chunk"], [[1.] * 7], ["original excerpt"], [payload])
        point = self.connection.upsert.call_args.kwargs["points"][0]
        self.assertEqual(point.id, storage.point_id("operation:1:canonical-chunk"))
        self.assertEqual(point.payload, {**original, "physical_id": "operation:1:canonical-chunk", "excerpt": "original excerpt"})
        self.assertEqual(payload, original)
        self.assertTrue(all(type(value) in (str, int, float, bool) for value in point.payload.values()))
        self.assertEqual(point.payload["locator"], original["locator"])
        self.assertTrue(self.connection.upsert.call_args.kwargs["wait"])

    def test_legacy_chunk_id_is_the_unchanged_physical_id(self):
        payload = self.payload()
        payload.pop("chunk_id")
        payload.pop("format")
        self.store.upsert(["legacy-hash"], [[1.] * 7], ["text"], [payload])
        point = self.connection.upsert.call_args.kwargs["points"][0]
        self.assertEqual(point.payload["physical_id"], "legacy-hash")
        self.assertEqual(point.payload["chunk_id"], "legacy-hash")

    def test_non_scalar_or_non_string_locator_and_missing_fields_never_write(self):
        for payload in [self.payload(locator={"kind": "paragraph"}), self.payload(extra=[1]), {"locator": "{}"}]:
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "invalid_qdrant_scalar_payload"):
                self.store.upsert(["id"], [[1.] * 7], ["text"], [payload])
        self.connection.upsert.assert_not_called()

    def test_batches_are_bounded_and_length_mismatch_never_writes(self):
        self.store.upsert([str(i) for i in range(65)], [[1.] * 7] * 65, ["text"] * 65, [self.payload()] * 65)
        self.assertEqual([len(call.kwargs["points"]) for call in self.connection.upsert.call_args_list], [32, 32, 1])
        self.connection.reset_mock()
        with self.assertRaises(ValueError):
            self.store.upsert(["1", "2"], [[1.] * 7], ["text"], [self.payload()])
        self.connection.upsert.assert_not_called()

    def test_exact_readback_restores_physical_ids_and_original_managed_metadata(self):
        physical = "operation:1:canonical-chunk"
        original = self.payload()
        raw = {**original, "physical_id": physical, "excerpt": "text"}
        self.connection.retrieve.return_value = [SimpleNamespace(id=storage.point_id(physical), payload=raw.copy())]
        for _ in range(2):
            observed = self.store.get_by_ids([physical])
            self.assertEqual(observed, {"ids": [physical], "documents": ["text"], "metadatas": [original]})
        self.assertEqual(self.connection.retrieve.call_args.kwargs["ids"], [storage.point_id(physical)])
        self.assertFalse(self.connection.retrieve.call_args.kwargs["with_vectors"])
        self.assertEqual(self.connection.retrieve.return_value[0].payload, raw)

    def test_readback_rejects_corrupted_reverse_mapping(self):
        self.connection.retrieve.return_value = [SimpleNamespace(id=storage.point_id("other"), payload={"physical_id": "physical"})]
        with self.assertRaisesRegex(ValueError, "qdrant_physical_id_mismatch"):
            self.store.get_by_ids(["physical"])

    def test_scoped_delete_uses_both_fields_and_waits_for_completion(self):
        self.store.delete_by_document("doc", kb_id="kb")
        selector = self.connection.delete.call_args.kwargs["points_selector"]
        self.assertEqual({condition.key: condition.match.value for condition in selector.filter.must},
                         {"document_id": "doc", "kb_id": "kb"})
        self.assertTrue(self.connection.delete.call_args.kwargs["wait"])

    def test_existing_metadata_dimension_mismatch_is_rejected_without_repair(self):
        self.connection.collection_exists.return_value = True
        self.connection.get_collection.return_value = self.info(metadata={"embed_model": "configured-model", "dimension": 99})
        with self.assertRaisesRegex(RuntimeError, "metadata 维度不匹配.*http://qdrant:6333"):
            self.store.ensure_ready()
        self.connection.update_collection.assert_not_called()
        self.connection.create_payload_index.assert_not_called()

    def test_model_mismatch_and_missing_metadata_on_populated_collection_are_rejected(self):
        self.connection.collection_exists.return_value = True
        for metadata in [{"embed_model": "other", "dimension": 7}, {}]:
            self.connection.get_collection.return_value = self.info(metadata=metadata)
            with self.subTest(metadata=metadata), self.assertRaises(RuntimeError):
                self.store.ensure_ready()
        self.connection.update_collection.assert_not_called()

    def test_empty_previous_stage_collection_can_be_adopted_only_after_dimension_check(self):
        self.connection.collection_exists.return_value = True
        self.connection.get_collection.return_value = self.info(metadata={}, count=0)
        self.store.ensure_ready()
        self.connection.update_collection.assert_called_once_with(storage.COLLECTION_NAME,
                                            metadata={"embed_model": "configured-model", "dimension": 7})
        self.dimension.assert_called_once()
        self.connection.reset_mock()
        self.connection.get_collection.return_value = self.info(size=8, metadata={}, count=0)
        with self.assertRaisesRegex(RuntimeError, "维度不匹配"):
            self.store.ensure_ready()
        self.connection.update_collection.assert_not_called()

    def test_new_collection_records_model_dimension_and_creates_three_payload_indexes(self):
        self.connection.collection_exists.return_value = False
        self.connection.get_collection.return_value = self.info(count=0)
        self.store.ensure_ready()
        self.assertEqual(self.connection.create_collection.call_args.kwargs["metadata"],
                         {"embed_model": "configured-model", "dimension": 7})
        schemas = {call.kwargs["field_name"]: call.kwargs["field_schema"] for call in self.connection.create_payload_index.call_args_list}
        self.assertEqual(schemas, {"document_id": PayloadSchemaType.KEYWORD, "kb_id": PayloadSchemaType.KEYWORD,
                                  "version": PayloadSchemaType.INTEGER})

    def test_search_without_references_performs_no_storage_io(self):
        self.assertEqual(self.store.search([1.] * 7, ["doc"], 5, False), [])
        self.connection.query_points.assert_not_called()


if __name__ == "__main__":
    unittest.main()

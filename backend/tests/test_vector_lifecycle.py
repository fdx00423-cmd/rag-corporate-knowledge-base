import os
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import db
import main
import qdrant_connection
import rag
import vector_store
from qdrant_client.models import VectorParams, Distance


class VectorLifecycleTests(unittest.TestCase):
    def test_validate_backend_values_and_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(vector_store.validate_backend(), 'qdrant')
        with patch.dict(os.environ, {'VECTOR_BACKEND': 'unknown', 'VECTOR_WRITE_MODE': 'backend'}):
            with self.assertRaisesRegex(ValueError, 'unsupported_vector_backend'):
                vector_store.validate_backend()
        with patch.dict(os.environ, {'VECTOR_BACKEND': 'qdrant', 'VECTOR_WRITE_MODE': 'dual'}):
            with self.assertRaisesRegex(ValueError, 'unsupported_vector_write_mode'):
                vector_store.validate_backend()

    def test_qdrant_creation_uses_configured_embedding_model_and_is_idempotent(self):
        connection = Mock()
        connection.collection_exists.side_effect = [False, True]
        connection.get_collection.return_value = SimpleNamespace(
            config=SimpleNamespace(params=SimpleNamespace(vectors=VectorParams(size=7, distance=Distance.COSINE)),
                                   metadata={"embed_model": "custom-embedding-model", "dimension": 7}), payload_schema={})
        rag.embeddings.cache_clear()
        self.addCleanup(rag.embeddings.cache_clear)
        with (patch.dict(os.environ, {"VECTOR_BACKEND": "qdrant", "EMBED_MODEL": "custom-embedding-model",
                                      "MODEL_API_KEY": "local-test-key"}),
              patch.object(qdrant_connection, "client", return_value=nullcontext(connection)) as client,
              patch.object(rag, "OpenAIEmbeddings") as embedding):
            embedding.return_value.embed_query.return_value = [0.1] * 7
            store = rag.vector_store()
            client.assert_not_called()
            embedding.assert_not_called()
            store.ensure_ready()
            store.ensure_ready()
            self.assertEqual(embedding.call_args.kwargs["model"], "custom-embedding-model")
            embedding.return_value.embed_query.assert_called_once()
            connection.create_collection.assert_called_once()
            self.assertEqual(connection.create_collection.call_args.args, ("enterprise_documents_v2",))
            params = connection.create_collection.call_args.kwargs["vectors_config"]
            self.assertEqual(params.size, 7)
            self.assertEqual(params.distance.value, "Cosine")

    def test_existing_qdrant_collection_skips_embedding_probe(self):
        connection = Mock()
        connection.collection_exists.return_value = True
        connection.get_collection.return_value = SimpleNamespace(
            config=SimpleNamespace(params=SimpleNamespace(vectors=VectorParams(size=7, distance=Distance.COSINE)),
                                   metadata={"embed_model": os.getenv("EMBED_MODEL", "text-embedding-3-small"), "dimension": 7}),
            payload_schema={})
        dimension = Mock(side_effect=AssertionError("Existing collection probed embeddings"))
        with patch.object(qdrant_connection, "client", return_value=nullcontext(connection)):
            store = vector_store.QdrantVectorStore(dimension)
            store.ensure_ready()
            dimension.assert_not_called()
            connection.create_collection.assert_not_called()

    def test_lifespan_delegates_ready_once_for_qdrant(self):
        with (TemporaryDirectory() as directory,
              patch.object(db, "DATA", Path(directory)),
              patch.dict(os.environ, {"JWT_SECRET": "s" * 32, "VECTOR_BACKEND": "qdrant",
                                     "KB_SQL_BACKEND": "sqlite", "CUTOVER_MODE": "legacy"}),
              patch.object(main, "validate_backend", wraps=main.validate_backend) as validate,
              patch.object(rag, "vector_store") as factory,
              patch.object(main, "worker", side_effect=lambda stop: stop.wait()) as worker):
            with TestClient(main.app) as http:
                validate.assert_called_once_with()
                factory.assert_called_once_with()
                factory.return_value.ensure_ready.assert_called_once_with()
                http.get("/api/health")
                factory.return_value.ensure_ready.assert_called_once_with()
            worker.assert_called_once()


if __name__ == "__main__":
    unittest.main()

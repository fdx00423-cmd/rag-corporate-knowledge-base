import os
import socket
import unittest
from pathlib import Path
from contextlib import nullcontext
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

import db
import main
import qdrant_connection
import rag
import vector_store


class VectorHealthTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DATA", Path(directory)))
        self.enterContext(patch.dict(os.environ, {
            "JWT_SECRET": "s" * 32, "KB_SQL_BACKEND": "sqlite", "CUTOVER_MODE": "legacy",
            "VECTOR_BACKEND": "qdrant", "QDRANT_URL": "http://127.0.0.1:1",
        }))


    def test_unreachable_qdrant_prevents_startup_with_address(self):
        sock = self.enterContext(socket.socket())
        sock.bind(("127.0.0.1", 0))  # Reserve an unserved port without a listener.
        url = "http://127.0.0.1:" + str(sock.getsockname()[1])
        with (patch.dict(os.environ, {"QDRANT_URL": url}),
              patch.object(main, "worker", side_effect=AssertionError("Index writes started")),
              patch.object(qdrant_connection, "check_health", wraps=qdrant_connection.check_health) as probe):
            with self.assertRaisesRegex(RuntimeError, "连不上 Qdrant.*" + url):
                with TestClient(main.app):
                    self.fail("Started with unreachable Qdrant")
            probe.assert_not_called()

    def test_qdrant_health_recovers_without_restarting_application(self):
        with (patch.object(rag, "vector_store"),
              patch.object(main, "worker", side_effect=lambda stop: stop.wait()),
              patch.object(qdrant_connection, "check_health", side_effect=[OSError("offline"), None])):
            with TestClient(main.app) as http:
                self.assertEqual(http.get("/healthz").status_code, 503)
                self.assertEqual(http.get("/healthz").status_code, 200)

    def test_sdk_construction_disables_compatibility_network_request(self):
        # Exercise the real SDK constructor, with all HTTP requests forbidden.
        with patch.object(httpx.Client, "send", side_effect=AssertionError("Constructor performed I/O")):
            with qdrant_connection.client() as client:
                self.assertIsNotNone(client)

    def test_qdrant_health_checks_a_read_only_operation_and_closes_client(self):
        connection = Mock()
        with patch("qdrant_client.QdrantClient", return_value=connection) as create:
            qdrant_connection.check_health()
        create.assert_called_once_with(url="http://127.0.0.1:1", api_key=None, timeout=2, check_compatibility=False)
        connection.get_collections.assert_called_once_with()
        connection.close.assert_called_once_with()

    def test_missing_url_prevents_startup_with_clear_configuration_error(self):
        with patch.dict(os.environ, {"QDRANT_URL": ""}):
            with self.assertRaisesRegex(RuntimeError, "连不上 Qdrant.*QDRANT_URL 未配置"):
                with TestClient(main.app):
                    self.fail("Started without a Qdrant address")



if __name__ == "__main__":
    unittest.main()

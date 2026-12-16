import os
import sqlite3
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pymysql
from fastapi.testclient import TestClient

import db
import main
import mysql_storage


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"KB_SQL_BACKEND": "mysql"}))
        self.http = TestClient(main.app)
        self.addCleanup(self.http.close)
        self.options = {"host": "mysql", "port": 3306, "user": "application",
                        "password": "test-only", "database": "knowledge"}
        self.enterContext(patch.object(mysql_storage, "options", return_value=self.options))
        self.qdrant = self.enterContext(patch.object(main.qdrant_connection, "check_health"))
        self.connection = Mock()
        self.connection.__enter__ = Mock(return_value=self.connection)
        self.connection.__exit__ = Mock(return_value=False)
        self.cursor = Mock()
        self.cursor.__enter__ = Mock(return_value=self.cursor)
        self.cursor.__exit__ = Mock(return_value=False)
        self.cursor.fetchone.return_value = (1,)
        self.connection.cursor.return_value = self.cursor
        self.connect = self.enterContext(patch.object(pymysql, "connect", return_value=self.connection))

    def test_normal_and_aliases_use_one_read_only_query_with_short_timeouts(self):
        for path in ("/api/readyz", "/readyz"):
            with self.subTest(path=path):
                self.connect.reset_mock()
                self.cursor.reset_mock()
                response = self.http.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"status": "ok"})
                self.connect.assert_called_once_with(
                    **self.options, autocommit=True, charset="utf8mb4", binary_prefix=True,
                    sql_mode=mysql_storage.SQL_MODE, connect_timeout=2, read_timeout=2, write_timeout=2,
                )
                self.cursor.execute.assert_called_once_with("SELECT 1 FROM rag_write_guard WHERE id=1")
                self.cursor.fetchone.assert_called_once_with()
        self.qdrant.assert_not_called()

    def test_database_failure_keeps_liveness_healthy_and_readiness_recovers(self):
        self.connect.side_effect = pymysql.OperationalError(2003, "unreachable")
        for path in ("/healthz", "/api/healthz", "/api/health"):
            with self.subTest(path=path):
                response = self.http.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"status": "ok"})
        self.connect.assert_not_called()
        self.assertEqual(self.qdrant.call_count, 2)
        with self.assertLogs(main.log, level="WARNING") as logs:
            self.assertEqual(self.http.get("/api/readyz").status_code, 503)
        self.connect.assert_called_once()
        self.assertIn("reason=mysql_readiness_unavailable", logs.output[0])
        self.assertIn("error_type=OperationalError", logs.output[0])

        self.connect.side_effect = None
        recovered = self.http.get("/api/readyz")
        self.assertEqual(recovered.status_code, 200)
        self.assertEqual(recovered.json(), {"status": "ok"})

    def test_connection_without_write_guard_is_not_ready(self):
        self.cursor.fetchone.return_value = None
        with self.assertLogs(main.log, level="WARNING") as logs:
            self.assertEqual(self.http.get("/api/readyz").status_code, 503)
        self.assertIn("reason=mysql_readiness_unavailable", logs.output[0])
        self.assertIn("error_type=RuntimeError", logs.output[0])


class SQLiteReadinessTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DATA", Path(directory)))
        self.enterContext(patch.dict(os.environ, {"KB_SQL_BACKEND": "sqlite"}))
        self.mysql_probe = self.enterContext(patch.object(
            mysql_storage, "check_readiness", side_effect=AssertionError("SQLite probe accessed MySQL"),
        ))
        self.http = TestClient(main.app)
        self.addCleanup(self.http.close)

    def test_explicit_and_default_sqlite_use_a_single_read_probe(self):
        statements = []
        real_connect = db.connect

        @contextmanager
        def traced_connection():
            with real_connect() as connection:
                connection.set_trace_callback(statements.append)
                yield connection

        with patch.object(db, "connect", traced_connection):
            for backend in ("sqlite", None):
                with self.subTest(backend=backend), patch.dict(os.environ):
                    if backend is None:
                        os.environ.pop("KB_SQL_BACKEND", None)
                    statements.clear()
                    result = self.http.get("/api/readyz")
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json(), {"status": "ok"})
                    self.assertEqual(statements, ["PRAGMA busy_timeout=2000", "SELECT 1"])
        self.mysql_probe.assert_not_called()

    def test_sqlite_connection_failure_returns_503_and_logs_reason(self):
        with patch.object(db, "connect", side_effect=sqlite3.OperationalError("offline")) as connect:
            with self.assertLogs(main.log, level="WARNING") as logs:
                result = self.http.get("/api/readyz")
        self.assertEqual(result.status_code, 503)
        self.assertIn("reason=sqlite_readiness_unavailable", logs.output[0])
        self.assertIn("error_type=OperationalError", logs.output[0])
        connect.assert_called_once_with()
        self.mysql_probe.assert_not_called()

import sqlite3
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import db


LEGACY_AUDIT = """CREATE TABLE audit_events(
    id INTEGER PRIMARY KEY,actor TEXT NOT NULL,action TEXT NOT NULL,target TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""


class ProtocolAuditMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(temporary.name)))

    def legacy(self):
        # Build the actual prior schema by suppressing only this new migration.
        with patch.object(db, "_init_audit_fields"):
            db.init()
        with db.connect() as connection:
            connection.executemany("INSERT INTO audit_events(actor,action,target) VALUES(?,?,?)",
                [(f"operator-{i}", "old_action", f"target-{i}") for i in range(14)])

    def snapshot(self):
        with db.connect() as connection:
            return ([tuple(row) for row in connection.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")],
                    [dict(row) for row in connection.execute("SELECT * FROM audit_events ORDER BY id")])

    def test_fourteen_rows_add_check_default_and_old_data_unchanged(self):
        self.legacy()
        before = self.snapshot()[1]
        report = db.preflight_audit_events()
        self.assertEqual((report["rows"], report["conflicting_id_groups"]), (14, 0))
        self.assertFalse(report["blocking"])
        for _ in range(3):
            db.init()
        after = self.snapshot()[1]
        self.assertEqual(after, [row | {"source": "legacy", "reason_code": None} for row in before])
        with db.connect() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO audit_events(actor,action,target,source) VALUES('x','x','x','bad_source')")
            self.assertEqual(connection.execute("SELECT count(*) FROM audit_events").fetchone()[0], 14)
        after_report = db.preflight_audit_events()
        self.assertEqual(after_report["missing_additive_columns"], [])
        self.assertFalse(after_report["blocking"])

    def test_preflight_is_readonly_and_missing_table_is_creatable(self):
        db.DATA.mkdir(parents=True, exist_ok=True)
        with db.connect() as connection:
            connection.execute("PRAGMA query_only=ON")
            report = db.preflight_audit_events(connection)
            self.assertFalse(report["table_exists"])
            self.assertFalse(report["blocking"])
            self.assertEqual(connection.total_changes, 0)
        self.legacy()
        before = self.snapshot()
        with db.connect() as connection:
            connection.execute("PRAGMA query_only=ON")
            self.assertFalse(db.preflight_audit_events(connection)["blocking"])
            self.assertEqual(connection.total_changes, 0)
        self.assertEqual(self.snapshot(), before)

    def test_old_nullable_actor_action_target_are_blocked_before_any_ddl(self):
        self.legacy()
        for field in ("actor", "action", "target"):
            with self.subTest(field=field):
                with db.connect() as connection:
                    connection.execute("DROP TABLE audit_events")
                    connection.execute("CREATE TABLE audit_events(id INTEGER PRIMARY KEY,actor TEXT,action TEXT,target TEXT,created_at TEXT)")
                    columns = {"actor": "x", "action": "x", "target": "x", "created_at": "2026-11-18T00:00:00Z"}
                    columns[field] = None
                    connection.execute("INSERT INTO audit_events(actor,action,target,created_at) VALUES(?,?,?,?)", tuple(columns.values()))
                before = self.snapshot()
                self.assertEqual(db.preflight_audit_events()["invalid_required_rows"], 1)
                with self.assertRaises(db.AuditMigrationConflict):
                    db.init()
                self.assertEqual(self.snapshot(), before)

    def test_actual_add_column_revalidates_existing_check_and_rolls_back(self):
        self.legacy()
        with db.connect() as connection:
            connection.execute("DROP TABLE audit_events")
            connection.execute(LEGACY_AUDIT.replace("actor TEXT NOT NULL", "actor TEXT NOT NULL CHECK(length(actor)>0)"))
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute("INSERT INTO audit_events(actor,action,target) VALUES('','x','x')")
        before = self.snapshot()
        # Non-null old fields pass the preflight; SQLite's REAL ADD COLUMN with
        # its CHECK catches the existing violated CHECK (not a mocked exception).
        self.assertFalse(db.preflight_audit_events()["blocking"])
        with self.assertRaises(sqlite3.Error):
            db.init()
        self.assertEqual(self.snapshot(), before)

    def test_second_alter_denial_rolls_back_already_added_source(self):
        self.legacy()
        before = self.snapshot()
        original = db.connect
        alterations = []
        @contextmanager
        def denied():
            with original() as connection:
                def authorize(action, first, second, *rest):
                    if action == sqlite3.SQLITE_ALTER_TABLE and second == "audit_events":
                        alterations.append(second)
                        if len(alterations) == 2:
                            return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                connection.set_authorizer(authorize)
                yield connection
        with patch.object(db, "connect", denied), self.assertRaises(sqlite3.Error):
            db.init()
        self.assertEqual(alterations, ["audit_events", "audit_events"])
        self.assertEqual(self.snapshot(), before)
        db.init()
        self.assertEqual(db.preflight_audit_events()["rows"], 14)

    def test_preflight_rechecked_in_write_transaction_before_ddl(self):
        self.legacy()
        original = db.preflight_audit_events
        calls = []
        def checked(connection=None):
            self.assertTrue(connection.in_transaction)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(audit_events)")}
            self.assertNotIn("source", columns)
            calls.append(True)
            return original(connection)
        with patch.object(db, "preflight_audit_events", side_effect=checked):
            db.init()
        self.assertEqual(calls, [True])

    def test_old_four_argument_api_http_and_new_cli_source_are_distinct(self):
        db.init()
        with db.connect() as connection:
            self.assertIsNone(db.audit(connection, "http-user", "old_action", "target"))
            db.audit(connection, "os-user@host", "enable_rejected", "knowledge_protocol:kb",
                     source="cli", reason_code="protocol_writers_not_wired")
            self.assertEqual([tuple(row) for row in connection.execute("SELECT source,reason_code FROM audit_events ORDER BY id")],
                             [("http", None), ("cli", "protocol_writers_not_wired")])

    def test_reason_code_has_no_database_check_and_direct_sql_is_not_cli_validation(self):
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO audit_events(actor,action,target,source,reason_code) VALUES('x','x','x','cli','future_arbitrary_code')")
            self.assertEqual(connection.execute("SELECT reason_code FROM audit_events").fetchone()[0], "future_arbitrary_code")


if __name__ == "__main__":
    unittest.main()

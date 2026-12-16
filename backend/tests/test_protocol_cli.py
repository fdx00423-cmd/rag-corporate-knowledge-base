import ast
import io
import json
import os
import sqlite3
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cache_gate
import db
import protocol_cli as cli
import test_cache
import test_cache_gate


class ProtocolCliTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(temporary.name)))
        db.init()
        with db.connect() as current:
            current.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','kb','')")
            current.execute("INSERT INTO knowledge_bases(id,name,description,tenant_id) VALUES('foreign','other','','other')")
        self.enterContext(patch.object(cli, "os_username", return_value="os-operator"))
        self.enterContext(patch.object(cli.socket, "gethostname", return_value="workstation"))

    def invoke(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(list(arguments))
        lines = output.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        return code, json.loads(lines[0])

    def all_data(self):
        with db.connect() as current:
            tables = [row[0] for row in current.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='audit_events' ORDER BY name")]
            return {table: [tuple(row) for row in current.execute('SELECT * FROM "' + table.replace('"', '""') + '"')] for table in tables}

    def audit_rows(self):
        with db.connect() as current:
            return [dict(row) for row in current.execute("SELECT * FROM audit_events ORDER BY id")]

    def test_enable_rejected_one_audit_only_and_status_json_contract(self):
        before = self.all_data()
        writes = []
        original = cli.connection
        @contextmanager
        def observed(**kwargs):
            with original(**kwargs) as current:
                def authorize(action, table, column, *rest):
                    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                        writes.append((action, table))
                    return sqlite3.SQLITE_OK
                current.set_authorizer(authorize)
                yield current
        with patch.object(cli, "connection", observed):
            code, result = self.invoke("enable", "--kb-id", "kb")
        self.assertEqual(code, 2)
        self.assertEqual((result["result"], result["reason_code"], result["audit_recorded"]),
                         ("rejected", "protocol_writers_not_wired", True))
        self.assertEqual(writes, [(sqlite3.SQLITE_INSERT, "audit_events")])
        self.assertEqual(self.all_data(), before)
        rows = self.audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actor"], rows[0]["source"], rows[0]["action"], rows[0]["target"]),
                         ("os-operator@workstation", "cli", "enable_rejected", "knowledge_protocol:kb"))
        code, result = self.invoke("status", "--kb-id", "kb")
        self.assertEqual(code, 0)
        self.assertEqual(set(result), {"ok", "kb_id", "protocol_version", "epoch", "ready", "actor", "actor_status", "complete_writer_protocols", "last_enable_attempt"})
        self.assertEqual((result["ready"], result["protocol_version"], result["epoch"], result["complete_writer_protocols"]), (0, None, None, []))
        self.assertEqual(result["last_enable_attempt"], {"result": "rejected", "event_id": rows[0]["id"],
            "reason_code": "protocol_writers_not_wired", "actor": "os-operator@workstation", "source": "cli", "created_at": rows[0]["created_at"]})

    def test_enable_audit_failure_is_refusal_not_fake_audit_success(self):
        before = self.all_data()
        with db.connect() as current:
            current.execute("CREATE TRIGGER block_audit BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT,'PRIVATE_SQL_ERROR'); END")
        code, result = self.invoke("enable", "--kb-id", "kb")
        self.assertEqual(code, 1)
        self.assertEqual((result["result"], result["error"], result["audit_recorded"]), ("rejected", "audit_write_failed", False))
        self.assertEqual(self.audit_rows(), [])
        self.assertEqual(self.all_data(), before)
        self.assertNotIn("PRIVATE_SQL_ERROR", json.dumps(result))

    def test_enable_commit_failure_rolls_back_its_rejection_audit(self):
        with db.connect() as current:
            current.execute("CREATE TABLE commit_parent(id INTEGER PRIMARY KEY)")
            current.execute("CREATE TABLE commit_failure(id INTEGER REFERENCES commit_parent(id) DEFERRABLE INITIALLY DEFERRED)")
            current.execute("CREATE TRIGGER fail_commit AFTER INSERT ON audit_events BEGIN INSERT INTO commit_failure VALUES(-1); END")
        before = self.all_data()
        code, result = self.invoke("enable", "--kb-id", "kb")
        self.assertEqual((code, result["result"], result["audit_recorded"]), (1, "rejected", False))
        self.assertEqual(self.audit_rows(), [])
        self.assertEqual(self.all_data(), before)

    def test_disable_never_enabled_is_successful_noop_with_audit(self):
        before = self.all_data()
        code, result = self.invoke("disable", "--kb-id", "kb")
        self.assertEqual((code, result["ok"], result["result"], result["reason_code"]), (0, True, "noop", "already_disabled"))
        self.assertEqual(self.all_data(), before)
        self.assertEqual([row["action"] for row in self.audit_rows()], ["disable_noop"])

    def test_two_disables_succeeded_then_noop_two_audits_and_basis_retained(self):
        with db.connect() as current:
            current.execute("UPDATE knowledge_bases SET protocol_version=2,epoch=7,ready=1,change_seq=11 WHERE id='kb'")
        before = self.all_data()
        code, first = self.invoke("disable", "--kb-id", "kb")
        self.assertEqual((code, first["result"]), (0, "succeeded"))
        after_first = self.all_data()
        with db.connect() as current:
            self.assertEqual(tuple(current.execute("SELECT protocol_version,epoch,ready,change_seq FROM knowledge_bases WHERE id='kb'").fetchone()), (2, 7, 0, 11))
        self.assertNotEqual(after_first, before)
        code, second = self.invoke("disable", "--kb-id", "kb")
        self.assertEqual((code, second["result"]), (0, "noop"))
        self.assertEqual(self.all_data(), after_first)
        rows = self.audit_rows()
        self.assertEqual([row["action"] for row in rows], ["disable_succeeded", "disable_noop"])
        self.assertEqual([row["reason_code"] for row in rows], ["protocol_disabled", "already_disabled"])
        self.assertTrue(all(row["source"] == "cli" and row["actor"] == "os-operator@workstation" for row in rows))

    def test_disable_audit_failure_rolls_ready_back_and_noop_failure_is_not_success(self):
        with db.connect() as current:
            current.execute("CREATE TRIGGER block_audit BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT,'PRIVATE_ERROR'); END")
        for ready in (1, 0):
            with self.subTest(ready=ready):
                with db.connect() as current:
                    current.execute("UPDATE knowledge_bases SET protocol_version=2,epoch=1,ready=? WHERE id='kb'", (ready,))
                before = self.all_data()
                code, result = self.invoke("disable", "--kb-id", "kb")
                self.assertEqual((code, result["error"], result["audit_recorded"]), (1, "audit_write_failed", False))
                self.assertEqual(self.all_data(), before)
                self.assertEqual(self.audit_rows(), [])

    def test_status_allows_unavailable_identity_but_both_write_commands_refuse(self):
        before = self.all_data()
        with patch.object(cli, "os_username", side_effect=OSError("PRIVATE_IDENTITY_ERROR")):
            code, result = self.invoke("status", "--kb-id", "kb")
            self.assertEqual((code, result["actor"], result["actor_status"]), (0, None, "username_unavailable"))
            for command in ("enable", "disable"):
                code, result = self.invoke(command, "--kb-id", "kb")
                self.assertEqual((code, result["error"]), (1, "username_unavailable"))
        self.assertEqual(self.audit_rows(), [])
        self.assertEqual(self.all_data(), before)

    def test_empty_hostname_also_refuses_writes_but_status_remains_readonly(self):
        with patch.object(cli.socket, "gethostname", return_value=""):
            code, result = self.invoke("status", "--kb-id", "kb")
            self.assertEqual((code, result["actor"], result["actor_status"]), (0, None, "hostname_unavailable"))
            code, result = self.invoke("enable", "--kb-id", "kb")
            self.assertEqual((code, result["error"]), (1, "hostname_unavailable"))
        self.assertEqual(self.audit_rows(), [])

    def test_status_is_readonly_and_last_attempt_scoped_to_allowed_kb(self):
        with db.connect() as current:
            db.audit(current, "a", "enable_rejected", "knowledge_protocol:kb", source="cli", reason_code="protocol_writers_not_wired")
            db.audit(current, "b", "enable_succeeded", "knowledge_protocol:foreign", source="cli")
        before, audits = self.all_data(), self.audit_rows()
        with patch.object(db, "init", side_effect=AssertionError("implicit_migration")):
            code, result = self.invoke("status", "--kb-id", "kb")
        self.assertEqual((code, result["last_enable_attempt"]["result"], result["last_enable_attempt"]["actor"]), (0, "rejected", "a"))
        self.assertEqual(self.all_data(), before)
        self.assertEqual(self.audit_rows(), audits)
        original = cli.connection
        audit_reads = []
        @contextmanager
        def watch(**kwargs):
            with original(**kwargs) as current:
                def authorize(action, table, column, *rest):
                    if action == sqlite3.SQLITE_READ and table == "audit_events":
                        audit_reads.append(column)
                    return sqlite3.SQLITE_OK
                current.set_authorizer(authorize)
                yield current
        with patch.object(cli, "connection", watch):
            code, result = self.invoke("status", "--kb-id", "foreign")
        self.assertEqual((code, result["error"]), (1, "kb_not_available"))
        self.assertEqual(audit_reads, [])

    def test_status_no_attempt_and_runtime_whitelist_printed_even_empty(self):
        code, result = self.invoke("status", "--kb-id", "kb")
        self.assertEqual((code, result["complete_writer_protocols"]), (0, []))
        self.assertEqual(result["last_enable_attempt"], {"result": "none", "event_id": None,
            "reason_code": None, "actor": None, "source": None, "created_at": None})

    def test_status_partial_audit_missing_reason_code_is_error_without_ready(self):
        with db.connect() as current:
            current.execute("ALTER TABLE audit_events DROP COLUMN reason_code")
        before = self.all_data()
        with db.connect() as current:
            schema = [tuple(row) for row in current.execute("SELECT name,sql FROM sqlite_master ORDER BY name")]
        with patch.object(db, "init", side_effect=AssertionError("implicit_migration")):
            code, result = self.invoke("status", "--kb-id", "kb")
        self.assertEqual(result, {"ok": False, "error": "schema_not_migrated", "kb_id": "kb"})
        self.assertEqual(code, 1)
        self.assertNotIn("ready", result)
        self.assertEqual(self.all_data(), before)
        with db.connect() as current:
            self.assertEqual([tuple(row) for row in current.execute("SELECT name,sql FROM sqlite_master ORDER BY name")], schema)

    def test_status_any_missing_required_field_or_base_table_has_no_partial_success(self):
        # Literal contract cases, independent of the implementation's field set.
        for missing in ("protocol_version", "epoch", "ready", "source", "reason_code", "knowledge_bases", "audit_events"):
            with self.subTest(missing=missing), TemporaryDirectory() as temporary, patch.object(db, "DATA", Path(temporary)):
                db.init()
                with db.connect() as current:
                    if missing in ("knowledge_bases", "audit_events"):
                        current.execute(f"DROP TABLE {missing}")
                    elif missing in ("source", "reason_code"):
                        current.execute("DROP INDEX audit_protocol_attempts")
                        current.execute(f"ALTER TABLE audit_events DROP COLUMN {missing}")
                    else:
                        current.execute(f"ALTER TABLE knowledge_bases DROP COLUMN {missing}")
                code, result = self.invoke("status", "--kb-id", "kb")
                self.assertEqual((code, result), (1, {"ok": False, "error": "schema_not_migrated", "kb_id": "kb"}))

    def test_status_unmigrated_audit_schema_returns_structured_error_not_ddl(self):
        with db.connect() as current:
            current.execute("DROP TABLE audit_events")
            current.execute("CREATE TABLE audit_events(id INTEGER PRIMARY KEY,actor TEXT NOT NULL,action TEXT NOT NULL,target TEXT NOT NULL,created_at TEXT NOT NULL)")
            current.execute("INSERT INTO audit_events VALUES(1,'a','old','x','2026-11-18T00:00:00Z')")
        before = self.audit_rows()
        code, result = self.invoke("status", "--kb-id", "kb")
        self.assertEqual((code, result), (1, {"ok": False, "error": "schema_not_migrated", "kb_id": "kb"}))
        self.assertEqual(self.audit_rows(), before)

    def test_kb_id_is_required_help_lists_schema_and_fields(self):
        for command in ("status", "enable", "disable"):
            with self.subTest(command=command), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                cli.main([command])
            self.assertEqual(caught.exception.code, 2)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as caught:
            cli.main(["status", "--help"])
        self.assertEqual(caught.exception.code, 0)
        for token in ("reason_code", "protocol_version", "last_enable_attempt", "schema_not_migrated"):
            self.assertIn(token, output.getvalue())

    def test_cli_reason_code_whitelist_refuses_unknown_before_audit(self):
        with db.connect() as current:
            with self.assertRaises(cli.CommandError) as caught:
                cli.record_cli_audit(current, "a", "enable_rejected", "kb", "future_arbitrary_code")
            self.assertEqual(caught.exception.code, "invalid_reason_code")
        self.assertEqual(self.audit_rows(), [])

    def test_audit_calls_are_http_routes_with_no_local_direct_callers(self):
        backend = Path(db.__file__).parent
        tree = ast.parse((backend / "main.py").read_text(encoding="utf-8"))
        functions, count = set(), 0
        for function in tree.body:
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                     and node.func.value.id == "db" and node.func.attr == "audit"]
            if calls:
                self.assertTrue(any(isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                                    and isinstance(decorator.func.value, ast.Name) and decorator.func.value.id == "app"
                                    for decorator in function.decorator_list))
                functions.add(function.name)
                count += len(calls)
        self.assertEqual(count, 26)
        self.assertTrue({"import_example_documents", "update_document_access", "upload_document", "upload_documents",
                         "upload_gap_document", "publish_gap_answer", "resolution_feedback", "update_gap", "request_review_ticket",
                         "respond_review_ticket", "update_review_ticket", "revise_evaluation"}.issubset(functions))
        for path in backend.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                self.assertFalse(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions,
                                 (path.name, getattr(node, "lineno", None)))


class ProtocolRealIdentityTests(unittest.TestCase):
    def test_real_os_identity_does_not_trust_username_environment_overrides(self):
        actual = cli.os_username()
        self.assertIsInstance(actual, str)
        self.assertTrue(actual.strip())
        with patch.dict(os.environ, {"USERNAME": "FAKE_ENV_IDENTITY", "USER": "FAKE_ENV_IDENTITY", "LOGNAME": "FAKE_ENV_IDENTITY"}):
            self.assertEqual(cli.os_username(), actual)


class ProtocolDisabledGateTests(unittest.TestCase):
    quote = test_cache.CacheTests.quote
    question = test_cache.CacheTests.question
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call
    ask = test_cache.CacheTests.ask
    seed_source = test_cache_gate.CacheGateIntegrationTests.seed_source

    def test_real_disable_retains_protocol_and_gate_returns_unavailable_soft(self):
        self.seed_source(trusted=True)
        with patch.object(cli, "identity", return_value=("os@host", "available")):
            result, code = cli.write_command("disable", "kb")
        self.assertEqual((code, result["result"]), (0, "succeeded"))
        with db.connect() as current:
            self.assertEqual(tuple(current.execute("SELECT protocol_version,epoch,ready FROM knowledge_bases WHERE id='kb'").fetchone()), (2, 1, 0))
        with patch.dict(os.environ, {"KB_CACHE_GATE_ENFORCE": "true"}), patch.object(cache_gate, "COMPLETE_WRITER_PROTOCOLS", frozenset({2})):
            _, answer = self.ask()
        self.assertNotIn("cache", answer)
        self.assertTrue(answer["content"])
        with db.connect() as current:
            self.assertEqual([tuple(row) for row in current.execute("SELECT reason_code,decision_kind,attempt_count FROM cache_fallback_daily_counts WHERE mode='enforce' AND metric_type='fallback'")],
                             [("change_seq_unavailable", "soft", 1)])


if __name__ == "__main__":
    unittest.main()

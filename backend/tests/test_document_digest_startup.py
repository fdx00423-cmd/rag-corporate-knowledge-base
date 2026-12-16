from contextlib import nullcontext
from unittest.mock import Mock

import pytest

import db
import document_digest


MIGRATION_ERROR = "document_digest_migration_required: run backend/migrate_document_digest.py with a migration account"


def test_sqlite_startup_requires_digest_column_before_schema_initialization(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_SQL_BACKEND", "sqlite")
    monkeypatch.setattr(db, "DATA", tmp_path)
    db.init()
    with db.connect() as connection:
        connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','KB','')")
        connection.execute("INSERT INTO documents(id,kb_id,filename,content) VALUES('doc','kb','policy.txt',?)",
                           (b"policy",))
        connection.execute("DROP INDEX documents_kb_content_digest")
        connection.execute("ALTER TABLE documents DROP COLUMN content_digest")

    with pytest.raises(ValueError) as failure:
        db.init()
    assert type(failure.value) is ValueError
    assert str(failure.value) == MIGRATION_ERROR
    print(f"A {type(failure.value).__name__}: {failure.value}")
    with db.connect() as connection:
        assert "content_digest" not in {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
        connection.execute("ALTER TABLE documents ADD COLUMN content_digest VARCHAR(64)")

    assert db.init() is None
    print("B db.init() -> None (no exception)")
    with db.connect() as connection:
        row = connection.execute("SELECT content,content_digest FROM documents WHERE id='doc'").fetchone()
        assert tuple(row) == (b"policy", document_digest.sha256(b"policy"))


def test_mysql_startup_reports_workbench_first_then_digest_column(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_SQL_BACKEND", "mysql")
    monkeypatch.setattr(db, "DATA", tmp_path)

    class ExistingSchema:
        workbench_complete = False

        def execute(self, sql):
            if sql == "SELECT id FROM rag_write_guard WHERE id=1":
                return Mock(fetchone=Mock(return_value=(1,)))
            if sql == "PRAGMA table_info(publication_tasks)":
                return [(0, name) for name in ("id", "document_id", "version", "gap_id", "question_id", "department",
                                               "reason", "created_at", "reviewed_by", "reviewed_at")]
            if sql == "PRAGMA table_info(policy_forecasts)":
                return [(0, name) for name in ("id", "kb_id", "binding", "forecast", "created_at")] if self.workbench_complete else []
            if sql == "PRAGMA table_info(documents)":
                return [(0, name) for name in ("department", *db.WORKBENCH_COLUMNS["documents"])]
            for table, columns in db.WORKBENCH_COLUMNS.items():
                if sql == f"PRAGMA table_info({table})":
                    names = set(columns) if self.workbench_complete else set()
                    if table == "users":
                        names.update(("department_session_from", "department_session_to"))
                    return [(0, name) for name in names]
            raise AssertionError(f"unexpected query before the digest guard: {sql}")

    schema = ExistingSchema()
    monkeypatch.setattr(db, "connect", lambda: nullcontext(schema))
    with pytest.raises(ValueError, match=r"^workbench_migration_required:"):
        db.init()
    schema.workbench_complete = True
    with pytest.raises(ValueError) as failure:
        db.init()
    assert str(failure.value) == MIGRATION_ERROR

import hashlib
import io
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen.canvas import Canvas

import db
import main
import migrate_document_digest
import pdf_ocr


CONTENT = b"Retention policy is thirty days."
ROUTE = "/api/kbs/kb/documents"


@pytest.fixture
def client(monkeypatch):
    with TemporaryDirectory() as tmp:
        monkeypatch.setenv("KB_SQL_BACKEND", "sqlite")
        monkeypatch.setattr(db, "DATA", Path(tmp))
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','KB','')")
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'operator','unused','admin')")
        monkeypatch.setitem(main.app.dependency_overrides, main.admin,
                            lambda: {"id": 1, "username": "operator", "role": "admin", "token_version": 0})
        monkeypatch.setattr(main.app.state, "cutover_mode", "new", raising=False)
        # Leave the worker stopped to measure upload admission separately from publication.
        yield TestClient(main.app)


def read(sql, args=()):
    with db.connect() as connection:
        return [tuple(row) for row in connection.execute(sql, args)]


def snapshot():
    return {
        "seq": read("SELECT change_seq FROM knowledge_bases WHERE id='kb'")[0][0],
        "documents": read("SELECT count(*) FROM documents WHERE kb_id='kb'")[0][0],
        "tasks": read("SELECT count(*) FROM document_index_tasks WHERE kb_id='kb'")[0][0],
    }


def upload(client, *, filename="policy.txt", content=CONTENT, department=None, classification="shared"):
    data = {"classification": classification}
    if department is not None:
        data["department"] = department
    response = client.post(ROUTE, files={"file": (filename, content)}, data=data)
    assert response.status_code == 202, response.text
    return response.json()


def mark(document_id, status):
    with db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE documents SET status=?,source_indexed=? WHERE id=?",
                           (status, int(status == "ready"), document_id))
        if status == "failed":
            connection.execute("UPDATE document_index_tasks SET state='dead_letter' WHERE document_id=?", (document_id,))


def test_a_same_file_only_admits_once(client):
    before = snapshot()
    first, second = upload(client), upload(client)
    after = snapshot()
    print(f"A before={before} after={after} responses={first, second}")
    assert second["id"] == first["id"]
    assert first == {"id": first["id"], "status": "queued", "reused": False}
    assert second == {"id": first["id"], "status": "queued", "reused": True}
    assert read("SELECT count(*) FROM documents WHERE filename='policy.txt'") == [(1,)]
    assert after == {"seq": 1, "documents": 1, "tasks": 1}
    assert read("SELECT action FROM audit_events ORDER BY id") == [("上传文档",), ("上传文档（复用）",)]


def test_b_ready_and_indexing_return_current_state(client):
    original = upload(client)
    before = snapshot()
    for status in ("ready", "indexing"):
        mark(original["id"], status)
        response = upload(client, filename="renamed.txt")
        print(f"B status={status} before={before} after={snapshot()} response={response}")
        assert response == {"id": original["id"], "status": status, "reused": True}
        assert snapshot() == before


def test_c_failed_document_is_requeued_once_without_change(client):
    original = upload(client)
    mark(original["id"], "failed")
    before = snapshot()
    retry, duplicate = upload(client), upload(client)
    after = snapshot()
    print(f"C before={before} after={after} responses={retry, duplicate}")
    assert retry == {"id": original["id"], "status": "queued", "reused": True, "requeued": True}
    assert duplicate == {"id": original["id"], "status": "queued", "reused": True}
    assert after == {"seq": before["seq"], "documents": 1, "tasks": before["tasks"] + 1}
    assert read("SELECT document_id,state FROM document_index_tasks ORDER BY task_generation") == [
        (original["id"], "dead_letter"), (original["id"], "queued")]


def test_d_same_content_different_departments(client):
    before = snapshot()
    first = upload(client, department="财务部")
    second = upload(client, department="研发部")
    after = snapshot()
    print(f"D before={before} after={after} responses={first, second}")
    assert first["id"] != second["id"] and first["reused"] is second["reused"] is False
    assert after == {"seq": 2, "documents": 2, "tasks": 2}


def test_batch_reports_retry_reuse_and_new_document_in_order(client):
    original = upload(client)
    mark(original["id"], "failed")
    response = client.post(ROUTE + "/batch", files=[
        ("files", ("retry.txt", CONTENT)), ("files", ("duplicate.txt", CONTENT)),
        ("files", ("new.txt", b"New document"))], data={"file_access": json.dumps([{}] * 3)})
    assert response.status_code == 202, response.text
    retry, duplicate, new = response.json()
    assert retry == {"id": original["id"], "status": "queued", "reused": True, "requeued": True}
    assert duplicate == {"id": original["id"], "status": "queued", "reused": True}
    assert new["id"] != original["id"] and new["reused"] is False


def test_e_batch_preserves_order_and_access_scope(client):
    before = snapshot()
    response = client.post(ROUTE + "/batch",
                           files=[("files", (name, CONTENT)) for name in ("first.txt", "second.txt")],
                           data={"file_access": json.dumps([{"department": " 财务部 "}, {"department": "财务部"}])})
    assert response.status_code == 202, response.text
    first, second = response.json()
    after = snapshot()
    print(f"E before={before} after={after} responses={first, second}")
    assert first["id"] == second["id"]
    assert first["reused"] is False and second["reused"] is True
    assert read("SELECT filename,department FROM documents") == [("first.txt", "财务部")]
    assert after == {"seq": 1, "documents": 1, "tasks": 1}


def test_f_pdf_digest_uses_normalized_bytes(client):
    buffer = io.BytesIO()
    pdf = Canvas(buffer, invariant=True)
    pdf.drawString(30, 600, "Original text layer")
    pdf.showPage()
    pdf.rect(30, 30, 50, 60)
    pdf.save()
    raw = buffer.getvalue()
    with patch.object(pdf_ocr, "recognize", return_value=["Retention policy FIN-2048"]):
        normalized = pdf_ocr.normalize(raw)
        assert normalized != raw
        first, second = (upload(client, filename="scan.pdf", content=raw) for _ in range(2))
    expected = hashlib.sha256(normalized).hexdigest()
    assert first["id"] == second["id"]
    digests = read("SELECT content_digest,content FROM documents")
    print(f"F digests={[(digest, hashlib.sha256(content).hexdigest()) for digest, content in digests]}"
          f" responses={first, second}")
    assert digests == [(expected, normalized)]
    assert second["reused"] is True


def test_parallel_uploads_and_deleting_document(client):
    with ThreadPoolExecutor(2) as pool:
        first, second = list(pool.map(lambda _: upload(client), range(2)))
    assert first["id"] == second["id"]
    assert {first["reused"], second["reused"]} == {False, True}
    mark(first["id"], "deleting")
    replacement = upload(client)
    assert replacement["id"] != first["id"] and replacement["reused"] is False
    assert snapshot() == {"seq": 2, "documents": 2, "tasks": 2}


def test_batch_does_not_reuse_across_access_keys(client):
    response = client.post(ROUTE + "/batch",
                           files=[("files", (name, CONTENT)) for name in ("one.txt", "two.txt", "three.txt")],
                           data={"file_access": json.dumps([{"department": "财务部"}, {"department": "研发部"},
                                                           {"classification": "restricted"}])})
    assert response.status_code == 202
    assert [item["reused"] for item in response.json()] == [False, False, False]
    assert read("SELECT classification,department FROM documents ORDER BY rowid") == [
        ("shared", "财务部"), ("shared", "研发部"), ("restricted", None)]
    assert snapshot() == {"seq": 3, "documents": 3, "tasks": 3}


def test_g_sqlite_migration_backfills_without_changing_documents(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE documents(id TEXT PRIMARY KEY,kb_id TEXT,content BLOB)")
        payloads = {f"old-{i:03}": f"stored content {i}".encode() for i in range(67)}
        connection.executemany("INSERT INTO documents VALUES(?,'kb',?)", payloads.items())
    first = migrate_document_digest.migrate_sqlite(path)
    second = migrate_document_digest.migrate_sqlite(path)
    with sqlite3.connect(path) as connection:
        rows = connection.execute("SELECT id,content,content_digest FROM documents ORDER BY id").fetchall()
        index = connection.execute("PRAGMA index_list(documents)").fetchall()
        keys = connection.execute("PRAGMA index_info(documents_kb_content_digest)").fetchall()
    valid = sum(content == payloads[identity] and digest == hashlib.sha256(content).hexdigest()
                for identity, content, digest in rows)
    print(f"G sqlite first={first} second={second} rows={len(rows)} matching_sha256={valid}")
    assert (first, second, len(rows), valid) == (67, 0, 67, 67)
    assert any(row[1:3] == ("documents_kb_content_digest", 0) for row in index)
    assert [row[2] for row in keys] == ["kb_id", "content_digest"]


def test_g_interrupted_sqlite_migration_rolls_back_and_can_retry(tmp_path, monkeypatch):
    path = tmp_path / "interrupted.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE documents(id TEXT PRIMARY KEY,kb_id TEXT,content BLOB)")
        connection.executemany("INSERT INTO documents VALUES(?,'kb',?)", [("a", b"a"), ("b", b"b")])

    def interrupted(content):
        if content == b"b":
            raise RuntimeError("interrupted")
        return hashlib.sha256(content).hexdigest()

    with monkeypatch.context() as scoped:
        scoped.setattr(migrate_document_digest.document_digest, "sha256", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            migrate_document_digest.migrate_sqlite(path)
    with sqlite3.connect(path) as connection:
        assert [col[1] for col in connection.execute("PRAGMA table_info(documents)")] == ["id", "kb_id", "content"]
    assert migrate_document_digest.migrate_sqlite(path) == 2

"""Idempotent import of explicitly labelled, fictional office procedures."""

import hashlib
import json
from pathlib import Path

import document_digest

ROOT = Path(__file__).with_name("example_documents")


def load():
    records = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    return [{**item, "filename": Path(item["path"]).name,
             "content": (ROOT / item["path"]).read_bytes()} for item in records]


def insert(connection, kb_id):
    added, skipped = [], 0
    for item in load():
        # A second import never overwrites or changes existing document scopes.
        if connection.execute("SELECT 1 FROM documents WHERE kb_id=? AND filename=?",
                              (kb_id, item["filename"])).fetchone():
            skipped += 1
            continue
        identity = hashlib.sha256(f"office-examples-v1:{kb_id}:{item['filename']}".encode()).hexdigest()[:32]
        connection.execute("""
            INSERT INTO documents(id,kb_id,filename,content,content_digest,classification,department)
            VALUES(?,?,?,?,?,?,?)
        """, (identity, kb_id, item["filename"], item["content"], document_digest.sha256(item["content"]),
              item["classification"], item["department"]))
        added.append(identity)
    return added, skipped

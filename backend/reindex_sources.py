"""Build the citation index for existing ready documents while the API is stopped."""

import db
import rag


def main():
    db.init()
    with db.connect() as connection:
        pending = connection.execute("""
            SELECT d.id FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
            WHERE d.status='ready' AND d.source_indexed=0 AND k.deleting=0 ORDER BY d.rowid
        """).fetchall()
    failures = 0
    for item in pending:
        with db.connect() as connection:
            document = connection.execute("SELECT * FROM documents WHERE id=?", (item["id"],)).fetchone()
        try:
            count = rag.index_document(document)
        except Exception as exc:
            failures += 1
            print(f'FAILED {document["id"]} ({type(exc).__name__})', flush=True)
            continue
        with db.connect() as connection:
            connection.execute("""
                UPDATE documents SET chunk_count=?, source_indexed=1 WHERE id=?
            """, (count, document["id"]))
        print(f'READY {document["filename"]}: {count}', flush=True)
    print(f'Indexed {len(pending) - failures}/{len(pending)} existing documents.', flush=True)
    return int(failures != 0)


if __name__ == "__main__":
    raise SystemExit(main())

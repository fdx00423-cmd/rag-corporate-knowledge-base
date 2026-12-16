"""Persist content hashes used by upload admission and schema migrations."""

import hashlib

from mysql_storage import sql_for_mysql


INDEX_COLUMNS = ("kb_id", "content_digest")
INDEX_NAME = "documents_kb_content_digest"


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def backfill(execute):
    """Hash stored blobs in bounded batches, preserving existing content and digests."""
    after = None
    updated = 0
    while True:
        keyset = "" if after is None else "AND id>?"
        args = () if after is None else (after,)
        rows = execute(f"""
            SELECT id,content FROM documents WHERE content_digest IS NULL {keyset} ORDER BY id LIMIT 8
        """, args).fetchall()
        if not rows:
            return updated
        for identity, content in rows:
            result = execute("UPDATE documents SET content_digest=? WHERE id=? AND content_digest IS NULL",
                             (sha256(content), identity))
            updated += result.rowcount
        after = rows[-1][0]


def init_sqlite(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
    if "content_digest" not in columns:
        connection.execute("ALTER TABLE documents ADD COLUMN content_digest VARCHAR(64)")
    updated = backfill(connection.execute)
    connection.execute(f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON documents(kb_id,content_digest)")
    return updated


def mysql_executor(cursor):
    def execute(sql, params=()):
        cursor.execute(sql_for_mysql(sql), params)
        return cursor
    return execute


def mysql_index(execute):
    return [tuple(row) for row in execute("""
        SELECT column_name,non_unique FROM information_schema.statistics
        WHERE table_schema=DATABASE() AND table_name='documents' AND index_name=?
        ORDER BY seq_in_index
    """, (INDEX_NAME,)).fetchall()]


def require_mysql_backfill(connection):
    if (mysql_index(connection.execute) != [(column, 1) for column in INDEX_COLUMNS]
            or connection.execute("SELECT 1 FROM documents WHERE content_digest IS NULL LIMIT 1").fetchone()):
        raise ValueError("document_digest_migration_required: run backend/migrate_document_digest.py")

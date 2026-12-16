"""Backfill upload digests on an existing database with application writers stopped."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

import document_digest


def migrate_sqlite(path):
    uri = Path(path).absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        return document_digest.init_sqlite(connection)


def migrate_mysql(config_path):
    import pymysql

    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    options = {key: config[key] for key in ("host", "port", "user", "password", "database")}
    with pymysql.connect(**options, charset="utf8mb4", autocommit=True) as connection, connection.cursor() as cursor:
        execute = document_digest.mysql_executor(cursor)
        if execute("SHOW COLUMNS FROM documents LIKE 'content_digest'").fetchone() is None:
            execute("ALTER TABLE documents ADD COLUMN content_digest VARCHAR(64)")
        index = document_digest.mysql_index(execute)
        if index and index != [(column, 1) for column in document_digest.INDEX_COLUMNS]:
            raise ValueError("document_digest_index_definition_mismatch")
        # Each update is committed individually, so an interrupted copy can resume
        # at the remaining NULLs. Each MySQL DDL is atomic and independently rerunnable.
        updated = document_digest.backfill(execute)
        if not index:
            execute(f"ALTER TABLE documents ADD INDEX {document_digest.INDEX_NAME} (kb_id,content_digest)")
        return updated


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", type=Path, help="MySQL migration-account JSON file")
    source.add_argument("--sqlite", type=Path, help="Existing SQLite database file")
    args = parser.parse_args()
    started = time.monotonic()
    updated = migrate_sqlite(args.sqlite) if args.sqlite else migrate_mysql(args.config)
    print(json.dumps({"backend": "sqlite" if args.sqlite else "mysql", "rows_backfilled": updated,
                      "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}))

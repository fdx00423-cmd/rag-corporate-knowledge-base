"""Read-only SQL access shared by vector maintenance commands."""
from contextlib import closing, contextmanager
import sqlite3

import db


@contextmanager
def readonly_sql():
    if db.mysql_enabled():
        from mysql_storage import Connection, raw_connection
        with raw_connection() as raw:
            with raw.cursor() as cursor:
                cursor.execute("START TRANSACTION READ ONLY")
            try:
                yield Connection(raw)
            finally:
                raw.rollback()
    else:
        path = db.DATA / "app.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            yield connection

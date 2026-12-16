"""MySQL DB-API adapter for the SQL shared by the two persistence backends."""

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path


UTC_TEXT = "CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')"
ORDERED_TABLES = frozenset({"knowledge_bases", "documents", "conversations", "confidence_events",
                            "document_chunks", "evaluation_samples"})
SQL_MODE = "STRICT_TRANS_TABLES,NO_BACKSLASH_ESCAPES,NO_AUTO_VALUE_ON_ZERO,NO_ENGINE_SUBSTITUTION"


def options():
    path = os.getenv("KB_MYSQL_CONFIG")
    if not path:
        raise ValueError("KB_MYSQL_CONFIG must point to a database connection JSON file")
    config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not {"host", "port", "user", "password", "database"} <= config.keys():
        raise ValueError("MySQL connection configuration is incomplete")
    return {key: config[key] for key in ("host", "port", "user", "password", "database")}


def raw_connection(*, connect_timeout=5, read_timeout=60, write_timeout=60):
    import pymysql

    return pymysql.connect(**options(), autocommit=True, charset="utf8mb4", binary_prefix=True,
                           sql_mode=SQL_MODE, connect_timeout=connect_timeout,
                           read_timeout=read_timeout, write_timeout=write_timeout)


def check_readiness():
    # Bypass the write adapter: this query must never lock or update the guard.
    with raw_connection(connect_timeout=2, read_timeout=2, write_timeout=2) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM rag_write_guard WHERE id=1")
        if cursor.fetchone() is None:
            raise RuntimeError("mysql_write_guard_missing")


class Row(tuple):
    def __new__(cls, names, values):
        row = super().__new__(cls, (
            (int(value) if value == int(value) else float(value)) if isinstance(value, Decimal) else value
            for value in values
        ))
        row.names = names
        return row

    def keys(self):
        return self.names

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self.names.index(key)
            except ValueError as error:
                raise IndexError(key) from error
        return super().__getitem__(key)


class Result:
    def __init__(self, rows=(), rowcount=0, lastrowid=None):
        self.rows = iter(rows)
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def __iter__(self):
        return self.rows

    def fetchone(self):
        return next(self.rows, None)

    def fetchall(self):
        return list(self.rows)

    def close(self):
        self.rows = iter(())


def sql_for_mysql(sql):
    sql = re.sub(r"strftime\('%Y-%m-%dT%H:%M:%fZ',\s*'now'\)", lambda _: UTC_TEXT, sql)
    sql = re.sub(r"\bunixepoch\(\)", "UNIX_TIMESTAMP()", sql)
    sql = re.sub(r"\blast_insert_rowid\(\)", "LAST_INSERT_ID()", sql)
    sql = re.sub(r"\browid\b", "_sqlite_order", sql)
    conflict = re.search(r"\bON CONFLICT\s*\(([^)]+)\)\s+DO\s+(NOTHING|UPDATE SET)\b", sql, re.I)
    if conflict:
        if conflict[2].upper() == "NOTHING":
            column = conflict[1].split(",")[0].strip()
            sql = sql[:conflict.start()] + f"ON DUPLICATE KEY UPDATE `{column}`=`{column}`"
        else:
            sql = (sql[:conflict.start()] + "ON DUPLICATE KEY UPDATE" +
                   re.sub(r"\bexcluded\.(\w+)\b", r"VALUES(`\1`)", sql[conflict.end():]))
    sql = sql.replace("FROM sqlite_master WHERE type='table' AND name=",
                      "FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name=")
    pragma = re.fullmatch(r"PRAGMA table_info\((\w+)\)", sql.strip())
    if pragma:
        # Only the column-name position is consumed by the shared status CLI.
        sql = ("SELECT ordinal_position-1,column_name FROM information_schema.columns "
               f"WHERE table_schema=DATABASE() AND table_name='{pragma[1]}' ORDER BY ordinal_position")
    cleanup = re.match(r"\s*(?:(EXPLAIN)(?:\s+QUERY PLAN)?\s+)?DELETE FROM cache_fallback_daily_counts\b", sql, re.I)
    if cleanup and "INDEXED BY cache_fallback_daily_expiry" in sql:
        sql = ("EXPLAIN " if cleanup[1] else "") + (
            "DELETE FROM cache_fallback_daily_counts WHERE bucket_date<? ORDER BY bucket_date LIMIT 200"
        )
    if "LIMIT -1 OFFSET" in sql and "DELETE FROM semantic_cache_entries" in sql:
        sql = """DELETE FROM semantic_cache_entries WHERE namespace=? AND id IN (
            SELECT id FROM (SELECT id FROM semantic_cache_entries WHERE namespace=?
            ORDER BY created_at DESC LIMIT 18446744073709551615 OFFSET ?) AS expired_partition_entries)"""
    if "(SELECT max(a.attempt_no) FROM document_index_attempts a WHERE a.operation_id=?)" in sql and sql.lstrip().upper().startswith("UPDATE DOCUMENT_INDEX_ATTEMPTS"):
        sql = sql.replace("(SELECT max(a.attempt_no) FROM document_index_attempts a WHERE a.operation_id=?)",
                          "(SELECT a.latest FROM (SELECT MAX(attempt_no) AS latest FROM document_index_attempts WHERE operation_id=?) AS a)")
    # Escape Python's parameter formatting percent signs before binding qmarks.
    # Parameters never get interpolated as SQL text by the application.
    quoted = re.split(r"('(?:[^']|'')*'|`[^`]+`)", sql.replace("%", "%%"))
    return "".join(piece if index % 2 else piece.replace("?", "%s") for index, piece in enumerate(quoted))


class Connection:
    is_mysql = True

    def __init__(self, connection):
        self.connection = connection
        self.in_transaction = False
        self.locked = False
        self.root_savepoint = None

    def _call(self, statement, params=(), many=False):
        import pymysql

        try:
            with self.connection.cursor() as cursor:
                if many:
                    cursor.executemany(statement, params)
                else:
                    cursor.execute(statement, params)
                names = tuple(item[0] for item in cursor.description or ())
                rows = [Row(names, values) for values in cursor.fetchall()] if names else []
                return Result(rows, cursor.rowcount, cursor.lastrowid)
        except pymysql.IntegrityError as error:
            raise sqlite3.IntegrityError(f"mysql_constraint_{error.args[0]}") from error
        except pymysql.MySQLError as error:
            if error.args[0] == 1644:
                # The migrated invariant triggers use SIGNAL, equivalent to SQLite's RAISE(ABORT).
                raise sqlite3.IntegrityError("mysql_constraint_1644") from error
            raise sqlite3.OperationalError(f"mysql_statement_{error.args[0]}") from error

    def _begin(self, write):
        if not self.in_transaction:
            self._call("START TRANSACTION")
            self.in_transaction = True
        if write and not self.locked:
            # Preserve SQLite's single application writer during this migration.
            result = self._call("SELECT id FROM rag_write_guard WHERE id=1 FOR UPDATE")
            if result.fetchone() is None:
                raise sqlite3.OperationalError("mysql_write_guard_missing")
            self.locked = True

    def _returning(self, statement, params):
        base, fields = re.split(r"\s+RETURNING\s+", statement.strip(), maxsplit=1, flags=re.I)
        if fields == "change_seq" and "UPDATE knowledge_bases" in base:
            query, key = "SELECT change_seq FROM knowledge_bases WHERE id=? AND tenant_id=?", params
        elif fields == "id" and "UPDATE confidence_events" in base:
            query, key = "SELECT id FROM confidence_events WHERE conversation_id=? AND message_id=?", params[-2:]
        elif fields == "*" and "INSERT INTO document_index_tasks" in base:
            query, key = "SELECT * FROM document_index_tasks WHERE operation_id=?", params[:1]
        else:
            raise sqlite3.OperationalError("unsupported_mysql_returning_statement")
        updated = self.execute(base, params)
        return self.execute(query, key) if updated.rowcount else Result()

    def execute(self, statement, params=()):
        head = statement.strip().upper().split()
        if head[0] == "BEGIN":
            self._begin(write=len(head) > 1 and head[1] == "IMMEDIATE")
            return Result()
        if head[0] in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            self._begin(write=True)
            if re.search(r"\sRETURNING\s", statement, re.I):
                return self._returning(statement, params)
        if head[0] == "SAVEPOINT" and not self.in_transaction:
            self._begin(write=True)
            self.root_savepoint = head[-1]
        if head[0] == "RELEASE" and len(head) == 2:
            statement = "RELEASE SAVEPOINT " + statement.strip().split()[-1]
        result = self._call(sql_for_mysql(statement), params)
        if head[0] == "RELEASE" and head[-1] == self.root_savepoint:
            self.commit()
        return result

    def executemany(self, statement, params):
        rows = list(params)
        if not rows:
            return Result()
        self._begin(write=True)
        return self._call(sql_for_mysql(statement), rows, many=True)

    def commit(self):
        self._end("COMMIT")

    def rollback(self):
        self._end("ROLLBACK")

    def _end(self, command):
        try:
            if self.in_transaction:
                self._call(command)
        finally:
            self.in_transaction = False
            self.locked = False
            self.root_savepoint = None


@contextmanager
def connect():
    import pymysql

    try:
        raw = raw_connection()
    except pymysql.MySQLError as error:
        raise sqlite3.OperationalError(f"mysql_connection_{error.args[0]}") from error
    with raw:
        connection = Connection(raw)
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

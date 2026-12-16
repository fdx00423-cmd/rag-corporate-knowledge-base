"""Vector failure ledger and shared interprocess mutation lock."""

from contextlib import contextmanager
import os
import threading
import time

import db


SQLITE_DDL = """CREATE TABLE IF NOT EXISTS vector_sync_failures (
    id TEXT PRIMARY KEY,
    operation TEXT NOT NULL CHECK(operation IN ('upsert','delete')),
    chunk_id TEXT,
    document_id TEXT,
    kb_id TEXT,
    reason TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count>=0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    synced_at TEXT,
    CHECK(document_id IS NOT NULL OR kb_id IS NOT NULL),
    CHECK(operation!='upsert' OR (chunk_id IS NOT NULL AND document_id IS NOT NULL AND kb_id IS NOT NULL))
)"""
SQLITE_INDEX = "CREATE INDEX IF NOT EXISTS vector_sync_pending ON vector_sync_failures(synced_at,created_at,id)"
_write_lock = threading.RLock()
_lock_depth = threading.local()


@contextmanager
def mutation_lock():
    """Serialize vector mutations and maintenance across processes.

    Use the configured data directory shared by the single-host app and CLI.
    The context owns its handle; close releases the OS lock even after an error.
    """
    with _write_lock:
        if getattr(_lock_depth, 'value', 0):
            _lock_depth.value += 1
            try:
                yield
            finally:
                _lock_depth.value -= 1
            return
        with _outer_mutation_lock():
            _lock_depth.value = 1
            try:
                yield
            finally:
                _lock_depth.value = 0


@contextmanager
def _outer_mutation_lock():
    with (db.DATA / '.vector-sync.lock').open('a+b') as handle:
        if handle.seek(0, 2) == 0:
            handle.write(b'\0')
            handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (13, 11, 36):
                        raise
                    time.sleep(.05)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def init_schema(connection):
    connection.execute(SQLITE_DDL)
    connection.execute(SQLITE_INDEX)
    import vector_retirement
    vector_retirement.init_schema(connection)


def require_schema(connection):
    fields = {row[1] for row in connection.execute('PRAGMA table_info(vector_sync_failures)')}
    if not {'id', 'operation', 'chunk_id', 'document_id', 'kb_id', 'reason', 'retry_count',
            'created_at', 'synced_at'} <= fields:
        raise ValueError('vector_sync_migration_required: run backend/migrate_vector_sync.py')


def failure_reason(error):
    return (type(error).__name__ + ': ' + str(error))[:8000]


def pending(connection):
    require_schema(connection)
    return [dict(row) for row in connection.execute(
        'SELECT * FROM vector_sync_failures WHERE synced_at IS NULL ORDER BY created_at,id')]

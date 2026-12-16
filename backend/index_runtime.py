"""Single-host cutover gate and managed indexing worker."""

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

import db
import freshness
import index_publish
import rag
import sources

log = logging.getLogger(__name__)
LEASE_SECONDS = 180
RENEW_SECONDS = 30
LOCK_NAME = ".index-worker.lock"


class CutoverRejected(RuntimeError):
    pass


def mode_from_env():
    mode = os.getenv("CUTOVER_MODE")
    if mode is None:
        activation = any(os.getenv(name) for name in (
            "CUTOVER_APPLY_ID", "CUTOVER_STOP_RECORD", "CUTOVER_VERIFIED_BACKUP",
        ))
        return "new" if activation or db.mysql_enabled() or committed_cutover() else "legacy"
    if mode not in ("legacy", "new"):
        raise CutoverRejected("invalid_cutover_mode")
    return mode


def committed_cutover(connection=None):
    if connection is None:
        if db.mysql_enabled():
            with db.connect() as current:
                return committed_cutover(current)
        path = db.DATA / "app.sqlite3"
        if not path.exists():
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as read:
            read.row_factory = sqlite3.Row
            return committed_cutover(read)
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='index_cutover_state'").fetchone() is None:
        return None
    row = connection.execute("SELECT * FROM index_cutover_state WHERE singleton=1").fetchone()
    return dict(row) if row is not None else None


def check_start(mode, apply_id=None):
    record = committed_cutover()
    if mode == "legacy":
        if record:
            raise CutoverRejected("legacy_disabled_after_apply")
    elif (record is None or record["apply_id"] != apply_id
          or record["data_dir"] != str(db.DATA.resolve())):
        raise CutoverRejected("committed_apply_required")
    return record


@contextmanager
def worker_lock():
    """Hold a host-local OS lock, including during startup and shutdown."""
    db.DATA.mkdir(parents=True, exist_ok=True)
    with (db.DATA / LOCK_NAME).open("a+b") as handle:
        if handle.seek(0, 2) == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise CutoverRejected("active_index_worker") from exc
        yield
    # Closing the handle releases the lock on both platforms.


def verify_worker_start(mode):
    """Verify activation while the lifespan owns the worker lock; return whether it migrated."""
    apply_id = os.getenv("CUTOVER_APPLY_ID")
    migrated = False
    if mode == "new" and not apply_id:
        existing = committed_cutover()
        if existing is not None:
            apply_id = existing["apply_id"]
        else:
            stop_path = os.getenv("CUTOVER_STOP_RECORD")
            backup_path = os.getenv("CUTOVER_VERIFIED_BACKUP")
            if bool(stop_path) != bool(backup_path):
                raise CutoverRejected("activation_records_required")
            if stop_path:
                import index_cutover
                try:
                    stop, backup = (index_cutover.read_record(Path(path)) for path in (stop_path, backup_path))
                except (OSError, ValueError):
                    raise CutoverRejected("invalid_activation_records") from None
                result = index_cutover._apply_locked(stop, backup, initialize_schema=True)
                apply_id = result["apply_id"]
                migrated = True
                log.info("event=index_cutover_committed registered=%d", result["registered"])
    record = check_start(mode, apply_id)
    if record is not None:
        # Import locally to keep the CLI concrete and avoid an import cycle.
        import index_cutover
        index_cutover.check_stopped(json.loads(record["legacy_processes"]))
    return migrated


def _fail_attempt(connection, operation_id, attempt_no, reason, *, document_error=None, backends=None):
    result = connection.execute("""
        UPDATE document_index_attempts SET state='cleanup_pending',lease_until=NULL,error_code=?,
            updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE operation_id=? AND attempt_no=? AND state IN ('preparing','prepared')
    """, (reason, operation_id, attempt_no))
    if result.rowcount == 0:
        return
    connection.execute("""
        UPDATE document_index_tasks SET
            state=CASE WHEN NOT EXISTS (
                SELECT 1 FROM documents d WHERE d.id=document_index_tasks.document_id
                  AND d.kb_id=document_index_tasks.kb_id AND d.status<>'deleting'
                  AND d.current_task_generation=document_index_tasks.task_generation
                  AND d.change_revision=document_index_tasks.anchor_change_revision
            ) THEN 'superseded' WHEN ? THEN 'dead_letter' ELSE 'queued' END,
            error_code=?
        WHERE operation_id=? AND state='running'
          AND ?=(SELECT max(attempt_no) FROM document_index_attempts WHERE operation_id=?)
    """, (document_error is not None or attempt_no == 3, reason, operation_id, attempt_no, operation_id))
    connection.execute("""
        UPDATE documents SET status='failed',error=?
        WHERE status IN ('queued','indexing') AND EXISTS (
            SELECT 1 FROM document_index_tasks t WHERE t.operation_id=? AND t.state='dead_letter'
              AND t.document_id=documents.id AND t.kb_id=documents.kb_id
              AND t.task_generation=documents.current_task_generation
              AND t.anchor_change_revision=documents.change_revision
        )
    """, (document_error or "index_attempts_exhausted", operation_id))
    # Include lease expiry / process-crash recovery, even without a later publish.
    # The state transition and discard job must commit together.
    import vector_retirement
    task = connection.execute('SELECT document_id,kb_id FROM document_index_tasks WHERE operation_id=?', (operation_id,)).fetchone()
    if backends is None:
        backends = rag.vector_store().retirement_targets()
    return vector_retirement.enqueue(connection,document_id=task['document_id'],kb_id=task['kb_id'],
        backends=backends,kind='discard',operation_id=operation_id,attempt_no=attempt_no,
        key=f'discard:{operation_id}:{attempt_no}')


def claim(connection):
    """Reclaim expired attempts and claim a current task in one IMMEDIATE transaction."""
    freshness._require_transaction(connection)
    expired = connection.execute("""
        SELECT a.operation_id,a.attempt_no FROM document_index_attempts a
        JOIN document_index_tasks t ON t.operation_id=a.operation_id
        WHERE t.state='running' AND a.state IN ('preparing','prepared')
          AND (a.lease_until IS NULL OR a.lease_until<=unixepoch())
    """).fetchall()
    for operation_id, attempt_no in expired:
        _fail_attempt(connection, operation_id, attempt_no, "index_lease_expired")
    row = connection.execute("""
        SELECT t.operation_id,t.document_id,
            coalesce((SELECT max(a.attempt_no) FROM document_index_attempts a WHERE a.operation_id=t.operation_id),0)+1 AS next_attempt
        FROM document_index_tasks t
        JOIN documents d ON d.id=t.document_id AND d.kb_id=t.kb_id
        JOIN knowledge_bases k ON k.id=t.kb_id AND k.tenant_id=t.tenant_id AND k.deleting=0
        WHERE t.state='queued' AND d.status IN ('queued','indexing') AND d.source_indexed=0
          AND d.current_task_generation=t.task_generation AND d.change_revision=t.anchor_change_revision
        ORDER BY t.created_at,t.operation_id LIMIT 1
    """).fetchone()
    if row is None:
        return None
    operation, document, attempt = tuple(row)
    connection.execute("""
        INSERT INTO document_index_attempts(operation_id,attempt_no,state,lease_until)
        VALUES(?,?,'preparing',unixepoch()+?)
    """, (operation, attempt, LEASE_SECONDS))
    connection.execute("UPDATE document_index_tasks SET state='running',error_code=NULL WHERE operation_id=?", (operation,))
    connection.execute("UPDATE documents SET status='indexing',error=NULL WHERE id=?", (document,))
    return operation, attempt


def renew(connection, operation_id, attempt_no):
    freshness._require_transaction(connection)
    updated = connection.execute("""
        UPDATE document_index_attempts SET lease_until=unixepoch()+?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE operation_id=? AND attempt_no=? AND state IN ('preparing','prepared')
          AND cleanup_lease IS NULL AND lease_until>unixepoch()
          AND attempt_no=(SELECT max(a.attempt_no) FROM document_index_attempts a WHERE a.operation_id=?)
          AND EXISTS (
            SELECT 1 FROM document_index_tasks t
            JOIN documents d ON d.id=t.document_id AND d.kb_id=t.kb_id
            JOIN knowledge_bases k ON k.id=t.kb_id AND k.tenant_id=t.tenant_id AND k.deleting=0
            WHERE t.operation_id=? AND t.state='running' AND d.status='indexing'
              AND d.current_task_generation=t.task_generation AND d.change_revision=t.anchor_change_revision
          )
    """, (LEASE_SECONDS, operation_id, attempt_no, operation_id, operation_id))
    return updated.rowcount == 1


def _heartbeat(done, operation, attempt):
    while not done.wait(RENEW_SECONDS):
        try:
            with db.connect() as connection, freshness.write_transaction(connection):
                if not renew(connection, operation, attempt):
                    return
        except sqlite3.Error:
            log.warning("index_lease_renewal_failed")


def run_attempt(operation, attempt):
    import vector_retirement
    import vector_sync
    done = threading.Event()
    heartbeat = threading.Thread(target=_heartbeat, args=(done, operation, attempt), name="index-lease")
    heartbeat.start()
    store = None
    try:
        store = rag.vector_store()
        with db.connect() as connection:
            source = index_publish.load_source(connection, operation, attempt)
        receipt = index_publish.prepare_vectors(source, store=store,
                                                embed_documents=rag.embeddings().embed_documents)
        # Keep patrol/replay outside the acknowledged publication+retirement
        # boundary. The pointer/outbox commit precedes all destructive cleanup.
        with rag.index_lock, vector_sync.mutation_lock():
            with db.connect() as connection, freshness.write_transaction(connection):
                index_publish.publish(connection, receipt)
            try:
                vector_retirement.run_job(vector_retirement.publication_job_id(operation,attempt), store.retirement_targets())
            except Exception:
                # The committed outbox survives even a ledger/database outage.
                # Never route a cleanup failure into the publication rollback.
                log.exception('vector_retirement_outbox_pending operation=%s attempt=%s',operation,attempt)
    except Exception as error:
        reason, document_error = "index_attempt_failed", None
        if isinstance(error, sources.DocumentContentError):
            reason, document_error = "invalid_document", str(error)
        log.warning("%s operation=%s attempt=%s", reason, operation, attempt)
        with db.connect() as connection, freshness.write_transaction(connection):
            cleanup = _fail_attempt(connection, operation, attempt, reason, document_error=document_error,
                backends=store.retirement_targets() if store is not None else None)
        if cleanup:
            try:
                vector_retirement.run_job(cleanup,store.retirement_targets())
            except Exception:
                log.exception('vector_retirement_outbox_pending operation=%s attempt=%s',operation,attempt)
    finally:
        done.set()
        heartbeat.join()


def purge_deleted_document(previous_id):
    """Run only on the managed worker, between attempts. Keep failed tombstones."""
    with db.connect() as connection:
        row = connection.execute("""
            SELECT id,kb_id FROM documents WHERE status='deleting'
            ORDER BY (id>?) DESC,id LIMIT 1
        """, (previous_id,)).fetchone()
    if row is None:
        return ""
    document_id, kb_id = row
    try:
        rag.vector_store().delete_by_document(document_id, kb_id=kb_id)
    except Exception:
        log.warning("document_id=%s error_code=document_vector_cleanup_failed", document_id)
        return document_id
    with db.connect() as connection, freshness.write_transaction(connection):
        connection.execute("DELETE FROM documents WHERE id=? AND kb_id=? AND status='deleting'", (document_id, kb_id))
        connection.execute("""
            UPDATE document_index_attempts SET state='cleaned',lease_until=NULL,
                cleanup_lease=NULL,cleanup_lease_until=NULL,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE state<>'cleaned' AND operation_id IN (
                SELECT operation_id FROM document_index_tasks WHERE document_id=? AND kb_id=?
            )
        """, (document_id, kb_id))
    return document_id


def worker(stop):
    next_cleanup = 0.0
    next_purge = 0.0
    last_purged = ""
    next_retirement = 0.0
    while not stop.is_set():
        try:
            if time.monotonic() >= next_purge:
                next_purge = time.monotonic() + 2
                last_purged = purge_deleted_document(last_purged)
            with db.connect() as connection, freshness.write_transaction(connection):
                if time.monotonic() >= next_cleanup:
                    connection.execute("DELETE FROM semantic_cache_entries WHERE expires_at<=?", (time.time(),))
                    next_cleanup = time.monotonic() + 60
                ticket = claim(connection)
            if ticket is not None:
                run_attempt(*ticket)
            elif time.monotonic() >= next_retirement:
                next_retirement = time.monotonic() + 5
                import vector_retirement
                vector_retirement.drain(limit=1)
        except sqlite3.Error:
            log.warning("index_worker_database_error")
            ticket = None
        if ticket is None:
            stop.wait(0.4)

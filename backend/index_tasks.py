"""A1.1 storage and transaction primitives for managed document indexing.

The current worker still owns the old queue. Schema initialization only adds
storage. A1.2 performs the stopped-writer cutover and calls the reservation
primitive from the enqueue transaction. Chroma work belongs outside that transaction.
"""

import hashlib
import sqlite3
from contextlib import closing
from uuid import uuid4

from freshness import TENANT_ID, _require_transaction, version_hash


DOCUMENT_FIELDS = {
    "current_task_generation": """INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(current_task_generation)='integer' AND current_task_generation>=0)""",
    # Legacy documents have NULL here even when index_generation contains a UUID.
    "published_index_attempt_no": """INTEGER CHECK(published_index_attempt_no IS NULL OR
        (typeof(published_index_attempt_no)='integer' AND published_index_attempt_no>0
         AND index_generation IS NOT NULL))""",
}

TASK_DDL = """CREATE TABLE document_index_tasks (
    operation_id TEXT NOT NULL PRIMARY KEY CHECK(length(operation_id)>0),
    tenant_id TEXT NOT NULL CHECK(tenant_id='local'),
    kb_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    task_generation INTEGER NOT NULL CHECK(typeof(task_generation)='integer' AND task_generation>0),
    anchor_change_revision INTEGER NOT NULL CHECK(typeof(anchor_change_revision)='integer' AND anchor_change_revision>0),
    hash_rule_version INTEGER NOT NULL CHECK(hash_rule_version IN (1,2)),
    origin TEXT NOT NULL CHECK(origin IN ('managed','legacy_takeover')),
    source_version INTEGER NOT NULL CHECK(typeof(source_version)='integer' AND source_version>0),
    source_classification TEXT NOT NULL CHECK(source_classification IN ('shared','restricted')),
    source_content_digest TEXT NOT NULL CHECK(length(source_content_digest)=64
        AND source_content_digest NOT GLOB '*[^0-9a-f]*'),
    source_filename TEXT NOT NULL CHECK(length(trim(source_filename))>0),
    source_url TEXT,
    previous_index_generation TEXT,
    prev_version_hash TEXT NOT NULL,
    new_version_hash TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK(state IN ('queued','running','published','superseded','dead_letter','blocked')),
    published_attempt_no INTEGER,
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK((state='published') = (published_attempt_no IS NOT NULL)),
    CHECK(
        (hash_rule_version=1 AND length(prev_version_hash)=64 AND length(new_version_hash)=64
            AND prev_version_hash NOT GLOB '*[^0-9a-f]*' AND new_version_hash NOT GLOB '*[^0-9a-f]*')
        OR (hash_rule_version=2 AND length(prev_version_hash)=73 AND length(new_version_hash)=73
            AND substr(prev_version_hash,1,9)='state-v2:' AND substr(new_version_hash,1,9)='state-v2:'
            AND substr(prev_version_hash,10) NOT GLOB '*[^0-9a-f]*'
            AND substr(new_version_hash,10) NOT GLOB '*[^0-9a-f]*')
    ),
    UNIQUE(tenant_id, document_id, task_generation),
    FOREIGN KEY(operation_id, published_attempt_no) REFERENCES document_index_attempts(operation_id, attempt_no)
)"""

ATTEMPT_DDL = """CREATE TABLE document_index_attempts (
    operation_id TEXT NOT NULL REFERENCES document_index_tasks(operation_id),
    attempt_no INTEGER NOT NULL CHECK(typeof(attempt_no)='integer' AND attempt_no BETWEEN 1 AND 3),
    state TEXT NOT NULL CHECK(state IN
        ('preparing','prepared','published','abandoned','retired','cleanup_pending','cleaned')),
    lease_until INTEGER CHECK(lease_until IS NULL OR typeof(lease_until)='integer'),
    cleanup_lease TEXT,
    cleanup_lease_until INTEGER CHECK(cleanup_lease_until IS NULL OR typeof(cleanup_lease_until)='integer'),
    error_code TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK((cleanup_lease IS NULL) = (cleanup_lease_until IS NULL)),
    CHECK(cleanup_lease IS NULL OR state='cleanup_pending'),
    PRIMARY KEY(operation_id, attempt_no)
) WITHOUT ROWID"""


class IndexTaskMigrationConflict(RuntimeError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("index_task_schema_conflict: " + ",".join(errors))


def preflight(connection=None):
    """Re-run on the same BEGIN IMMEDIATE at cutover after stopping legacy writers.

    Only IDs, counts and classifications leave this function. Recoverability
    checks existing stored fields. A1.2 revalidates the source before registration.
    """
    if connection is None:
        from db import DATA

        uri = (DATA / "app.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as read:
            read.execute("PRAGMA query_only=ON")
            read.execute("BEGIN")
            return preflight(read)

    columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
    schemas = {}
    schema_errors = []
    for table, expected in (("document_index_tasks", TASK_DDL), ("document_index_attempts", ATTEMPT_DDL)):
        row = connection.execute("SELECT type,sql FROM sqlite_master WHERE name=?", (table,)).fetchone()
        schemas[table] = row is not None
        if row is not None and (row[0] != "table" or row[1] != expected):
            schema_errors.append(table)

    candidates = []
    if {"id", "content", "status", "filename", "kb_id"} <= columns:
        version_ok = "typeof(version)='integer' AND version>0" if "version" in columns else "1"
        classification_ok = "classification IN ('shared','restricted')" if "classification" in columns else "1"
        generation_ok = "1"
        if "index_generation" in columns:
            generation_ok = "(index_generation IS NULL OR (typeof(index_generation)='text' AND trim(index_generation)<>''))"
        managed = "NULL"
        if schemas["document_index_tasks"] and "current_task_generation" in columns and not schema_errors:
            managed = """(SELECT hash_rule_version FROM document_index_tasks t
                WHERE t.document_id=d.id AND t.kb_id=d.kb_id AND t.tenant_id='local'
                  AND t.task_generation=d.current_task_generation)"""
        rows = connection.execute(f"""
            SELECT id,status, CASE WHEN typeof(content)='blob' AND length(content)>0
                AND typeof(filename)='text' AND trim(filename)<>'' AND ({version_ok})
                AND ({classification_ok}) AND ({generation_ok})
                THEN 1 ELSE 0 END, {managed}
            FROM documents d WHERE status IN ('queued','indexing') ORDER BY id
        """)
        for document_id, status, usable_source, rule in rows:
            if not usable_source:
                classification = "source_snapshot_unavailable"
            elif rule is not None:
                classification = "registered_v1" if rule == 1 else "registered_v2"
            else:
                classification = "takeover_v2"
            candidates.append({"document_id": document_id, "status": status, "classification": classification})
    return {
        "schema_errors": schema_errors,
        "ledger_tables": schemas,
        "queued": sum(item["status"] == "queued" for item in candidates),
        "indexing": sum(item["status"] == "indexing" for item in candidates),
        "legacy_candidates": candidates,
        "cutover_blocked": bool(schema_errors or any(
            item["classification"] == "source_snapshot_unavailable" for item in candidates)),
    }


def init_schema(connection):
    """Called by db.init in its existing transaction. Never registers tasks."""
    _require_transaction(connection)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
    for name, definition in DOCUMENT_FIELDS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE documents ADD COLUMN {name} {definition}")
    for ddl in (TASK_DDL, ATTEMPT_DDL):
        connection.execute(ddl.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))

    connection.execute("""CREATE INDEX IF NOT EXISTS document_index_task_queue
        ON document_index_tasks(state, created_at, operation_id)""")
    connection.execute("""CREATE INDEX IF NOT EXISTS document_index_attempt_cleanup
        ON document_index_attempts(state, updated_at, operation_id, attempt_no)""")
    connection.execute("""CREATE TRIGGER IF NOT EXISTS index_task_frozen_input
        BEFORE UPDATE OF operation_id, tenant_id, kb_id, document_id, task_generation,
            anchor_change_revision, hash_rule_version, origin, source_version, source_classification,
            source_content_digest, source_filename, source_url, previous_index_generation, prev_version_hash, new_version_hash
        ON document_index_tasks BEGIN
            SELECT RAISE(ABORT, 'immutable_index_task_input');
        END""")
    for action in ("INSERT", "UPDATE OF published_index_attempt_no, index_generation, kb_id, id"):
        trigger = "insert" if action == "INSERT" else "update"
        connection.execute(f"""CREATE TRIGGER IF NOT EXISTS index_publication_{trigger}
            BEFORE {action} ON documents WHEN NEW.published_index_attempt_no IS NOT NULL
            AND NOT EXISTS (
                SELECT 1 FROM document_index_tasks t JOIN document_index_attempts a
                  ON a.operation_id=t.operation_id AND a.attempt_no=t.published_attempt_no
                WHERE t.operation_id=NEW.index_generation AND t.published_attempt_no=NEW.published_index_attempt_no
                  AND t.document_id=NEW.id AND t.kb_id=NEW.kb_id AND t.state='published' AND a.state='published'
            )
            BEGIN SELECT RAISE(ABORT, 'invalid_index_publication'); END""")
    connection.execute("""CREATE TRIGGER IF NOT EXISTS index_published_task_immutable
        BEFORE UPDATE OF published_attempt_no, state ON document_index_tasks
        WHEN OLD.state='published' AND
            (NEW.state<>'published' OR NEW.published_attempt_no IS NOT OLD.published_attempt_no)
        BEGIN SELECT RAISE(ABORT, 'immutable_published_index_task'); END""")
    connection.execute("""CREATE TRIGGER IF NOT EXISTS index_attempt_transition
        BEFORE UPDATE OF state,operation_id,attempt_no ON document_index_attempts
        WHEN NEW.operation_id<>OLD.operation_id OR NEW.attempt_no<>OLD.attempt_no
            OR (OLD.state IN ('abandoned','retired','cleanup_pending','cleaned')
                AND NEW.state NOT IN ('abandoned','retired','cleanup_pending','cleaned'))
            OR (NEW.state<>'published' AND EXISTS (
                SELECT 1 FROM documents d WHERE d.index_generation=OLD.operation_id
                  AND d.published_index_attempt_no=OLD.attempt_no))
        BEGIN SELECT RAISE(ABORT, 'invalid_index_attempt_transition'); END""")


def reserve(connection, *, kb_id, document_id, hash_rule_version, origin="managed"):
    """Allocate the source revision, task generation and frozen inputs together.

    Caller owns BEGIN IMMEDIATE and rolls back its whole operation on error.
    Scope, revision and source digest must be checked again in A1.2 before
    publish. This primitive leaves visibility and knowledge sequence to the
    caller's business transaction. New reservations are always v2.
    """
    _require_transaction(connection)
    if type(hash_rule_version) is not int or hash_rule_version != 2:
        raise ValueError("new_index_task_requires_v2")
    if origin not in ("managed", "legacy_takeover"):
        raise ValueError("invalid_index_task_origin")
    source = connection.execute("""
        SELECT d.* FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
        WHERE d.id=? AND d.kb_id=? AND k.tenant_id=? AND k.deleting=0 AND d.status<>'deleting'
    """, (document_id, kb_id, TENANT_ID)).fetchone()
    if source is None:
        raise ValueError("index_source_unavailable")
    content = source["content"]
    filename = source["filename"]
    if not isinstance(content, bytes) or not content or not isinstance(filename, str) or not filename.strip():
        raise ValueError("source_snapshot_unavailable")
    content_digest = hashlib.sha256(content).hexdigest()
    if origin == "legacy_takeover":
        if source["status"] not in ("queued", "indexing"):
            raise ValueError("index_source_not_legacy_queued")
        registered = connection.execute("""
            SELECT * FROM document_index_tasks WHERE tenant_id=? AND kb_id=? AND document_id=? AND task_generation=?
        """, (TENANT_ID, kb_id, document_id, source["current_task_generation"])).fetchone()
        if registered is not None:
            if (registered["anchor_change_revision"] != source["change_revision"]
                    or registered["source_content_digest"] != content_digest
                    or registered["source_version"] != source["version"]
                    or registered["source_classification"] != source["classification"]
                    or registered["source_filename"] != filename
                    or registered["source_url"] != source["source_url"]):
                raise ValueError("index_task_source_changed")
            return dict(registered)

    operation_id = uuid4().hex
    stored_revision = source["change_revision"]
    previous_generation = source["index_generation"]
    previous_hash = version_hash(source["version"], content_digest, source["classification"], stored_revision,
                                 hash_rule_version=hash_rule_version, index_generation=previous_generation)
    revision = stored_revision + 1
    new_hash = version_hash(source["version"], content_digest, source["classification"], revision,
                            hash_rule_version=hash_rule_version, index_generation=operation_id)
    generation = source["current_task_generation"] + 1
    connection.execute("""
        UPDATE documents SET current_task_generation=?, change_revision=? WHERE id=? AND kb_id=?
    """, (generation, revision, document_id, kb_id))
    row = connection.execute("""
        INSERT INTO document_index_tasks(operation_id,tenant_id,kb_id,document_id,task_generation,
            anchor_change_revision,hash_rule_version,origin,source_version,source_classification,
            source_content_digest,source_filename,source_url,previous_index_generation,prev_version_hash,new_version_hash)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *
    """, (operation_id, TENANT_ID, kb_id, document_id, generation, revision, hash_rule_version, origin,
          source["version"], source["classification"], content_digest, filename, source["source_url"],
          previous_generation, previous_hash, new_hash)).fetchone()
    return dict(row)

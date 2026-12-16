"""Generated-answer persistence and snapshots; no workers, embeddings, or file IO.

ADDED-DOCUMENT CONTRACT
document_added is recorded_only (recorded, awaiting a future candidate module).
Recording NEVER creates review tasks. The first release MUST NOT embed messages
on demand or scan them for live Top-K. Potential candidates (Top-K or same business
domain/department) remain disabled until historical question vectors and reliable
scope metadata are available. Direct content-update dependencies remain mandatory
review items when business wiring is implemented; reindexed is not content_updated.

CHANGE_SEQ CONTRACT
Callers MUST open BEGIN IMMEDIATE before any state read, then atomically increment
knowledge_bases.change_seq with UPDATE ... RETURNING (or SELECT + UPDATE in that
same write transaction). Never read then write the sequence outside a transaction.
Use write_transaction for transaction ownership; next_change_seq does not commit.
The event, dependency/freshness mutations, cache eviction and sequence update must
commit together. Retries reuse the original version-hash pair and existing event.
Only the future business hooks may apply state transitions or invalidate answers.
The generated path only records its own evidence and freshness, never change events.

SEMANTIC CACHE CONTRACT (future semantic_cache integration)
On a change, DELETE new entries WHERE tenant_id=? AND kb_id=?; include change_seq
in the existing versioned namespace so legacy entries with kb_id IS NULL become
unreachable. NEVER actively bulk-delete legacy NULL-kb_id entries. NEVER delete all
caches for a tenant. Existing TTL expiry remains allowed. This module does not
change namespace calculation or delete any cache entries in this round.

ARCHIVE AND REVIEW CONTRACT
Historical originals use filesystem paths relative to db.DATA plus SHA-256 digest,
not SQLite BLOBs. Only generated contained paths may be read, after current document
existence/permission checks; old classification snapshots never grant access.
Keep three OLD versions by default, configurable separately from the current file.
No archive IO or retention runs here. Retention/deletion must not cascade into
answer_dependencies: chunk identity, digest, locator and version survive.
Admin-only task aggregation key is (event_id, tenant_id, kb_id), UNIQUE on exactly
those columns. Owners live in task items. One task per event/KB bounds task count;
all direct answer items must be retained even above configured limits, paginated,
never silently truncated. Items deduplicate by (event_id, tenant_id, answer_id).

BACKFILL AND LOGGING CONTRACT
Snapshot a fixed upper message ID, then keyset-page by message ID. Dependency writes
and cursor/count advancement MUST share one BEGIN IMMEDIATE transaction per batch.
Resume only committed progress. No history is automatically backfilled on import
or db.init. Logs may contain ONLY event IDs, statuses, counts, and error codes;
never questions, answers, excerpts, credentials, raw exceptions, or source paths.
"""

import hashlib
import access
import json
import os
import re
import sqlite3
import snapshot_cache
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

TENANT_ID = "local"
ABSENT_VERSION_HASH = "absent"
CHANGE_TYPES = frozenset({
    "document_added", "content_updated", "document_deleted", "classification_changed", "reindexed",
})
CHANGE_STATUSES = frozenset({"recorded_only", "pending_analysis", "analyzing", "completed", "failed"})
FRESHNESS_STATUSES = frozenset({"fresh", "pending_review", "invalid", "unknown"})
TASK_STATUSES = frozenset({"pending", "in_progress", "resolved"})
ERROR_CODES = frozenset({"analysis_failed", "archive_unavailable", "backfill_failed", "state_changed"})


@dataclass(frozen=True)
class Settings:
    history_versions: int = 3
    backfill_batch_size: int = 100
    max_review_tasks: int = 100
    candidate_top_k: int = 50  # Reserved, NOT permission to run candidate generation.

    def __post_init__(self):
        for value in (self.history_versions, self.backfill_batch_size, self.max_review_tasks, self.candidate_top_k):
            if type(value) is not int or value < 1:
                raise ValueError("Freshness limits must be positive integers")

    @classmethod
    def from_env(cls):
        return cls(**{
            field: int(os.getenv(name, str(default))) for field, name, default in (
                ("history_versions", "KB_HISTORY_VERSIONS", 3),
                ("backfill_batch_size", "KB_FRESHNESS_BACKFILL_BATCH_SIZE", 100),
                ("max_review_tasks", "KB_FRESHNESS_MAX_REVIEW_TASKS", 100),
                ("candidate_top_k", "KB_FRESHNESS_CANDIDATE_TOP_K", 50),
            )
        })


@contextmanager
def write_transaction(connection):
    """Own a BEGIN IMMEDIATE transaction; reject nesting rather than commit caller work."""
    if connection.in_transaction:
        raise ValueError("Freshness write transaction cannot be nested")
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _require_transaction(connection):
    if not connection.in_transaction:
        raise ValueError("Caller must open BEGIN IMMEDIATE")


def next_change_seq(connection, kb_id):
    """Persistence primitive; caller MUST hold BEGIN IMMEDIATE, no implicit commit."""
    _require_transaction(connection)
    row = connection.execute("""
        UPDATE knowledge_bases SET change_seq=change_seq+1
        WHERE id=? AND tenant_id=? AND deleting=0 RETURNING change_seq
    """, (kb_id, TENANT_ID)).fetchone()
    if row is None:
        raise ValueError("Knowledge base unavailable")
    return row["change_seq"]


def version_hash(version, content_digest, classification, change_revision, *,
                 hash_rule_version=1, index_generation=None):
    """Preserve the four-argument v1 bytes. V2 adds the document index publication ID.

    change_seq tracks committed KB changes. index_generation identifies a
    document index publication. A queued operation pins its hash rule explicitly.
    """
    if (type(version) is not int or version < 1 or type(change_revision) is not int or change_revision < 0
            or classification not in {"shared", "restricted"}
            or not isinstance(content_digest, str) or re.fullmatch(r"[0-9a-f]{64}", content_digest) is None):
        raise ValueError("Invalid version state")
    state = [version, content_digest, classification, change_revision]
    if type(hash_rule_version) is not int or hash_rule_version not in (1, 2):
        raise ValueError("unsupported_hash_rule")
    if hash_rule_version == 1:
        if index_generation is not None:
            raise ValueError("v1_does_not_accept_index_generation")
        prefix = ""
    else:
        if index_generation is not None and (not isinstance(index_generation, str) or not index_generation.strip()):
            raise ValueError("invalid_index_generation")
        state.append(index_generation)
        prefix = "state-v2:"
    return prefix + hashlib.sha256(json.dumps(state, separators=(",", ":")).encode()).hexdigest()


class GenerationPersistenceError(RuntimeError):
    """Core metadata failure. MUST escape publish_turn and roll back its transaction."""

    error_code = "generated_persistence_failed"


@dataclass(frozen=True)
class DependencySnapshot:
    document_id: str
    chunk_id: str
    version: int
    chunk_digest: str
    locator: str


def document_fingerprint(documents, *, content_hasher=None):
    """Fingerprint exactly SIX fields per document, sorted by document_id:
    document_id + version + SHA256(original content bytes) + classification
    + source_indexed + index_generation. Document-set additions/deletions also
    change the hash. change_revision/status/filename/source_url are NOT included.

    Production preflight found 11/11 retrievable rows with NULL index_generation.
    NULL therefore is a valid TAGGED sentinel, distinct from every real string.
    NULL -> non-NULL IS detected. Index changes which leave it NULL AND leave all
    other fields unchanged cannot be detected. A missing key is NOT SQL NULL.
    Any missing/invalid field or failed read invalidates the WHOLE fingerprint;
    never compute a partial hash. source_indexed=0 is valid.
    """
    states = []
    try:
        for row in documents:
            document_id, version, content = row["document_id"], row["version"], row["content"]
            classification, indexed, generation = row["classification"], row["source_indexed"], row["index_generation"]
            if (not isinstance(document_id, str) or not document_id
                    or type(version) is not int or version < 1
                    or not isinstance(content, (bytes, bytearray, memoryview))
                    or classification not in {"shared", "restricted"}
                    or type(indexed) is not int or indexed not in {0, 1}
                    or (generation is not None and (not isinstance(generation, str) or not generation))):
                return None
            generation_state = ["null"] if generation is None else ["value", generation]
            content_hash = (content_hasher(row) if content_hasher else hashlib.sha256(content).hexdigest())
            states.append([document_id, version, content_hash,
                           classification, indexed, generation_state])
        states.sort(key=lambda state: state[0])
        if len({state[0] for state in states}) != len(states):
            return None
    except (KeyError, IndexError, TypeError, ValueError, sqlite3.Error):
        return None
    return hashlib.sha256(json.dumps(states, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


_knowledge_fingerprints = snapshot_cache.BoundedCache(128)
_content_hashes = snapshot_cache.BoundedCache(8192)


def _read_fingerprint(connection, kb_id, role, tracked):
    permitted, params = access.predicate(role, "d")
    token = 'r.revision' if tracked else 'NULL'
    join = 'LEFT JOIN document_parse_revisions r ON r.id=d.id' if tracked else ''
    rows = connection.execute(f"""
        SELECT d.id AS document_id,d.version,d.content,d.classification,d.source_indexed,d.index_generation,
               {token} AS document_revision
        FROM documents d {join} WHERE d.kb_id=? AND {permitted} ORDER BY d.id
    """, (kb_id, *params))

    def hash_content(row):
        token = row['document_revision']
        key = (row['document_id'], row['version'], token) if token else None
        return _content_hashes.get(key, lambda: hashlib.sha256(row['content']).hexdigest())

    with closing(rows) as documents:
        return document_fingerprint(documents, content_hasher=hash_content)


def capture_knowledge(connection, kb_id, role):
    """Caller owns a transaction. Permission-filter BEFORE reading original bytes.

    At publication role MUST be freshly read, not the generation-time role. The
    scope is the whole currently authorized KB document set, NOT just cited docs.
    A matching transactional snapshot reuses the existing byte-exact fingerprint.
    """
    _require_transaction(connection)
    snapshot = {"kb_id": kb_id, "change_seq": None, "fingerprint": None}
    if role not in {"admin", "user"}:
        return snapshot
    try:
        kb = connection.execute("""
            SELECT change_seq,protocol_version,epoch,ready FROM knowledge_bases
            WHERE id=? AND tenant_id=? AND deleting=0
        """, (kb_id, TENANT_ID)).fetchone()
        if kb is None or type(kb["change_seq"]) is not int or kb["change_seq"] < 0:
            return snapshot
        snapshot["change_seq"] = kb["change_seq"]
        snapshot.update(protocol_version=kb["protocol_version"], epoch=kb["epoch"], ready=kb["ready"])
        revision = snapshot_cache.revision(connection, kb_id)
        key = (*revision, str(role), getattr(role, 'department', None)) if revision else None
        snapshot["fingerprint"] = _knowledge_fingerprints.get(
            key, lambda: _read_fingerprint(connection, kb_id, role, revision is not None))
    except sqlite3.Error:
        # Missing/failed snapshot reads mean unknown, never a partial fingerprint.
        snapshot["fingerprint"] = None
    return snapshot


def evidence_snapshot(row):
    """Freeze a permission-checked retrieval row; never re-read Chroma to persist it."""
    try:
        digest = hashlib.sha256(row["excerpt"].encode()).hexdigest()
        locator = json.loads(row["locator"])
        if (not isinstance(row["document_id"], str) or not row["document_id"]
                or not isinstance(row["chunk_id"], str) or not row["chunk_id"]
                or type(row["version"]) is not int or row["version"] < 1
                or row["digest"] != digest or not isinstance(locator, dict)
                or type(locator.get("start")) is not int or type(locator.get("end")) is not int
                or not 0 <= locator["start"] < locator["end"]):
            return None
        return DependencySnapshot(row["document_id"], row["chunk_id"], row["version"], digest,
                                  json.dumps(locator, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None


def _valid_knowledge(snapshot):
    return (isinstance(snapshot, dict) and isinstance(snapshot.get("kb_id"), str)
            and type(snapshot.get("change_seq")) is int and snapshot["change_seq"] >= 0
            and isinstance(snapshot.get("fingerprint"), str)
            and re.fullmatch(r"[0-9a-f]{64}", snapshot["fingerprint"]) is not None)


def record_generated(connection, answer_id, dependencies, before, after, citation_status, complete):
    """Core write, SAME BEGIN IMMEDIATE as messages. Failure MUST propagate.

    checked_change_seq is the RETRIEVAL BASELINE, not a new current version stamp.
    It is read, never hardcoded/incremented here. Until mutation hooks advance it,
    the full fingerprint is required as well. Later rollout may force old baseline
    answers to fall back; NEVER bulk raise their baselines without revalidation.
    Refusal/malformed/untraceable output is unknown BEFORE testing version drift.
    """
    _require_transaction(connection)
    try:
        answer = connection.execute("SELECT role,status FROM messages WHERE id=?", (answer_id,)).fetchone()
        if answer is None or (answer["role"], answer["status"]) != ("assistant", "done"):
            raise ValueError("answer_not_published")
        for item in dependencies:
            if not isinstance(item, DependencySnapshot):
                raise ValueError("invalid_dependency_snapshot")
            identity = (TENANT_ID, answer_id, item.document_id, item.chunk_id, item.version)
            connection.execute("""
                INSERT INTO answer_dependencies(tenant_id,answer_message_id,document_id,chunk_id,version,
                                                chunk_digest,locator,dependency_type)
                VALUES(?,?,?,?,?,?,?,'generated')
                ON CONFLICT(tenant_id,answer_message_id,document_id,chunk_id,version) DO NOTHING
            """, (*identity, item.chunk_digest, item.locator))
            saved = connection.execute("""
                SELECT chunk_digest,locator,dependency_type FROM answer_dependencies
                WHERE tenant_id=? AND answer_message_id=? AND document_id=? AND chunk_id=? AND version=?
            """, identity).fetchone()
            if tuple(saved) != (item.chunk_digest, item.locator, "generated"):
                raise ValueError("dependency_snapshot_conflict")
        status, reasons = "unknown", ["output_not_verified"]
        if citation_status == "verified":
            if not dependencies or not complete:
                reasons = ["dependency_snapshot_unavailable"]
            elif not _valid_knowledge(before) or not _valid_knowledge(after) or before["kb_id"] != after["kb_id"]:
                reasons = ["knowledge_snapshot_unavailable"]
            elif ((before["change_seq"], before["fingerprint"]) != (after["change_seq"], after["fingerprint"])
                  or any(before.get(key) != after.get(key) for key in ("protocol_version", "epoch", "ready"))):
                status, reasons = "pending_review", ["knowledge_changed_during_generation"]
            else:
                status, reasons = "fresh", []
        baseline = before["change_seq"] if _valid_knowledge(before) else None
        checked_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z") if status == "fresh" else None
        import cache_gate
        trusted = status == "fresh" and cache_gate.generation_protocol_trusted(before, after)
        # Never trust solely because fields/code version exist. Current runtime's
        # COMPLETE_WRITER_PROTOCOLS is empty, so production stays legacy here.
        connection.execute("""
            INSERT INTO answer_freshness(answer_message_id,tenant_id,status,reason_codes,checked_change_seq,checked_at,
                                         seq_source,seq_protocol_version,seq_epoch)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(answer_message_id) DO NOTHING
        """, (answer_id, TENANT_ID, status, json.dumps(reasons), baseline, checked_at,
              "generated_verified" if trusted else "legacy_unverified",
              before["protocol_version"] if trusted else None, before["epoch"] if trusted else None))
    except (sqlite3.Error, TypeError, ValueError, KeyError, IndexError):
        # EXCEPTION BOUNDARY: do not return unknown on persistence failure. No
        # caller cache SAVEPOINT/except may swallow this core transaction failure.
        raise GenerationPersistenceError(GenerationPersistenceError.error_code) from None


def record_failed_output(connection, answer_id):
    """Model/runtime failure only, with failed placeholder update in cleanup tx.

    MUST NOT be used to hide a publish/core persistence error after rollback.
    """
    _require_transaction(connection)
    try:
        connection.execute("""
            INSERT INTO answer_freshness(answer_message_id,tenant_id,status,reason_codes)
            SELECT id,?,'unknown','["generation_failed"]' FROM messages
            WHERE id=? AND role='assistant' AND status='failed'
            ON CONFLICT(answer_message_id) DO NOTHING
        """, (TENANT_ID, answer_id))
    except sqlite3.Error:
        raise GenerationPersistenceError(GenerationPersistenceError.error_code) from None


def _change_identity(*, kb_id, document_id, change_type, prev_version_hash,
                     new_version_hash, prev_version=None, new_version=None):
    if (change_type not in CHANGE_TYPES or not isinstance(kb_id, str) or not kb_id.strip()
            or not isinstance(document_id, str) or not document_id.strip()
            or any(not isinstance(value, str) or not value.strip()
                   for value in (prev_version_hash, new_version_hash))):
        raise ValueError("Invalid change identity")
    for value in (prev_version, new_version):
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError("Invalid content version")
    return (document_id, change_type, prev_version_hash, new_version_hash), (TENANT_ID, kb_id, prev_version, new_version)


def record_changes(connection, events):
    """Submit the full event list once per caller-owned BEGIN IMMEDIATE.

    New events share one sequence per affected KB. Results follow input order,
    including duplicates. On error the caller must roll back its whole business
    transaction. Do not loop over the single-event wrapper for a batch.
    """
    _require_transaction(connection)
    requested = {}
    keys = []
    for event in events:
        key, scope = _change_identity(**event)
        if key in requested and requested[key] != scope:
            raise ValueError("Change identity conflicts with existing scope or versions")
        requested[key] = scope
        keys.append(key)

    results = {}
    for key, scope in requested.items():
        existing = connection.execute("""
            SELECT * FROM knowledge_changes WHERE document_id=? AND change_type=?
            AND prev_version_hash=? AND new_version_hash=?
        """, key).fetchone()
        if existing is not None:
            if tuple(existing[field] for field in ("tenant_id", "kb_id", "prev_version", "new_version")) != scope:
                raise ValueError("Change identity conflicts with existing scope or versions")
            results[key] = dict(existing)

    sequences = {}
    for key, (tenant_id, kb_id, prev_version, new_version) in requested.items():
        if key in results:
            continue
        if kb_id not in sequences:
            sequences[kb_id] = next_change_seq(connection, kb_id)
        event_id = uuid4().hex
        status = "recorded_only" if key[1] == "document_added" else "pending_analysis"
        connection.execute("""
            INSERT INTO knowledge_changes(id,tenant_id,kb_id,document_id,change_type,prev_version_hash,
                                          new_version_hash,prev_version,new_version,change_seq,status)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """, (event_id, tenant_id, kb_id, *key, prev_version, new_version, sequences[kb_id], status))
        results[key] = dict(connection.execute("SELECT * FROM knowledge_changes WHERE id=?", (event_id,)).fetchone())
    return [results[key].copy() for key in keys]


def record_change(connection, *, kb_id, document_id, change_type, prev_version_hash,
                  new_version_hash, prev_version=None, new_version=None):
    """Compatible single-event entry point. Use record_changes for multi-event writes."""
    return record_changes(connection, [dict(
        kb_id=kb_id, document_id=document_id, change_type=change_type,
        prev_version_hash=prev_version_hash, new_version_hash=new_version_hash,
        prev_version=prev_version, new_version=new_version,
    )])[0]


def start_progress(connection, job_name, rule_version):
    """Create/resume a bounded backfill checkpoint; does not scan or embed messages."""
    _require_transaction(connection)
    if not job_name.strip() or not rule_version.strip():
        raise ValueError("Backfill identity required")
    connection.execute("""
        INSERT INTO freshness_migration_progress(job_name,rule_version,upper_message_id)
        VALUES(?,?,(SELECT coalesce(max(id),0) FROM messages))
        ON CONFLICT(job_name,rule_version) DO NOTHING
    """, (job_name, rule_version))
    return dict(connection.execute("""
        SELECT * FROM freshness_migration_progress WHERE job_name=? AND rule_version=?
    """, (job_name, rule_version)).fetchone())


def advance_progress(connection, job_name, rule_version, *, expected_cursor, last_message_id,
                     scanned_count, written_count, completed=False):
    """CAS checkpoint; dependency writes must precede this in the SAME batch transaction."""
    _require_transaction(connection)
    values = (expected_cursor, last_message_id, scanned_count, written_count)
    if (any(type(value) is not int or value < 0 for value in values)
            or last_message_id < expected_cursor
            or (last_message_id == expected_cursor and (scanned_count or written_count))):
        raise ValueError("Invalid backfill checkpoint")
    result = connection.execute("""
        UPDATE freshness_migration_progress
        SET last_message_id=?,scanned_count=scanned_count+?,written_count=written_count+?,status=?,
            error_code=NULL,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE job_name=? AND rule_version=? AND last_message_id=? AND status!='completed'
          AND upper_message_id>=? AND (?=0 OR upper_message_id=?)
    """, (last_message_id, scanned_count, written_count, "completed" if completed else "running",
          job_name, rule_version, expected_cursor, last_message_id, int(completed), last_message_id))
    if result.rowcount != 1:
        raise ValueError("Backfill progress changed or checkpoint out of bounds")

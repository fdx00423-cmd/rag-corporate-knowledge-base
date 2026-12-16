"""Admission, deletion intent, and publication for managed indexing.
Build and verify vectors outside SQLite's write transaction.
Admission and publication individually belong to caller-owned BEGIN IMMEDIATE.
"""

import hashlib
import json
from dataclasses import dataclass

import freshness
import index_tasks
import rag
from vector_store import VectorStore


class IndexRejected(ValueError):
    """Fixed error codes only. Rejections do not mutate task state."""


def _event(connection, task, change_type, previous, new, previous_version, new_version):
    return freshness.record_changes(connection, [dict(
        kb_id=task["kb_id"], document_id=task["document_id"], change_type=change_type,
        prev_version_hash=previous, new_version_hash=new, prev_version=previous_version,
        new_version=new_version,
    )])[0]


def _queue_document(connection, kb_id, document_id):
    connection.execute("""
        UPDATE documents SET status='queued',source_indexed=0,error=NULL,chunk_count=0 WHERE id=? AND kb_id=?
    """, (document_id, kb_id))


def retry_failed(connection, *, kb_id, document_id):
    """Reserve a new task for a hidden failed source in the caller's write transaction."""
    index_tasks.reserve(connection, kb_id=kb_id, document_id=document_id, hash_rule_version=2)
    _queue_document(connection, kb_id, document_id)


def enqueue(connection, *, kb_id, document_id, purpose):
    """Reserve a task and freeze its input in the admission transaction.

    Upload callers insert the new document in the same transaction. A ready
    rebuild records its withdrawal. An already hidden document stays hidden
    without a new sequence. The eventual successful publication is separate.
    """
    freshness._require_transaction(connection)
    if purpose == "delete":
        return _enqueue_delete(connection, kb_id, document_id)
    if purpose not in ("upload", "rebuild", "legacy_takeover"):
        raise IndexRejected("invalid_index_purpose")
    previous = connection.execute("""
        SELECT status,source_indexed,current_task_generation,index_generation,version
        FROM documents WHERE id=? AND kb_id=?
    """, (document_id, kb_id)).fetchone()
    if previous is None or previous["status"] == "deleting":
        raise IndexRejected("index_source_unavailable")
    if purpose == "upload" and (
            previous["status"] != "queued" or previous["source_indexed"]
            or previous["current_task_generation"] != 0 or previous["index_generation"] is not None
            or previous["version"] != 1):
        raise IndexRejected("invalid_upload_index_state")
    task = index_tasks.reserve(connection, kb_id=kb_id, document_id=document_id, hash_rule_version=2,
                               origin="legacy_takeover" if purpose == "legacy_takeover" else "managed")
    _queue_document(connection, kb_id, document_id)
    if purpose == "upload" or (previous["status"] == "ready" and previous["source_indexed"]):
        version = task["source_version"]
        queued_hash = freshness.version_hash(
            version, task["source_content_digest"], task["source_classification"], task["anchor_change_revision"],
            hash_rule_version=2, index_generation=task["previous_index_generation"])
        if purpose == "upload":
            _event(connection, task, "document_added", freshness.ABSENT_VERSION_HASH, queued_hash, None, version)
        else:
            _event(connection, task, "reindexed", task["prev_version_hash"], queued_hash, version, version)
    return task


def _enqueue_delete(connection, kb_id, document_id):
    """Use a durable tombstone as the worker's deletion queue.

    Access is withdrawn now. The worker cleans up after any in-flight
    vector preparation on the same worker thread.
    """
    source = connection.execute("""
        SELECT status,version,content,classification,change_revision,index_generation
        FROM documents WHERE id=? AND kb_id=?
    """, (document_id, kb_id)).fetchone()
    if source is None:
        raise IndexRejected("index_source_unavailable")
    if source["status"] == "deleting":
        return None
    previous_hash = freshness.version_hash(
        source["version"], hashlib.sha256(source["content"]).hexdigest(), source["classification"],
        source["change_revision"], hash_rule_version=2, index_generation=source["index_generation"],
    )
    connection.execute("""
        UPDATE documents SET status='deleting',source_indexed=0,change_revision=change_revision+1
        WHERE id=? AND kb_id=?
    """, (document_id, kb_id))
    connection.execute("""
        UPDATE document_index_tasks SET state='superseded',error_code='document_deleted'
        WHERE document_id=? AND kb_id=? AND state IN ('queued','running')
    """, (document_id, kb_id))
    event = freshness.record_change(
        connection, kb_id=kb_id, document_id=document_id, change_type="document_deleted",
        prev_version_hash=previous_hash, new_version_hash=freshness.ABSENT_VERSION_HASH,
        prev_version=source["version"],
    )
    connection.execute("DELETE FROM semantic_cache_entries WHERE tenant_id=? AND kb_id=?",
                       (freshness.TENANT_ID, kb_id))
    connection.execute("""
        UPDATE answer_freshness SET status='invalid',reason_codes='["document_deleted"]',
            change_id=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE tenant_id=? AND answer_message_id IN (
            SELECT answer_message_id FROM answer_dependencies WHERE tenant_id=? AND document_id=?
        )
    """, (event["id"], freshness.TENANT_ID, freshness.TENANT_ID, document_id))
    return event


@dataclass(frozen=True)
class IndexSource:
    operation_id: str
    attempt_no: int
    task_generation: int
    revision: int
    document_id: str
    kb_id: str
    filename: str
    content: bytes
    content_digest: str
    source_url: str | None
    classification: str
    version: int
    hash_rule_version: int
    previous_hash: str
    published_hash: str


@dataclass(frozen=True)
class IndexChunk:
    chunk_id: str
    locator: str
    excerpt: str
    digest: str


@dataclass(frozen=True)
class PreparedIndex:
    source: IndexSource
    chunks: tuple[IndexChunk, ...]
    backends: tuple[str, ...] = ('qdrant',)


def _current_attempt(connection, operation_id, attempt_no, *, accept_published):
    if (not isinstance(operation_id, str) or not operation_id or ":" in operation_id
            or type(attempt_no) is not int or not 1 <= attempt_no <= 3):
        raise IndexRejected("invalid_index_attempt")
    row = connection.execute("""
        SELECT t.*,d.content,d.version,d.classification,d.filename,d.source_url AS live_url,
            d.current_task_generation,d.change_revision,d.index_generation,d.status AS document_status,
            d.published_index_attempt_no,d.source_indexed,d.chunk_count,
            a.state AS attempt_state,a.lease_until,a.cleanup_lease,unixepoch() AS now,
            (SELECT max(x.attempt_no) FROM document_index_attempts x WHERE x.operation_id=t.operation_id) AS latest_attempt
        FROM document_index_tasks t
        JOIN document_index_attempts a ON a.operation_id=t.operation_id AND a.attempt_no=?
        JOIN documents d ON d.id=t.document_id AND d.kb_id=t.kb_id
        JOIN knowledge_bases k ON k.id=t.kb_id AND k.tenant_id=t.tenant_id AND k.deleting=0
        WHERE t.operation_id=? AND t.tenant_id='local'
    """, (attempt_no, operation_id)).fetchone()
    if (row is None or row["current_task_generation"] != row["task_generation"]
            or row["change_revision"] != row["anchor_change_revision"] or row["latest_attempt"] != attempt_no):
        raise IndexRejected("stale_index_attempt")
    published = (accept_published and row["state"] == "published" and row["attempt_state"] == "published"
                 and row["index_generation"] == operation_id and row["published_index_attempt_no"] == attempt_no
                 and row["published_attempt_no"] == attempt_no
                 and row["document_status"] == "ready" and row["source_indexed"])
    if not published and (row["state"] != "running" or row["attempt_state"] not in ("preparing", "prepared")
                          or row["document_status"] not in ("queued", "indexing") or row["source_indexed"]
                          or row["index_generation"] != row["previous_index_generation"]
                          or row["cleanup_lease"] is not None or row["lease_until"] is None
                          or row["lease_until"] <= row["now"]):
        raise IndexRejected("index_attempt_not_publishable")
    return row, published


def _snapshot(row, operation_id, attempt_no):
    content = row["content"]
    if (not isinstance(content, bytes) or hashlib.sha256(content).hexdigest() != row["source_content_digest"]
            or (row["version"], row["classification"], row["filename"], row["live_url"]) !=
            (row["source_version"], row["source_classification"], row["source_filename"], row["source_url"])):
        raise IndexRejected("index_source_changed")
    rule = row["hash_rule_version"]
    if rule not in (1, 2):
        raise IndexRejected("unsupported_hash_rule")
    identity = row["version"], row["source_content_digest"], row["classification"]
    revision = row["anchor_change_revision"]
    previous = freshness.version_hash(*identity, revision - 1, hash_rule_version=rule,
                                      index_generation=row["previous_index_generation"] if rule == 2 else None)
    after = freshness.version_hash(*identity, revision, hash_rule_version=rule,
                                   index_generation=operation_id if rule == 2 else None)
    if (previous, after) != (row["prev_version_hash"], row["new_version_hash"]):
        raise IndexRejected("index_frozen_hash_mismatch")
    return IndexSource(operation_id, attempt_no, row["task_generation"], revision, row["document_id"], row["kb_id"],
                       row["filename"], content, row["source_content_digest"], row["source_url"],
                       row["classification"], row["version"], rule, previous, after)


def load_source(connection, operation_id, attempt_no):
    """Read the current claimed attempt. Claiming and renewing arrive in b-2."""
    row, _ = _current_attempt(connection, operation_id, attempt_no, accept_published=False)
    return _snapshot(row, operation_id, attempt_no)


def _vectors(source, chunks):
    ids, texts, metadata = [], [], []
    for chunk in chunks:
        reference = rag.VectorReference(chunk.chunk_id, source.document_id, source.kb_id, source.version,
                                        source.operation_id, source.attempt_no)
        ids.append(reference.physical_id)
        texts.append(chunk.excerpt)
        metadata.append({
            **json.loads(chunk.locator), **rag.entity_metadata(source.kb_id, chunk.excerpt), "format": "v2", "operation_id": source.operation_id,
            "attempt_no": source.attempt_no, "chunk_id": chunk.chunk_id,
            "document_id": source.document_id, "kb_id": source.kb_id, "version": source.version,
            "classification": source.classification, "filename": source.filename,
            "source_url": source.source_url or "", "locator": chunk.locator, "digest": chunk.digest,
        })
    return ids, texts, metadata


def prepare_vectors(source, *, store: VectorStore, embed_documents):
    """Prepare exact attempt IDs and verify read-back before returning a receipt.

    This function runs outside a SQLite write transaction. A partial write
    remains private to this attempt, without a published SQLite pointer.
    """
    parts = rag.document_parts(dict(id=source.document_id, version=source.version,
                                    filename=source.filename, content=source.content))
    chunks = tuple(IndexChunk(*part[:4]) for part in parts)
    ids, texts, metadata = _vectors(source, chunks)
    if len(set(ids)) != len(ids):
        raise IndexRejected("duplicate_index_chunk")
    for offset in range(0, len(ids), 32):
        batch = slice(offset, offset + 32)
        embeddings = embed_documents(texts[batch])
        if len(embeddings) != len(texts[batch]):
            raise IndexRejected("index_embedding_count_mismatch")
        store.upsert(ids=ids[batch], documents=texts[batch], vectors=embeddings, payloads=metadata[batch])
    observed = store.get_by_ids(ids)
    expected = dict(zip(ids, zip(texts, metadata)))
    found = dict(zip(observed["ids"], zip(observed["documents"], observed["metadatas"])))
    if len(observed["ids"]) != len(ids) or found != expected:
        raise IndexRejected("index_vector_readback_mismatch")
    return PreparedIndex(source, chunks, tuple(store.retirement_targets()))


def publish(connection, prepared):
    """Publish a verified receipt atomically in the caller's short transaction.

    Any error must roll back the caller's transaction. This function does not
    call vector storage or handle failed-attempt cleanup.
    """
    freshness._require_transaction(connection)
    source = prepared.source
    row, published = _current_attempt(connection, source.operation_id, source.attempt_no, accept_published=True)
    if _snapshot(row, source.operation_id, source.attempt_no) != source:
        raise IndexRejected("index_source_changed")
    existing_event = connection.execute("""
        SELECT id,change_seq FROM knowledge_changes WHERE document_id=? AND change_type='reindexed'
          AND prev_version_hash=? AND new_version_hash=?
    """, (source.document_id, source.previous_hash, source.published_hash)).fetchone()
    if published:
        if existing_event is None:
            raise IndexRejected("published_index_event_missing")
        _retirement_job(connection,prepared)
        return {"event_id": existing_event["id"], "change_seq": existing_event["change_seq"],
                "chunk_count": row["chunk_count"], "replayed": True}
    if existing_event is not None:
        raise IndexRejected("legacy_identity_ambiguous" if source.hash_rule_version == 1 else "index_event_identity_conflict")
    if not 1 <= len(prepared.chunks) <= 1200:
        raise IndexRejected("invalid_index_chunk_count")
    connection.execute("DELETE FROM document_chunks WHERE document_id=?", (source.document_id,))
    connection.executemany("""
        INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest,indexed_at)
        VALUES(?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    """, [(chunk.chunk_id, source.document_id, source.version, chunk.locator, chunk.excerpt, chunk.digest)
          for chunk in prepared.chunks])
    import ontology_store
    ontology_store.publish(connection, source.kb_id, source.document_id, source.version,
                           ((chunk.chunk_id, chunk.excerpt, chunk.digest) for chunk in prepared.chunks))
    connection.execute("""
        UPDATE document_index_attempts SET state='published',lease_until=NULL,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE operation_id=? AND attempt_no=?
    """, (source.operation_id, source.attempt_no))
    connection.execute("""
        UPDATE document_index_tasks SET state='published',published_attempt_no=? WHERE operation_id=?
    """, (source.attempt_no, source.operation_id))
    connection.execute("""
        UPDATE documents SET status='ready',source_indexed=1,index_generation=?,published_index_attempt_no=?,
            error=NULL,chunk_count=? WHERE id=?
    """, (source.operation_id, source.attempt_no, len(prepared.chunks), source.document_id))
    if row["published_index_attempt_no"] is not None:
        connection.execute("""
            UPDATE document_index_attempts SET state='retired',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE operation_id=? AND attempt_no=? AND state='published'
        """, (row["index_generation"], row["published_index_attempt_no"]))
    from gap_jobs import record_policy_publication
    record_policy_publication(connection, source.document_id, source.filename, source.version,
                              (chunk.excerpt for chunk in prepared.chunks))
    event = _event(connection, row, "reindexed", source.previous_hash, source.published_hash,
                   source.version, source.version)
    _retirement_job(connection,prepared)
    return {"event_id": event["id"], "change_seq": event["change_seq"],
            "chunk_count": len(prepared.chunks), "replayed": False}


def _retirement_job(connection, prepared):
    import vector_retirement
    source = prepared.source
    return vector_retirement.enqueue(connection,document_id=source.document_id,kb_id=source.kb_id,
        backends=prepared.backends,operation_id=source.operation_id,attempt_no=source.attempt_no)

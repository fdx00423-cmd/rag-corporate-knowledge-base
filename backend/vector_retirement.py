"""Transactional retirement outbox and one backend-independent cleanup algorithm.

Publication commits its pointer and job together. Cleanup runs afterwards under
the shared vector lock and a fresh SQL write guard. It never rolls publication
back. A job's failure row uses the same ID in vector_sync_failures (delete).
Replay always re-reads the live SQL pointer, never a stale saved keep-list.
"""
import json
import logging
from uuid import NAMESPACE_URL, uuid4, uuid5

import db
import freshness

DDL = """CREATE TABLE IF NOT EXISTS vector_retirement_jobs (
    id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
    document_id TEXT NOT NULL, kb_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('retire','discard')),
    operation_id TEXT, attempt_no INTEGER,
    backends TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    finished_at TEXT
)"""
log=logging.getLogger(__name__)


def init_schema(connection):
    connection.execute(DDL)
    connection.execute('CREATE INDEX IF NOT EXISTS vector_retirement_pending ON vector_retirement_jobs(finished_at,created_at,id)')


def require_schema(connection):
    fields = {row[1] for row in connection.execute('PRAGMA table_info(vector_retirement_jobs)')}
    if not {'id','request_key','document_id','kb_id','kind','operation_id','attempt_no','backends','finished_at','retry_count','error','created_at'} <= fields:
        raise ValueError('vector_retirement_migration_required: run backend/migrate_vector_retirement.py')


def publication_job_id(operation, attempt):
    return uuid5(NAMESPACE_URL, f'vector-retirement:publish:{operation}:{attempt}').hex


def enqueue(connection, *, document_id, kb_id, backends, kind='retire', operation_id=None, attempt_no=None, key=None):
    freshness._require_transaction(connection)
    names = sorted(set(backends))
    if names != ['qdrant']:
        raise ValueError('invalid_retirement_backends')
    key = key or ('publish:' + str(operation_id) + ':' + str(attempt_no) if operation_id else 'manual:' + uuid4().hex)
    identity = publication_job_id(operation_id, attempt_no) if key.startswith('publish:') else uuid5(NAMESPACE_URL, 'vector-retirement:' + key).hex
    connection.execute('''INSERT INTO vector_retirement_jobs
        (id,request_key,document_id,kb_id,kind,operation_id,attempt_no,backends)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING''',
        (identity,key,document_id,kb_id,kind,operation_id,attempt_no,json.dumps(names)))
    return identity


def current_manifest(connection, document_id, kb_id):
    import rag
    import citations
    row = connection.execute('SELECT d.*,' + citations.PUBLICATION_FIELDS +
        ' FROM documents d ' + citations.PUBLICATION_JOINS + ' WHERE d.id=? AND d.kb_id=?', (document_id,kb_id)).fetchone()
    if row is None:
        return None
    if row['status'] != 'ready' or not row['source_indexed']:
        raise ValueError('retirement_source_not_ready')
    if citations.publication_reason(row):
        raise ValueError('retirement_publication_not_valid')
    chunks = connection.execute('SELECT chunk_id,excerpt,digest FROM document_chunks WHERE document_id=? AND version=?',
                                (document_id,row['version'])).fetchall()
    if not chunks:
        raise ValueError('retirement_current_chunks_missing')
    manifest = {}
    for chunk in chunks:
        reference = rag.VectorReference(chunk['chunk_id'],document_id,kb_id,row['version'],
            row['index_generation'] if row['published_index_attempt_no'] is not None else None,row['published_index_attempt_no'])
        manifest[reference.physical_id] = dict(reference=reference,excerpt=chunk['excerpt'],digest=chunk['digest'])
    return manifest


def verify_current(store, manifest, *, repair_index=False):
    import sources
    points = store.get_chunks(list(manifest))
    for identity, expected in manifest.items():
        value = points.get(identity)
        reference = expected['reference']
        if value is None:
            raise ValueError('retirement_current_vector_missing: ' + identity)
        text,metadata = value
        matches = reference.matches(identity,metadata) if metadata is not None or reference.operation_id else True
        if (not matches or text != expected['excerpt'] or sources.digest(text) != expected['digest']):
            raise ValueError('retirement_current_vector_mismatch: ' + identity)
    try:
        store.verify_points(list(manifest))
    except ValueError as error:
        if not repair_index or not str(error).startswith('current_vector_unindexed'):
            raise
        log.warning('reason=current_vector_index_refresh points=%d',len(manifest))
        store.refresh_points(list(manifest))
        # Exactly one refresh attempt. A repeated failure remains durable;
        # neither a larger query window nor a missing-ID fallback is allowed.
        store.verify_points(list(manifest))


def default_stores(names):
    from vector_store import QdrantVectorStore

    if names != ['qdrant']:
        raise ValueError('unsupported_retirement_backend')
    return {'qdrant': QdrantVectorStore(None)}


def _record_failure(connection, job, error):
    import vector_sync
    reason = 'vector_retirement: ' + vector_sync.failure_reason(error)
    connection.execute('''INSERT INTO vector_sync_failures(id,operation,document_id,kb_id,reason)
        VALUES(?,'delete',?,?,?) ON CONFLICT(id) DO UPDATE SET reason=excluded.reason,synced_at=NULL,retry_count=retry_count+1''',
        (job['id'],job['document_id'],job['kb_id'],reason))
    connection.execute('UPDATE vector_retirement_jobs SET error=? WHERE id=?',(reason,job['id']))


def run_job(identity, stores=None):
    import vector_sync
    # Take the vector lock before the SQL write guard. SQL guard prevents a
    # concurrent admission/publication from changing the keep-set during delete.
    with vector_sync.mutation_lock(), db.connect() as connection, freshness.write_transaction(connection):
        require_schema(connection)
        row = connection.execute('SELECT * FROM vector_retirement_jobs WHERE id=?',(identity,)).fetchone()
        if row is None or row['finished_at'] is not None:
            return dict(id=identity,ok=True,skipped=True,deleted={})
        job = dict(row)
        result = dict(id=identity,ok=False,skipped=False,deleted={})
        connection.execute('UPDATE vector_retirement_jobs SET retry_count=retry_count+1 WHERE id=?',(identity,))
        try:
            names = json.loads(job['backends'])
            targets = default_stores(names) if stores is None else {name:stores[name] for name in names}
            if job['kind'] == 'discard':
                current = connection.execute('SELECT index_generation,published_index_attempt_no FROM documents WHERE id=? AND kb_id=?',
                    (job['document_id'],job['kb_id'])).fetchone()
                if current and (current['index_generation'],current['published_index_attempt_no']) == (job['operation_id'],job['attempt_no']):
                    raise ValueError('cannot_discard_published_attempt')
                prefix = f"{job['operation_id']}:{job['attempt_no']}:"
                plans = {name:[point['physical_id'] for point in store.list_points(job['document_id'],job['kb_id'])
                               if point['physical_id'].startswith(prefix)] for name,store in targets.items()}
            else:
                manifest = current_manifest(connection,job['document_id'],job['kb_id'])
                if manifest is None:
                    plans = {name:[point['physical_id'] for point in store.list_points(job['document_id'],job['kb_id'])]
                             for name,store in targets.items()}
                else:
                    # Verify the current publication before deleting stale points.
                    for store in targets.values():
                        verify_current(store,manifest,repair_index=True)
                    plans = {name:[point['physical_id'] for point in store.list_points(job['document_id'],job['kb_id'])
                                   if point['physical_id'] not in manifest] for name,store in targets.items()}
            for name,store in targets.items():
                store.delete_points(plans[name])
                result['deleted'][name] = len(plans[name])
            if job['kind'] == 'retire' and manifest is not None:
                for store in targets.values():
                    verify_current(store,manifest,repair_index=True)
        except Exception as error:
            _record_failure(connection,job,error)
            result['error'] = vector_sync.failure_reason(error)
        else:
            # A different pending job may target additional backends. Completing
            # this job cannot acknowledge storage operations it never performed.
            connection.execute("UPDATE vector_retirement_jobs SET finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),error=NULL WHERE id=?",(identity,))
            connection.execute("UPDATE vector_sync_failures SET synced_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),retry_count=retry_count+1 WHERE id=? AND synced_at IS NULL",(identity,))
            if job['kind'] == 'discard':
                connection.execute("UPDATE document_index_attempts SET state='cleaned',lease_until=NULL WHERE operation_id=? AND attempt_no=? AND state='cleanup_pending'",(job['operation_id'],job['attempt_no']))
            else:
                connection.execute('''UPDATE document_index_attempts SET state='cleaned',lease_until=NULL
                    WHERE state IN ('retired','cleanup_pending') AND operation_id IN (
                        SELECT operation_id FROM document_index_tasks WHERE document_id=? AND kb_id=?)''',
                    (job['document_id'],job['kb_id']))
            result['ok'] = True
        return result


def pending_jobs(connection):
    require_schema(connection)
    return [dict(row) for row in connection.execute('SELECT * FROM vector_retirement_jobs WHERE finished_at IS NULL ORDER BY created_at,id')]


def drain(stores=None, limit=100):
    with db.connect() as connection:
        jobs = pending_jobs(connection)[:limit]
    return [run_job(job['id'],stores) for job in jobs]


def probe(connection, stores):
    """Read-only exact manifest comparison, shared by cleanup planning/reporting."""
    documents = {row['id']:dict(row) for row in connection.execute('SELECT id,kb_id,filename,status FROM documents ORDER BY id')}
    manifests, blocked = {}, []
    for identity,row in documents.items():
        try:
            manifests[identity] = current_manifest(connection,identity,row['kb_id'])
        except Exception as error:
            blocked.append(dict(document_id=identity,reason=str(error)))
    owners = {physical_id:(identity,documents[identity]['kb_id']) for identity,manifest in manifests.items()
              for physical_id in manifest}
    sides, scopes = {}, {}
    for name,store in stores.items():
        records = store.list_points()
        stale, generations, grouped, unscoped = [], {}, {}, []
        for point in records:
            metadata = point['metadata'] or {}
            owner = owners.get(point['physical_id'])
            document = metadata.get('document_id') or (owner[0] if owner else None)
            kb = metadata.get('kb_id') or (owner[1] if owner else None)
            generation = str(metadata['operation_id']) + ':' + str(metadata.get('attempt_no')) if metadata.get('operation_id') else 'legacy'
            generations[generation] = generations.get(generation,0) + 1
            if not document or not kb:
                unscoped.append(point['physical_id'])
                continue
            manifest = manifests.get(document)
            if document in documents and manifest is None:
                continue
            current = manifest is not None and point['physical_id'] in manifest
            row = grouped.setdefault(document,dict(document_id=document,kb_id=kb,current_points=0,stale_points=0,generations={}))
            row['current_points' if current else 'stale_points'] += 1
            row['generations'][generation] = row['generations'].get(generation,0) + 1
            if not current:
                stale.append(point['physical_id'])
                scopes[document,kb] = None
        sides[name] = dict(total_points=len(records),stale_points=len(stale),stale_ids=stale,generations=generations,
                           documents=list(grouped.values()),unscoped_ids=unscoped)
    return dict(document_count=len(documents),current_effective_chunks=sum(len(manifest) for manifest in manifests.values()),
        backends=sides,blocked_documents=blocked,scopes=[dict(document_id=identity,kb_id=kb) for identity,kb in sorted(scopes)],
        manifests=manifests)

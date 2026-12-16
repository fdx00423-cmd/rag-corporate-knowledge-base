"""Re-embed committed SQL chunks into a new, empty Qdrant instance."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import db
import index_runtime
import rag
import sources
import vector_integrity
import vector_sync
from soak_integrity import qdrant_self_check
from vector_sql import readonly_sql
from vector_store import QdrantVectorStore
import qdrant_connection


def sql_plan(connection):
    if connection.execute("SELECT 1 FROM documents WHERE status IN ('queued','indexing','deleting') LIMIT 1").fetchone():
        raise ValueError('source_document_queue_not_drained')
    rows = connection.execute('''
        SELECT d.id,d.kb_id,d.filename,d.classification,d.source_url,d.version,
               d.index_generation,d.published_index_attempt_no,c.chunk_id,c.locator,c.excerpt,c.digest
        FROM documents d LEFT JOIN document_chunks c ON c.document_id=d.id AND c.version=d.version
        WHERE d.status='ready' AND d.source_indexed=1 ORDER BY d.id,c.chunk_id
    ''')
    plan = []
    for document, kb, filename, classification, source_url, version, generation, attempt, chunk, locator, excerpt, digest in rows:
        if not chunk or sources.digest(excerpt) != digest:
            raise ValueError('invalid_source_chunk: ' + document)
        reference = rag.VectorReference(chunk, document, kb, version, generation if attempt is not None else None, attempt)
        payload = {**json.loads(locator), **rag.entity_metadata(kb, excerpt), 'chunk_id':chunk, 'document_id':document, 'kb_id':kb, 'filename':filename,
                   'classification':classification, 'source_url':source_url or '', 'version':version, 'locator':locator,
                   'digest':digest}
        if attempt is not None:
            payload.update(format='v2', operation_id=generation, attempt_no=attempt)
        plan.append((reference.physical_id, excerpt, payload))
    if len({identity for identity, _, _ in plan}) != len(plan):
        raise ValueError('duplicate_source_vector_identity')
    return plan


@contextmanager
def target_env(url):
    previous = {key: os.environ.get(key) for key in ('QDRANT_URL','QDRANT_API_KEY')}
    os.environ.update(QDRANT_URL=url, QDRANT_API_KEY=os.getenv('QDRANT_RECOVERY_API_KEY', ''))
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def run(*, apply, target):
    if not apply:
        with readonly_sql() as connection:
            if not db.mysql_enabled():
                connection.execute('BEGIN')
            plan = sql_plan(connection)
        return dict(ok=True, dry_run=True, planned_points=len(plan),
                    documents=len({payload['document_id'] for _, _, payload in plan}))

    parsed = urlsplit(target or '')
    if (parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or target.rstrip('/') == os.getenv('QDRANT_URL','').rstrip('/')):
        raise ValueError('explicit_isolated_qdrant_url_required')
    # Keep the application writer stopped for the entire cross-store operation.
    with index_runtime.worker_lock(), vector_sync.mutation_lock(), readonly_sql() as connection:
        if not db.mysql_enabled():
            connection.execute('BEGIN')
        plan = sql_plan(connection)
        with target_env(target):
            with qdrant_connection.client(timeout=30) as client:
                if client.get_collections().collections:
                    raise ValueError('recovery_qdrant_must_be_empty')
            embedder = rag.embeddings()
            store = QdrantVectorStore(lambda: len(embedder.embed_query('embedding dimension probe')))
            store.ensure_ready()
            for offset in range(0,len(plan),32):
                ids, excerpts, payloads = zip(*plan[offset:offset+32])
                vectors = embedder.embed_documents(list(excerpts))
                if len(vectors) != len(ids):
                    raise ValueError('recovery_embedding_count_mismatch')
                store.upsert(ids, vectors, excerpts, payloads)
            docs, points, fingerprint = vector_integrity.verify_sql_snapshot(connection)
            integrity = qdrant_self_check()
            if not (integrity['ok'] and integrity['coverage_complete'] and integrity['checked_points'] == points):
                raise ValueError('recovery_qdrant_self_check_failed')
    return dict(ok=True, dry_run=False, documents=docs, verified_points=points, payload_sha256=fingerprint,
                qdrant_self_check=integrity)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--target-url')
    args = parser.parse_args()
    try:
        print(json.dumps(run(apply=args.apply, target=args.target_url), ensure_ascii=False))
    except Exception as error:
        print(json.dumps({'ok':False,'error':type(error).__name__, 'reason':str(error)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)

"""Verify the live Qdrant payloads against an immutable SQL read snapshot."""
import hashlib
import json

from vector_store import QdrantVectorStore


def verify_sql_snapshot(connection):
    from rag import VectorReference

    chunks = connection.execute("""
        SELECT d.id,d.kb_id,d.version,d.index_generation,d.published_index_attempt_no,
               c.chunk_id,c.excerpt,c.digest
        FROM documents d
        LEFT JOIN document_chunks c ON c.document_id=d.id AND c.version=d.version
        WHERE d.status='ready' AND d.source_indexed=1
    """)
    expected, documents = {}, set()
    for document, kb, version, generation, attempt, chunk, excerpt, digest in chunks:
        if not chunk:
            raise ValueError('ready_document_missing_chunks')
        reference = VectorReference(chunk, document, kb, version,
                                    generation if attempt is not None else None, attempt)
        expected[reference.physical_id] = (reference, excerpt, digest)
        documents.add(document)

    records = QdrantVectorStore(None).list_points()
    if len(records) != len(expected):
        raise ValueError('sqlite_qdrant_snapshot_count_mismatch')
    seen = {}
    for point in records:
        identity = point['physical_id']
        if identity not in expected or identity in seen:
            raise ValueError('sqlite_qdrant_snapshot_identity_mismatch')
        reference, excerpt, digest = expected[identity]
        payload = point['metadata']
        if (not reference.matches(identity, payload) or payload.get('chunk_id') != reference.chunk_id
                or payload.get('digest') != digest or point['excerpt'] != excerpt):
            raise ValueError('sqlite_qdrant_snapshot_payload_mismatch: ' + identity)
        seen[identity] = payload
    fingerprint = hashlib.sha256(json.dumps(seen, sort_keys=True, ensure_ascii=False,
                                            separators=(',', ':')).encode()).hexdigest()
    return len(documents), len(records), fingerprint

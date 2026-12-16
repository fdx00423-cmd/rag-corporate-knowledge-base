"""Storage doubles for tests focused on SQL, authorization and publication."""
from collections import defaultdict
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import db
import rag
from vector_store import MAX_QUERY_IDS


class SqlVectorFixture:
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(db, 'DATA', self.root))
        self.enterContext(patch.dict(os.environ, {'KB_SQL_BACKEND': 'sqlite', 'VECTOR_BACKEND': 'qdrant',
                                                 'VECTOR_WRITE_MODE': 'backend'}))
        db.init()
        with db.connect() as connection:
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','test','')")
            connection.execute("INSERT INTO documents(id,kb_id,filename,content) VALUES('doc','kb','test.txt',?)",
                               ('保存凭证三十天。'.encode(),))

    def failures(self):
        with db.connect() as connection:
            return [dict(row) for row in connection.execute('SELECT * FROM vector_sync_failures ORDER BY created_at,id')]


class FixtureStore:
    def __init__(self, fixture, references=()):
        self.fixture = fixture
        self.references = references

    def ensure_ready(self):
        pass

    def retirement_targets(self):
        return {'qdrant': self}

    def upsert(self, ids, vectors, documents, payloads):
        self.fixture.upsert(ids=ids, embeddings=vectors, documents=documents, metadatas=payloads)

    def get_by_ids(self, ids):
        return self.fixture.get(ids=ids, include=['documents', 'metadatas'])

    def get_chunks(self, ids):
        keys = list(dict.fromkeys(ids))
        if not keys:
            return {}
        data = self.get_by_ids(keys)
        metadata = data.get('metadatas')
        return {key: (data['documents'][index], None if metadata is None else metadata[index])
                for index, key in enumerate(data['ids'])}

    def list_points(self, document_id=None, kb_id=None):
        return [dict(physical_id=key, excerpt=text, metadata=metadata)
                for key, (text, metadata, _) in self.fixture.records.items()
                if (document_id is None or metadata['document_id'] == document_id)
                and (kb_id is None or metadata['kb_id'] == kb_id)]

    def delete_by_document(self, document_id, kb_id=None):
        self.fixture.delete(where={'document_id': document_id}) if kb_id is None else self.delete_points(
            [row['physical_id'] for row in self.list_points(document_id, kb_id)])

    def delete_by_kb(self, kb_id):
        keys = [row['physical_id'] for row in self.list_points(kb_id=kb_id)]
        self.delete_points(keys)
        return len(keys)

    def delete_points(self, ids):
        for identity in ids:
            self.fixture.records.pop(identity, None)

    def verify_points(self, ids):
        if any(identity not in self.fixture.records for identity in ids):
            raise ValueError('current_vector_missing')

    def refresh_points(self, ids):
        self.verify_points(ids)

    def search(self, vector, document_ids, limit, include_filtered):
        references = defaultdict(list)
        allowed = set(document_ids)
        for reference in self.references:
            if reference.document_id in allowed:
                references[reference.physical_id].append(reference)
                if len(references) > MAX_QUERY_IDS:
                    rag.log.warning('reason=index_query_id_limit count=%d limit=%d', len(references), MAX_QUERY_IDS)
                    return []
        if not references:
            return []
        result = self.fixture.query(query_embeddings=[vector], ids=list(references), n_results=2 * limit,
            where={'document_id': {'$in': document_ids}}, include=['documents', 'metadatas', 'distances'])
        hits = [dict(chunk_id=identity, excerpt=text, metadata=metadata, distance=distance)
                for identity, text, metadata, distance in zip(result['ids'][0], result['documents'][0],
                    result['metadatas'][0], result['distances'][0])]
        threshold = float(os.getenv('RAG_MAX_DISTANCE', '0.75'))
        return [hit for hit in rag.merge_cohorts(hits, references, limit)
                if include_filtered or hit['distance'] <= threshold]

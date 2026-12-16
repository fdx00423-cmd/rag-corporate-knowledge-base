"""Identifier recall is a SQL-only contract, independent of vector backends."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import access
import citations
import db
import rag
import sources


class IdentifierSqlContractTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, 'DATA', Path(directory)))
        self.enterContext(patch.dict(os.environ, {'KB_SQL_BACKEND': 'sqlite'}))
        self.enterContext(patch.object(rag, 'vector_store', side_effect=AssertionError('SQL contract accessed vector store')))
        self.enterContext(patch.object(rag, 'embeddings', side_effect=AssertionError('SQL contract embedded text')))
        db.init()
        with db.connect() as sql:
            sql.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','test','')")
            for code, department in [('FIN-001', None), ('FIN-0010', None), ('DEV-002', '研发部')]:
                excerpt = code + ' exact policy original.'
                sql.execute("""INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,department)
                    VALUES(?,'kb','policy.txt',?,'ready',1,?)""", (code, excerpt.encode(), department))
                sql.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                    VALUES(?,?,1,'{}',?,?)""", (code, code, excerpt, sources.digest(excerpt)))

    def test_case_insensitive_identifier_matches_exact_token_not_longer_prefix(self):
        with db.connect() as sql:
            hits = citations.identifier_hits(sql, 'kb', access.Scope('user', '财务部'), '请解释 fin-001 制度', set(), .75)
        self.assertEqual([hit['chunk_id'] for hit in hits], ['FIN-001'])
        self.assertEqual(hits[0]['distance'], .75)
        self.assertEqual(hits[0]['retrieval_kind'], 'exact_identifier')

    def test_department_predicate_excludes_other_department_identifier(self):
        with db.connect() as sql:
            self.assertEqual(citations.identifier_hits(sql, 'kb', access.Scope('user', '财务部'), 'DEV-002', set(), .75), [])
            hits = citations.identifier_hits(sql, 'kb', access.Scope('user', '研发部'), 'DEV-002', set(), .75)
        self.assertEqual([hit['chunk_id'] for hit in hits], ['DEV-002'])

    def test_already_recalled_and_missing_identifier_are_not_fabricated(self):
        with db.connect() as sql:
            self.assertEqual(citations.identifier_hits(sql, 'kb', 'admin', 'FIN-001', {'FIN-001'}, .75), [])
            self.assertEqual(citations.identifier_hits(sql, 'kb', 'admin', 'MISSING-999', set(), .75), [])


if __name__ == '__main__':
    unittest.main()

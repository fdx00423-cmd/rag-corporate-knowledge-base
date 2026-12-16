import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from docx import Document

import access
import citations
import db
import freshness
import semantic_cache
import source_cache
import sources
import temporal_applicability
import temporal_evidence


def docx(text):
    stream = io.BytesIO()
    doc = Document()
    for paragraph in text.split('\n'):
        doc.add_paragraph(paragraph)
    doc.save(stream)
    return stream.getvalue()


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, 'DATA', Path(folder)))
        db.init()
        with db.connect() as sql:
            sql.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','测试','')")
            sql.executemany("INSERT INTO documents(id,kb_id,filename,content) VALUES(?,'kb',?,?)", (
                ('a','a.docx',docx('前置段\n目标正文和后缀\n末尾段')),('b','b.txt',b'Second document.')))

    def read(self, sql, role='admin'):
        return semantic_cache.knowledge_revision(sql,'kb'), freshness.capture_knowledge(sql,'kb',role)

    def test_exact_baseline_bytes_and_one_scan_per_snapshot(self):
        with db.connect() as sql:
            sql.execute('BEGIN')
            metadata = [tuple(r) for r in sql.execute("""SELECT d.id,d.filename,d.version,d.status,d.source_indexed,
                d.index_generation,d.classification,d.department,d.source_url,
                (SELECT max(indexed_at) FROM document_chunks c WHERE c.document_id=d.id)
                FROM documents d WHERE d.kb_id='kb' ORDER BY d.id""")]
            rows = [[r['id'],r['version'],hashlib.sha256(r['content']).hexdigest(),r['classification'],
                     r['source_indexed'],['null']] for r in sql.execute('SELECT * FROM documents ORDER BY id')]
            expected = lambda value: hashlib.sha256(json.dumps(value,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
            with patch.object(semantic_cache,'_read_knowledge_revision',wraps=semantic_cache._read_knowledge_revision) as reads, \
                 patch.object(freshness,'_read_fingerprint',wraps=freshness._read_fingerprint) as fingerprints:
                for _ in range(3):
                    namespace, snapshot = self.read(sql)
                    self.assertEqual(namespace,expected(metadata))
                    self.assertEqual(snapshot['fingerprint'],expected(rows))
                self.assertEqual(reads.call_count,1)
                self.assertEqual(fingerprints.call_count,1)

    def test_edit_and_department_invalidate_old_cache_entries(self):
        listed = {'version':"version=2,content=X'616263'", 'department':"department='财务部'"}
        for label, update in listed.items():
            with self.subTest(label=label), db.connect() as sql:
                sql.execute('BEGIN IMMEDIATE')
                old_namespace, old = self.read(sql, access.Scope('user'))
                sql.executemany("""INSERT INTO semantic_cache_entries
                    (id,namespace,query_fingerprint,semantic_fingerprint,guard,embedding,payload,tokens,token_basis,created_at,expires_at)
                    VALUES(?,?,?,'s','{}','[]','{}',1,'estimated_reference',?,1e15)""",
                    [(label+str(i),old_namespace,str(i),time.time()) for i in range(2)])
                for i in range(2):
                    self.assertTrue(semantic_cache.exact_exists(sql,old_namespace,{'query':str(i)},semantic_cache.Settings()))
                sql.execute(f'UPDATE documents SET {update} WHERE id=?',('a' if label=='version' else 'b',))
                freshness.next_change_seq(sql,'kb')
                new_namespace, new = self.read(sql, access.Scope('user'))
                self.assertGreater(new['change_seq'],old['change_seq'])
                self.assertNotEqual(new['fingerprint'],old['fingerprint'])
                self.assertNotEqual(new_namespace,old_namespace)
                for i in range(2):
                    self.assertFalse(semantic_cache.exact_exists(sql,new_namespace,{'query':str(i)},semantic_cache.Settings()))

    def test_interleaved_readers_and_rolled_back_write_do_not_poison_new_snapshot(self):
        def committed_write(value):
            with db.connect() as writer:
                writer.execute('BEGIN IMMEDIATE')
                writer.execute("UPDATE documents SET content=?,version=version+1 WHERE id='b'",(value,))
                freshness.next_change_seq(writer,'kb')
                return self.read(writer)

        with db.connect() as reader, ThreadPoolExecutor(max_workers=1) as worker:
            reader.execute('BEGIN')
            old = self.read(reader)
            with db.connect() as aborted:
                aborted.execute('BEGIN IMMEDIATE')
                aborted.execute("UPDATE documents SET content=X'626164',version=2 WHERE id='b'")
                freshness.next_change_seq(aborted,'kb')
                rolled_back = self.read(aborted)
                aborted.rollback()
            latest = worker.submit(committed_write,b'Different bytes.').result(timeout=10)
            self.assertEqual(self.read(reader),old)
            self.assertEqual(latest[1]['change_seq'],rolled_back[1]['change_seq'])
            self.assertNotEqual(latest[1]['fingerprint'],rolled_back[1]['fingerprint'])
        with db.connect() as reader:
            reader.execute('BEGIN')
            self.assertEqual(self.read(reader),latest)

    def test_same_version_hash_reused_when_other_document_changes(self):
        with db.connect() as sql:
            sql.execute('BEGIN IMMEDIATE')
            freshness.capture_knowledge(sql,'kb','admin')
            sql.execute("UPDATE documents SET content=X'6E6577' WHERE id='b'")
            with patch.object(freshness.hashlib,'sha256',wraps=hashlib.sha256) as hasher:
                after = freshness.capture_knowledge(sql,'kb','admin')
                inputs = [args.args[0] for args in hasher.call_args_list]
                self.assertEqual(inputs.count(b'new'),1)
                self.assertEqual(len(inputs),2)
            self.assertIsNotNone(after['fingerprint'])

    def test_parse_once_without_second_blob_then_version_and_same_version_mutation(self):
        row = dict(document_id='a',filename='a.docx',chunk_id='chunk')
        quote = '目标正文'
        locator = dict(kind='paragraph',paragraph_no=2,start=0,end=len(quote))
        with db.connect() as sql:
            raw = sql.execute("SELECT content FROM documents WHERE id='a'").fetchone()[0]
            expected = sources.source_context('a.docx',raw,locator,quote)
            statements = []
            sql.set_trace_callback(statements.append)
            with patch.object(sources,'sections',wraps=sources.sections) as parse:
                self.assertEqual(citations.context(sql,row,locator,quote),expected)
                self.assertEqual(citations.context(sql,row,locator,quote),expected)
                self.assertEqual(parse.call_count,1)
                self.assertEqual(sum('SELECT d.content' in s for s in statements),1)
                for version, prefix in ((2,'变更段'),(2,'更正段')):
                    raw = docx(prefix+'\n目标正文和后缀\n末尾段')
                    sql.execute("UPDATE documents SET version=?,content=? WHERE id='a'",(version,raw))
                    self.assertEqual(citations.context(sql,row,locator,quote)['previous']['text'],prefix)
                self.assertEqual(parse.call_count,3)

    def test_concurrent_document_reads_share_only_the_right_parse(self):
        def contents(ident):
            with db.connect() as sql:
                return tuple(s.text for s in source_cache.document_sections(sql,ident))

        ids = ['a','b']*5
        with patch.object(sources,'sections',wraps=sources.sections) as parse, ThreadPoolExecutor(max_workers=8) as workers:
            parsed = list(workers.map(contents,ids))
        self.assertEqual(parsed[::2],[('前置段','目标正文和后缀','末尾段')]*5)
        self.assertEqual(parsed[1::2],[('Second document.',)]*5)
        self.assertEqual(parse.call_count,2)

    def test_temporal_consumers_reuse_citation_parse_without_changing_preamble(self):
        raw = docx('生效日期：2026-01-01\n## 规则\n有效期至：2026-05-01')
        reference = '2026-07-01'
        expected_guard = temporal_evidence.inspect('a.docx',raw,reference)
        expected_policy = temporal_applicability.source_policy('a.docx',raw)
        with db.connect() as sql:
            sql.execute('UPDATE documents SET version=2,content=? WHERE id=?',(raw,'a'))
            with patch.object(sources,'sections',wraps=sources.sections) as parse:
                locator = dict(kind='paragraph',paragraph_no=2,start=0,end=5)
                self.assertIsNotNone(source_cache.context(sql,'a','a.docx',locator,'## 规则'))
                self.assertEqual(temporal_evidence.for_document(sql,'a',reference),dict(expected_guard,document_id='a'))
                self.assertEqual(temporal_applicability._read_policy(sql,'a'),expected_policy)
                self.assertEqual(parse.call_count,1)

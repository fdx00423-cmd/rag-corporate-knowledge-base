import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient

import citations
import db
import main
import sources
from migrate_kb_visibility_sqlite import migrate


class KnowledgeVisibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.enterContext(patch.object(db, 'DATA', self.directory))
        self.enterContext(patch.dict(os.environ, JWT_SECRET='k' * 48))
        db.init()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        with db.connect() as connection:
            connection.executemany('INSERT INTO users(id,username,password_hash,role,department,department_admin) VALUES(?,?,?,?,?,?)', [
                (1, 'admin', 'unused', 'admin', None, 0), (2, 'dev', 'unused', 'user', '研发部', 0),
                (3, 'finance', 'unused', 'user', '财务部', 1), (4, 'new', 'unused', 'user', None, 0)])
            connection.executemany('INSERT INTO knowledge_bases(id,name,description,visibility,department) VALUES(?,?,?, ?,?)', [
                ('public', 'public', '', 'public', None), ('dev', 'dev', '', 'department', '研发部'),
                ('finance', 'finance', '', 'department', '财务部'), ('private', 'private', '', 'admin', None)])

    def request(self, method, route, user=2, **kwargs):
        token = jwt.encode({'sub': str(user), 'ver': 0, 'exp': datetime.now(timezone.utc) + timedelta(minutes=5)}, os.environ['JWT_SECRET'], algorithm='HS256')
        return self.client.request(method, route, headers={'Authorization': 'Bearer ' + token}, **kwargs)

    def test_list_and_creation_use_live_department(self):
        for user, expected in ((1, {'public', 'dev', 'finance', 'private'}), (2, {'public', 'dev'}), (3, {'public', 'finance'}), (4, {'public'})):
            self.assertEqual({row['id'] for row in self.request('GET', '/api/kbs', user).json()}, expected)
        for route in ('private', 'finance', 'missing'):
            result = self.request('POST', '/api/conversations', json={'kb_id': route})
            self.assertEqual((result.status_code, result.json()), (404, {'detail': '知识库不可用'}))
        self.assertFalse(any(getattr(route, 'path', '') == '/api/kbs/{kb_id}/conversations' for route in main.app.routes))

    def test_new_library_is_private_and_rename_keeps_visibility(self):
        created = self.request('POST', '/api/kbs', 1, json={'name': 'new'})
        self.assertEqual(created.status_code, 201)
        ident = created.json()['id']
        self.assertNotIn(ident, {row['id'] for row in self.request('GET', '/api/kbs').json()})
        changed = self.request('PATCH', '/api/kbs/public', 1, json={'name': 'renamed'})
        self.assertEqual(changed.status_code, 200)
        self.assertIn('public', {row['id'] for row in self.request('GET', '/api/kbs').json()})

    def source(self):
        text = '归档需要提交签字确认单。'
        with db.connect() as connection:
            connection.execute("INSERT INTO documents(id,kb_id,filename,content,status,source_indexed) VALUES('doc','public','fixture.txt',?,'ready',1)", (text.encode(),))
            connection.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) VALUES('chunk','doc',1,?,?,?)", (json.dumps({'kind': 'paragraph', 'paragraph_no': 1, 'start': 0, 'end': len(text)}), text, sources.digest(text)))
            ref = sources.public_citation(citations.chunk(connection, 'chunk'), 1)
            connection.execute("INSERT INTO conversations(id,kb_id,user_id) VALUES('room','public',2)")
            connection.execute("INSERT INTO messages(id,conversation_id,role,content,citations,citation_status) VALUES(1,'room','assistant',?,?,'verified')", (text + ' [1]', json.dumps([ref])))
        return ref

    def test_restriction_revokes_five_entries_and_purges_legacy_cache(self):
        ref = self.source()
        with db.connect() as connection:
            connection.execute("INSERT INTO semantic_cache_entries(id,namespace,query_fingerprint,semantic_fingerprint,guard,embedding,payload,tokens,token_basis,created_at,expires_at) VALUES('cache','n','q','s','{}','[]','{}',10,'estimated',1,9999999999)")
            connection.execute("INSERT INTO cache_events(conversation_id,message_id,outcome,cache_id) VALUES('room',1,'miss','cache')")
        changed = self.request('PATCH', '/api/kbs/public', 1, json={'name': 'public', 'visibility': 'admin'})
        self.assertEqual(changed.status_code, 200)
        self.assertNotIn('public', {row['id'] for row in self.request('GET', '/api/kbs').json()})
        for route in ('/api/kbs/public/documents', '/api/kbs/public/search?q=归档', '/api/conversations?kb_id=public', '/api/conversations/room/messages', '/api/conversations/room/messages/1/citations/1', ref['preview_url']):
            response = self.request('GET', route)
            self.assertEqual((response.status_code, response.json()), (404, {'detail': '知识库不可用'}), route)
        with patch.object(main.rag, 'embeddings') as embed, patch.object(main.rag, 'chat_model') as model:
            response = self.request('POST', '/api/conversations/room/stream', json={'content': '归档需要什么？'})
            self.assertEqual(response.status_code, 404)
            embed.assert_not_called()
            model.assert_not_called()
        with db.connect() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM semantic_cache_entries').fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM audit_events WHERE action='调整知识库访问范围'").fetchone()[0], 1)
        # Restore current visibility; the same pre-existing conversation becomes accessible.
        self.request('PATCH', '/api/kbs/public', 1, json={'name': 'public', 'visibility': 'public'})
        self.assertEqual(self.request('GET', '/api/conversations/room/messages').status_code, 200)

    def test_feedback_duplicate_returns_same_record(self):
        self.source()
        path = '/api/conversations/room/messages/1'
        first = self.request('PUT', path + '/feedback', json={'reaction': 'down'})
        again = self.request('PUT', path + '/feedback', json={'reaction': 'down'})
        self.assertEqual((first.status_code, again.status_code), (200, 200))
        self.assertEqual(first.json(), again.json())
        with db.connect() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM answer_feedback').fetchone()[0], 1)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM feedback_revisions').fetchone()[0], 1)

    def test_sqlite_check_constraints_and_repeat_migration(self):
        path = self.directory / 'app.sqlite3'
        migrate(path)
        migrate(path)
        for visibility, department in (('invalid', None), ('department', None), ('department', ''), ('public', '研发部'), ('admin', '财务部'), (None, None)):
            with db.connect() as connection:
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute('INSERT INTO knowledge_bases(id,name,description,visibility,department) VALUES(?,?,?,?,?)', ('invalid', 'test', '', visibility, department))

    def test_legacy_sqlite_upgrade_retains_public_and_defaults_new_to_admin(self):
        path = self.directory / 'legacy.sqlite3'
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute('CREATE TABLE knowledge_bases(id TEXT PRIMARY KEY,name TEXT NOT NULL,description TEXT NOT NULL,deleting INTEGER NOT NULL DEFAULT 0)')
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('old','old','')")
        migrate(path)
        migrate(path)
        with closing(sqlite3.connect(path)) as connection, connection:
            self.assertEqual(connection.execute("SELECT visibility FROM knowledge_bases WHERE id='old'").fetchone()[0], 'public')
            connection.execute("UPDATE knowledge_bases SET visibility='admin' WHERE id='old'")
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('new','new','')")
        migrate(path)
        with closing(sqlite3.connect(path)) as connection, connection:
            self.assertEqual(connection.execute("SELECT DISTINCT visibility FROM knowledge_bases").fetchall(), [('admin',)])

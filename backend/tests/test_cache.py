import json
import os
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
from fastapi.testclient import TestClient

import citations
import db
import main
import rag
from vector_test_support import FixtureStore
import semantic_cache
import sources


class CacheTests(unittest.TestCase):
    quote = "备份保留 30 天。"
    question = "备份保留多少天？"

    def test_temporal_guard_rechecks_sql_source_on_exact_cache_reuse(self):
        with patch.dict(os.environ,KB_CONFIDENCE_V2_ENABLED='true',KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true',KB_TEMPORAL_AS_OF='2026-12-02'):
            _,first=self.ask()
            self.assertEqual(first['disposition']['type'],'answer')
            with db.connect() as connection:
                text=self.quote+'\n版本状态：已废止。于2026年10月31日废止。'
                connection.execute("UPDATE documents SET content=? WHERE id='doc'",(text.encode(),))
            _,second=self.ask()
        self.assertNotIn('cache',second)
        self.assertEqual(second['disposition']['type'],'refuse')
        self.assertEqual(second['citations'],[])
        self.assertEqual(self.model_calls,2)

    def test_v2_toggle_isolates_cache_and_keeps_existing_events_unchanged(self):
        with patch.dict(os.environ, {'KB_CONFIDENCE_V2_ENABLED': 'false'}):
            room, first = self.ask()
            with db.connect() as connection:
                old = dict(connection.execute('SELECT * FROM confidence_events WHERE message_id=?', (first['id'],)).fetchone())
            self.assertEqual(old['rule_version'], 'confidence-v10-contextual-coverage')
            with patch.dict(os.environ, {'KB_CONFIDENCE_V2_ENABLED': 'true'}):
                _, second = self.ask()
            self.assertNotIn('cache', second)
            with db.connect() as connection:
                new = connection.execute('SELECT * FROM confidence_events WHERE message_id=?', (second['id'],)).fetchone()
                unchanged = dict(connection.execute('SELECT * FROM confidence_events WHERE message_id=?', (first['id'],)).fetchone())
            self.assertEqual(new['rule_version'], 'confidence-v11-tiered-evidence-mean')
            self.assertEqual(json.loads(new['thresholds'])['v2_enabled'], True)
            self.assertEqual(unchanged, old)
            _, restored = self.ask()
            self.assertTrue(restored['cache']['hit'])
            self.assertEqual(self.model_calls, 2)

    def test_v2_ambiguous_turn_publishes_clarification_and_no_citations(self):
        with patch.dict(os.environ, {'KB_CONFIDENCE_V2_ENABLED': 'true', 'RAG_LOW_CONFIDENCE_ACTION': 'handoff'}):
            _, answer = self.ask('那这个呢？')
        self.assertEqual(answer['disposition']['type'], 'clarify')
        self.assertEqual(answer['content'], '你具体指的是哪个制度、系统或流程？')
        self.assertEqual(answer['citations'], [])

    def test_v2_invalid_citation_refuses_even_with_handoff_strategy(self):
        self.raw = '{"segments":[{"citations":[99],"span":1}]}'
        with patch.dict(os.environ, {'KB_CONFIDENCE_V2_ENABLED': 'true', 'RAG_LOW_CONFIDENCE_ACTION': 'handoff'}):
            _, answer = self.ask()
        self.assertEqual(answer['disposition']['type'], 'refuse')
        self.assertEqual(answer['content'], main.confidence.REFUSAL)
        self.assertEqual(answer['citations'], [])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(directory.name)))
        self.secret = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {
            # These assertions exercise the legacy confidence mode explicitly.
            "KB_FIELD_BINDING_ENABLED": "false",
            "KB_SUBJECT_BINDING_ENABLED": "false",
            "KB_TEMPORAL_APPLICABILITY_ENABLED": "false",
            "KB_CONFIDENCE_V2_ENABLED": "false", "KB_TEMPORAL_PUBLICATION_GUARD_ENABLED": "false",
            "JWT_SECRET": self.secret, "KB_CACHE_ENABLED": "true", "KB_CACHE_SIMILARITY": "0.94",
            "KB_CACHE_TTL_SECONDS": "1800", "KB_FEEDBACK_ENABLED": "true",
            "RAG_CONFIDENCE_ENABLED": "true", "RAG_LOW_CONFIDENCE_ACTION": "refuse",
            "RAG_CONFIDENCE_HIGH": "80", "RAG_CONFIDENCE_MEDIUM": "60",
            "KB_CACHE_GATE_ENFORCE": "false",
        }))
        db.init()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        with db.connect() as conn:
            conn.executemany("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
                             [(1, "member", "unused", "user"), (2, "other", "unused", "user"),
                              (3, "admin", "unused", "admin")])
            conn.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','测试','','public')")
            conn.execute("""
                INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,index_generation)
                VALUES('doc','kb','备份保留.txt',?,'ready',1,'rev-one')
            """, (self.quote.encode(),))
            locator = {"kind": "paragraph", "paragraph_no": 1, "start": 0, "end": len(self.quote)}
            conn.execute("""
                INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                VALUES('chunk','doc',1,?,?,?)
            """, (json.dumps(locator), self.quote, sources.digest(self.quote)))
            row = citations.chunk(conn, "chunk")
            self.candidate = {**sources.public_citation(row, 1), "distance": 0.04,
                              "choices": {1: {"text": self.quote, "start": 0, "end": len(self.quote)}}}
        self.revision = self.enterContext(patch.object(semantic_cache, "model_revision", return_value={"CHAT": "revision-a"}))
        # Fixture correction: exercise the real retrieval wrapper so generation
        # snapshots/ledger are actually written. Only the external vector search
        # is simulated; gate and dependency/freshness writes are NOT mocked.
        self.enterContext(patch.object(rag, "search", return_value=[{
            "chunk_id": "chunk", "excerpt": self.quote, "distance": 0.04,
            "metadata": {"document_id": "doc", "kb_id": "kb", "version": 1},
        }]))
        embedder = self.enterContext(patch.object(rag, "embeddings"))

        async def embed(_query):
            return [1.0, 0.0]
        embedder.return_value.aembed_query.side_effect = embed
        self.embed_query = embedder.return_value.aembed_query
        storage = Mock()
        self.enterContext(patch.object(rag, "vector_store", return_value=FixtureStore(storage)))
        storage.get.return_value = {"ids": ["chunk"], "documents": [self.quote]}
        model = self.enterContext(patch.object(rag, "chat_model"))
        self.model_calls = 0
        self.raw = '{"segments":[{"citations":[1],"span":1}]}'

        async def generate(*args, **kwargs):
            self.model_calls += 1
            yield SimpleNamespace(text=self.raw, usage_metadata={"total_tokens": 123})
        model.return_value.bind.return_value.astream.side_effect = generate

    def call(self, method, path, user=1, status=200, **kwargs):
        token = jwt.encode({"sub": str(user), "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
                           self.secret, algorithm="HS256")
        result = self.client.request(method, path, headers={"Authorization": "Bearer " + token}, **kwargs)
        self.assertEqual(result.status_code, status, result.text)
        return result

    def ask(self, question=None, user=1):
        room = self.call("POST", "/api/conversations", user=user, status=201, json={"kb_id": "kb"}).json()["id"]
        response = self.call("POST", f"/api/conversations/{room}/stream", user=user,
                             json={"content": question or self.question})
        event = next((item for item in response.text.split("\n\n") if item.startswith("event: done\n")), None)
        self.assertIsNotNone(event, response.text)
        return room, json.loads(event.split("\ndata: ", 1)[1])

    def test_exact_semantic_hit_saves_generation_and_tokens(self):
        _, first = self.ask()
        self.assertEqual(first["confidence"]["level"], "high")
        _, exact = self.ask()
        self.assertEqual(exact["cache"]["match"], "exact")
        self.assertEqual(self.embed_query.call_count, 1)
        room, similar = self.ask("请问备份保留多少天？")
        self.assertEqual(similar["cache"]["match"], "semantic")
        self.assertEqual(self.model_calls, 1)
        stored = self.call("GET", f"/api/conversations/{room}/messages").json()[-1]
        self.assertTrue(stored["cache"]["hit"])
        metrics = self.call("GET", "/api/admin/cache-metrics", user=3).json()
        self.assertEqual((metrics["hits"], metrics["semantic_hits"], metrics["saved_tokens"]), (2, 1, 246))
        self.assertEqual(metrics["measured_reference_tokens"], 246)
        self.assertIsNone(metrics["mis_hit_rate"])
        self.call("GET", "/api/admin/cache-metrics", status=403)

    def test_scope_knowledge_revision_and_model_change_miss(self):
        self.ask()
        _, another_user = self.ask(user=2)
        self.assertNotIn("cache", another_user)
        with db.connect() as conn:
            conn.execute("UPDATE documents SET index_generation='rev-two' WHERE id='doc'")
        _, new_index = self.ask()
        self.assertNotIn("cache", new_index)
        self.revision.return_value = {"CHAT": "revision-b"}
        _, new_model = self.ask()
        self.assertNotIn("cache", new_model)
        self.assertEqual(self.model_calls, 4)

    def test_ttl_expiration_and_critical_query_difference(self):
        self.ask()
        with db.connect() as conn:
            conn.execute("UPDATE semantic_cache_entries SET expires_at=0")
        _, expired = self.ask()
        self.assertNotIn("cache", expired)
        _, numeric_change = self.ask("备份可以保留 90 天吗？")
        self.assertNotIn("cache", numeric_change)
        self.assertEqual(self.model_calls, 3)

    def test_low_confidence_and_invalid_citation_not_cached(self):
        self.raw = '{"segments":[{"citations":[99],"span":1}]}'
        for _ in range(2):
            _, refused = self.ask()
            self.assertEqual(refused["confidence"]["level"], "low")
            self.assertNotIn("cache", refused)
            self.assertEqual(refused["citations"], [])
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM semantic_cache_entries").fetchone()[0], 0)
        self.assertEqual(self.model_calls, 2)

    def test_confirmed_mis_hit_is_measured_and_evicts_entry(self):
        self.ask()
        room, hit = self.ask()
        self.call("PUT", f'/api/conversations/{room}/messages/{hit["id"]}/feedback',
                  status=200, json={"reaction": "down"})
        case = self.call("GET", "/api/admin/badcases", user=3).json()["items"][0]
        self.call("PATCH", "/api/admin/badcases/" + case["id"], user=3, status=204,
                  json={"status": "pending", "cache_verdict": "incorrect"})
        metrics = self.call("GET", "/api/admin/cache-metrics", user=3).json()
        self.assertEqual((metrics["incorrect_hits"], metrics["reviewed_hits"], metrics["mis_hit_rate"]), (1, 1, 1))
        _, after_review = self.ask()
        self.assertNotIn("cache", after_review)
        self.assertEqual(self.model_calls, 2)


    def test_case_sensitive_identifiers_never_share_a_cache_match(self):
        for before, after in (
            ("APP-Prod", "APP-prod"),
            ("MyBucket", "mybucket"),
            ("Bucket", "bucket"),
        ):
            with self.subTest(identifier=before):
                a = semantic_cache.query_key(f"{before} 的备份保留多少天？", [1.0, 0.0])
                b = semantic_cache.query_key(f"{after} 的备份保留多少天？", [1.0, 0.0])
                self.assertNotEqual(a["query"], b["query"])
                self.assertFalse(semantic_cache.matching_guard(a["guard"], b["guard"]))

    def test_restricted_answer_cannot_be_reused_by_ordinary_user(self):
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='restricted' WHERE id='doc'")
        _, first = self.ask(user=3)
        self.assertIn(first["confidence"]["level"], {"high", "medium"})
        _, forbidden = self.ask(user=1)
        self.assertEqual(forbidden["confidence"]["level"], "low")
        self.assertNotIn("cache", forbidden)
        self.assertEqual(forbidden["citations"], [])
        self.assertEqual(self.model_calls, 1)

import hashlib
import json
import os
import secrets
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
from fastapi.testclient import TestClient

import citations
import confidence
import db
import freshness
import main
import rag
from vector_test_support import FixtureStore
import semantic_cache
import sources


class DocumentFingerprintTests(unittest.TestCase):
    def row(self):
        return dict(document_id="doc", version=1, content=b"original", classification="shared",
                    source_indexed=1, index_generation="index-one")

    def test_each_of_six_fields_changes_the_fingerprint(self):
        changes = dict(document_id="other", version=2, content=b"changed-without-version-bump",
                       classification="restricted", source_indexed=0, index_generation="index-two")
        baseline = freshness.document_fingerprint([self.row()])
        for field, value in changes.items():
            with self.subTest(field=field):
                row = self.row()
                row[field] = value
                self.assertNotEqual(freshness.document_fingerprint([row]), baseline)

    def test_each_missing_field_invalidates_the_whole_fingerprint(self):
        for field in self.row():
            with self.subTest(field=field):
                row = self.row()
                del row[field]
                self.assertIsNone(freshness.document_fingerprint([row]))

    def test_each_invalid_field_invalidates_the_whole_fingerprint(self):
        invalid = dict(document_id="", version=0, content=None, classification="invalid",
                       source_indexed=None, index_generation="")
        for field, value in invalid.items():
            with self.subTest(field=field):
                row = self.row()
                row[field] = value
                self.assertIsNone(freshness.document_fingerprint([row]))

    def test_null_generation_is_valid_tagged_and_transition_is_detected(self):
        row = self.row()
        row["index_generation"] = None
        missing_generation = freshness.document_fingerprint([row])
        self.assertIsNotNone(missing_generation)
        for value in ("index-one", "null", "[\"null\"]"):
            row["index_generation"] = value
            self.assertNotEqual(freshness.document_fingerprint([row]), missing_generation)

    def test_set_membership_and_stable_order(self):
        first, second = self.row(), {**self.row(), "document_id": "second"}
        combined = freshness.document_fingerprint([first, second])
        self.assertEqual(combined, freshness.document_fingerprint([second, first]))
        self.assertNotEqual(combined, freshness.document_fingerprint([first]))
        self.assertIsNone(freshness.document_fingerprint([first, first]))

    def test_untracked_fields_are_explicitly_outside_the_fingerprint(self):
        row = self.row()
        baseline = freshness.document_fingerprint([row])
        row.update(change_revision=99, status="changed", filename="different", source_url="different")
        self.assertEqual(freshness.document_fingerprint([row]), baseline)

    def test_failed_iteration_never_hashes_partial_rows(self):
        def failed_read():
            yield self.row()
            raise sqlite3.OperationalError("read_failed")

        self.assertIsNone(freshness.document_fingerprint(failed_read()))


class GeneratedDependencyTests(unittest.TestCase):
    quote = "备份保留 30 天。"
    question = "备份保留多少天？"

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(directory.name)))
        self.secret = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {
            "JWT_SECRET": self.secret, "RAG_CONFIDENCE_ENABLED": "false", "KB_CACHE_ENABLED": "false",
            "KB_FEEDBACK_ENABLED": "true", "RAG_LOW_CONFIDENCE_ACTION": "refuse",
        }))
        db.init()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        with db.connect() as connection:
            connection.executemany("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
                                   [(1, "member", "unused", "user"), (2, "admin", "unused", "admin")])
            connection.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','test','','public')")
            connection.executemany("INSERT INTO conversations(id,user_id,kb_id) VALUES(?,?,'kb')",
                                   [("room", 1), ("admin-room", 2)])
            for document_id, content in (("doc", self.quote.encode()), ("aux", "工单流程。".encode())):
                connection.execute("""
                    INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,index_generation)
                    VALUES(?,'kb','manual.txt',?,'ready',1,NULL)
                """, (document_id, content))
            self.locator = {"kind": "paragraph", "paragraph_no": 1, "start": 0, "end": len(self.quote)}
            connection.execute("""
                INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                VALUES('chunk','doc',1,?,?,?)
            """, (json.dumps(self.locator), self.quote, sources.digest(self.quote)))
            self.hit = {"chunk_id": "chunk", "excerpt": self.quote, "distance": 0.04,
                        "metadata": {"document_id": "doc", "kb_id": "kb", "version": 1}}
        self.enterContext(patch.object(rag, "search", return_value=[self.hit]))
        self.storage = Mock()
        self.enterContext(patch.object(rag, "vector_store", return_value=FixtureStore(self.storage)))
        self.storage.get.return_value = {"ids": ["chunk"], "documents": [self.quote]}
        self.model = self.enterContext(patch.object(rag, "chat_model"))
        self.embedder = self.enterContext(patch.object(rag, "embeddings"))

        async def embed(_query):
            return [1.0, 0.0]

        self.embedder.return_value.aembed_query.side_effect = embed
        self.enterContext(patch.object(semantic_cache, "model_revision", return_value={"model": "test"}))

    def auth(self, user=1):
        token = jwt.encode({"sub": str(user), "ver": 0, "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
                           self.secret, algorithm="HS256")
        return {"Authorization": "Bearer " + token}

    def stream(self, raw=None, mutate=None, failure=False, user=1):
        raw = json.dumps({"segments": [{"citations": [1], "span": 1}]}) if raw is None else raw

        async def generate(*args, **kwargs):
            if mutate:
                mutate()
            if failure:
                raise RuntimeError("PRIVATE_MODEL_ERROR")
            yield SimpleNamespace(text=raw)

        self.model.return_value.bind.return_value.astream.side_effect = generate
        room = "room" if user == 1 else "admin-room"
        response = self.client.post(f"/api/conversations/{room}/stream", headers=self.auth(user),
                                    json={"content": self.question})
        self.assertEqual(response.status_code, 200)
        done = [json.loads(part.split("\ndata: ", 1)[1]) for part in response.text.split("\n\n")
                if part.startswith("event: done\n")]
        return response, done

    def state(self):
        with db.connect() as connection:
            answer = dict(connection.execute("SELECT * FROM messages WHERE role='assistant' ORDER BY id DESC LIMIT 1").fetchone())
            deps = [dict(row) for row in connection.execute("SELECT * FROM answer_dependencies ORDER BY id")]
            fresh = [dict(row) for row in connection.execute("SELECT * FROM answer_freshness ORDER BY answer_message_id")]
        return answer, deps, fresh

    def sql_mutation(self, sql, parameters=()):
        def mutate():
            with db.connect() as connection:
                connection.execute(sql, parameters)
        return mutate

    def direct_turn(self):
        settings = confidence.Settings(enabled=False)
        kb_id, answer_id, _ = main.start_turn("room", 1, self.question, settings)
        context = {}
        user = {"id": 1, "username": "member", "role": "user", "token_version": 0}
        candidates, checks = main.retrieve(kb_id, user, [1.0, 0.0], generation_context=context)
        return dict(conversation_id="room", answer_id=answer_id, kb_id=kb_id, user=user,
                    candidates=candidates, raw=json.dumps({"segments": [{"citations": [1], "span": 1}]}),
                    checks=checks, question=self.question, query=self.question, inherited=False,
                    settings=settings, generation_context=context)

    def test_generated_dependency_and_null_legacy_freshness_without_response_changes(self):
        response, done = self.stream()
        self.assertEqual(len(done), 1)
        answer, deps, fresh = self.state()
        self.assertEqual(answer["status"], "done")
        self.assertEqual(len(deps), 1)
        self.assertEqual((deps[0]["tenant_id"], deps[0]["answer_message_id"], deps[0]["document_id"],
                          deps[0]["chunk_id"], deps[0]["version"], deps[0]["dependency_type"]),
                         ("local", answer["id"], "doc", "chunk", 1, "generated"))
        self.assertEqual(deps[0]["chunk_digest"], hashlib.sha256(self.quote.encode()).hexdigest())
        self.assertEqual(json.loads(deps[0]["locator"]), self.locator)
        self.assertEqual((len(fresh), fresh[0]["status"], fresh[0]["checked_change_seq"]), (1, "fresh", 0))
        self.assertIsNotNone(fresh[0]["checked_at"])
        self.assertEqual(set(done[0]), {"id", "content", "citations", "citation_status", "confidence", "disposition"})
        self.assertNotIn("_dependency_snapshot", response.text)
        self.assertEqual(self.storage.get.call_count, 1)  # existing citation verification only

    def test_each_fingerprint_field_changed_during_generation_marks_pending_review(self):
        changes = {
            "document_id": ("UPDATE documents SET id='new-aux' WHERE id='aux'", ()),
            "version": ("UPDATE documents SET version=2 WHERE id='aux'", ()),
            "original_sha256": ("UPDATE documents SET content=? WHERE id='aux'", (b"changed",)),
            "classification": ("UPDATE documents SET classification='restricted' WHERE id='aux'", ()),
            "source_indexed": ("UPDATE documents SET source_indexed=0 WHERE id='aux'", ()),
            "index_generation": ("UPDATE documents SET index_generation='new-index' WHERE id='aux'", ()),
        }
        for field, (sql, parameters) in changes.items():
            with self.subTest(field=field):
                arguments = self.direct_turn()
                mutate = self.sql_mutation(sql, parameters)
                mutate()
                main.publish_turn(**arguments)
                with db.connect() as connection:
                    row = connection.execute("SELECT status,checked_change_seq FROM answer_freshness WHERE answer_message_id=?",
                                             (arguments["answer_id"],)).fetchone()
                    self.assertEqual(tuple(row), ("pending_review", 0))
                    self.assertEqual(connection.execute("SELECT dependency_type FROM answer_dependencies WHERE answer_message_id=?",
                                                        (arguments["answer_id"],)).fetchone()[0], "generated")
                    # Reset the non-cited document for the next independent field.
                    connection.execute("DELETE FROM documents WHERE id IN ('aux','new-aux')")
                    connection.execute("""
                        INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,index_generation)
                        VALUES('aux','kb','aux.txt',?,'ready',1,NULL)
                    """, ("工单流程。".encode(),))

    def test_delete_and_reindex_other_document_detect_real_entrypoints(self):
        actor = {"id": 2, "username": "admin", "role": "admin", "token_version": 0}
        arguments = self.direct_turn()
        main.rebuild("kb", "aux", actor)
        main.publish_turn(**arguments)
        self.assertEqual(self.state()[2][-1]["status"], "pending_review")
        arguments = self.direct_turn()
        main.delete_document("kb", "aux", actor)
        main.publish_turn(**arguments)
        self.assertEqual(self.state()[2][-1]["status"], "pending_review")

    def test_content_change_without_version_bump_is_detected(self):
        self.stream(mutate=self.sql_mutation("UPDATE documents SET content=? WHERE id='aux'", (b"new bytes",)))
        self.assertEqual(self.state()[2][0]["status"], "pending_review")
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT version FROM documents WHERE id='aux'").fetchone()[0], 1)

    def test_sequence_drift_preserves_retrieval_baseline(self):
        self.stream(mutate=self.sql_mutation("UPDATE knowledge_bases SET change_seq=1 WHERE id='kb'"))
        fresh = self.state()[2][0]
        self.assertEqual((fresh["status"], fresh["checked_change_seq"]), ("pending_review", 0))

    def test_missing_snapshot_never_marks_fresh(self):
        arguments = self.direct_turn()
        arguments["generation_context"]["knowledge"]["fingerprint"] = None
        main.publish_turn(**arguments)
        self.assertEqual((len(self.state()[1]), self.state()[2][0]["status"]), (1, "unknown"))

    def test_invalid_publication_field_invalidates_whole_snapshot(self):
        self.stream(mutate=self.sql_mutation("UPDATE documents SET index_generation='' WHERE id='aux'"))
        self.assertEqual((len(self.state()[1]), self.state()[2][0]["status"]), (1, "unknown"))

    def test_missing_evidence_snapshot_never_guesses_dependency(self):
        arguments = self.direct_turn()
        del arguments["candidates"][1]["_dependency_snapshot"]
        main.publish_turn(**arguments)
        self.assertEqual((len(self.state()[1]), self.state()[2][0]["status"]), (0, "unknown"))

    def test_refusal_malformed_and_untraceable_each_create_one_unknown(self):
        for label, raw in (
            ("refusal", '{"segments":[]}'),
            ("malformed", 'PRIVATE_NOT_JSON'),
            ("untraceable", '{"segments":[{"citations":[999],"span":1}]}'),
        ):
            with self.subTest(output=label):
                response, done = self.stream(raw, self.sql_mutation("UPDATE knowledge_bases SET change_seq=change_seq+1"))
                self.assertEqual(len(done), 1)
                with db.connect() as connection:
                    rows = connection.execute("SELECT status FROM answer_freshness WHERE answer_message_id=?", (done[0]["id"],)).fetchall()
                    self.assertEqual([row[0] for row in rows], ["unknown"])
                self.assertNotIn("PRIVATE_NOT_JSON", response.text)

    def test_low_confidence_disposition_is_unknown(self):
        with patch.dict(os.environ, {"RAG_CONFIDENCE_ENABLED": "true"}):
            self.stream('{"segments":[]}')
        self.assertEqual(self.state()[2][0]["status"], "unknown")

    def test_old_dependency_survives_source_removal_without_publishing_quote(self):
        response, done = self.stream(mutate=self.sql_mutation("DELETE FROM documents WHERE id='doc'"))
        _, deps, fresh = self.state()
        self.assertEqual((len(deps), deps[0]["chunk_digest"]), (1, sources.digest(self.quote)))
        self.assertEqual(json.loads(deps[0]["locator"]), self.locator)
        self.assertEqual(fresh[0]["status"], "unknown")  # untraceable takes priority over drift
        self.assertEqual(done[0]["citations"], [])
        self.assertNotIn(self.quote, response.text)

    def test_permission_tightening_is_still_blocked_by_existing_citation_validation(self):
        response, done = self.stream(mutate=self.sql_mutation("UPDATE documents SET classification='restricted' WHERE id='doc'"))
        self.assertEqual(self.state()[2][0]["status"], "unknown")
        self.assertEqual(done[0]["citations"], [])
        self.assertNotIn(self.quote, response.text)

    def test_publication_uses_realtime_role_for_scope(self):
        with db.connect() as connection:
            connection.execute("""
                INSERT INTO documents(id,kb_id,filename,content,status,classification,source_indexed)
                VALUES('secret','kb','secret.txt',X'616263','ready','restricted',1)
            """)
        # Direct DB role edit keeps the token valid; supported account API would
        # increment token_version and reject the request before publication.
        self.stream(user=2, mutate=self.sql_mutation("UPDATE users SET role='user' WHERE id=2"))
        self.assertEqual(self.state()[2][0]["status"], "pending_review")

    def test_hidden_documents_are_filtered_before_fingerprint_reads(self):
        with db.connect() as connection:
            connection.execute("""
                INSERT INTO documents(id,kb_id,filename,content,status,classification,source_indexed)
                VALUES('secret','kb','secret.txt',X'616263','ready','restricted',1)
            """)
            user = freshness.capture_knowledge(connection, "kb", "user")
            admin = freshness.capture_knowledge(connection, "kb", "admin")
            self.assertNotEqual(user["fingerprint"], admin["fingerprint"])
            connection.execute("UPDATE documents SET content=X'646566' WHERE id='secret'")
            self.assertEqual(freshness.capture_knowledge(connection, "kb", "user")["fingerprint"], user["fingerprint"])
            self.assertNotEqual(freshness.capture_knowledge(connection, "kb", "admin")["fingerprint"], admin["fingerprint"])

    def test_dependencies_use_old_snapshot_not_mutated_live_digest_or_locator(self):
        self.stream(mutate=self.sql_mutation(
            "UPDATE document_chunks SET digest=?,locator=? WHERE chunk_id='chunk'",
            ("f" * 64, json.dumps({**self.locator, "start": 1})),
        ))
        deps = self.state()[1]
        self.assertEqual(deps[0]["chunk_digest"], sources.digest(self.quote))
        self.assertEqual(json.loads(deps[0]["locator"]), self.locator)
        self.assertEqual(self.state()[2][0]["status"], "unknown")

    def test_repeat_publish_and_repeated_citations_are_idempotent(self):
        arguments = self.direct_turn()
        arguments["raw"] = '{"segments":[{"citations":[1],"span":1},{"citations":[1],"span":1}]}'
        self.assertIsNotNone(main.publish_turn(**arguments))
        self.assertIsNone(main.publish_turn(**arguments))
        self.assertEqual((len(self.state()[1]), len(self.state()[2])), (1, 1))

    def test_direct_dependency_failure_propagates_out_of_publish_and_rolls_back(self):
        arguments = self.direct_turn()
        with db.connect() as connection:
            connection.execute("""
                CREATE TRIGGER block_dependencies BEFORE INSERT ON answer_dependencies
                BEGIN SELECT RAISE(ABORT,'PRIVATE_DB_FAILURE'); END
            """)
        with self.assertRaises(freshness.GenerationPersistenceError) as caught:
            main.publish_turn(**arguments)
        answer, deps, fresh = self.state()
        self.assertEqual((answer["status"], answer["content"], len(deps), len(fresh)), ("streaming", "", 0, 0))
        self.assertNotIn("PRIVATE_DB_FAILURE", str(caught.exception))

    def test_sse_outer_handler_never_turns_core_failures_into_success(self):
        for table in ("answer_dependencies", "answer_freshness", "messages"):
            with self.subTest(table=table):
                trigger = "block_core_write"
                with db.connect() as connection:
                    if table == "messages":
                        connection.execute(f"""
                            CREATE TRIGGER {trigger} BEFORE UPDATE OF status ON messages WHEN new.status='done'
                            BEGIN SELECT RAISE(ABORT,'PRIVATE_DB_FAILURE'); END
                        """)
                    else:
                        connection.execute(f"""
                            CREATE TRIGGER {trigger} BEFORE INSERT ON {table}
                            BEGIN SELECT RAISE(ABORT,'PRIVATE_DB_FAILURE'); END
                        """)
                with (patch.dict(os.environ, {"KB_CACHE_ENABLED": "true", "RAG_CONFIDENCE_ENABLED": "true"}),
                      patch.object(semantic_cache, "store") as cache_store,
                      self.assertLogs(main.log, level="WARNING") as logs):
                    response, done = self.stream()
                self.assertEqual(done, [])
                self.assertIn("event: error", response.text)
                cache_store.assert_not_called()  # core write is OUTSIDE cache's catch block
                self.assertNotIn("PRIVATE_DB_FAILURE", " ".join(logs.output))
                answer, deps, fresh = self.state()
                self.assertEqual((answer["status"], answer["content"], len(deps), len(fresh)), ("failed", "", 0, 0))
                with db.connect() as connection:
                    self.assertEqual(connection.execute("SELECT count(*) FROM citation_checks").fetchone()[0], 0)
                    self.assertEqual(connection.execute("SELECT count(*) FROM retrieval_traces").fetchone()[0], 0)
                    connection.execute(f"DROP TRIGGER {trigger}")

    def test_runtime_model_failure_records_failed_unknown_not_done(self):
        with self.assertLogs(main.log, level="WARNING") as logs:
            response, done = self.stream(failure=True)
        answer, deps, fresh = self.state()
        self.assertEqual(done, [])
        self.assertIn("event: error", response.text)
        self.assertEqual((answer["status"], len(deps), len(fresh), fresh[0]["status"]), ("failed", 0, 1, "unknown"))
        self.assertNotIn("PRIVATE_MODEL_ERROR", " ".join(logs.output))


if __name__ == "__main__":
    unittest.main()

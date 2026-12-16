from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import sqlite3
import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import citations
import db
import evaluation_history
import main
import migrate_evaluation_history_mysql
import rag
import sources
import test_feedback as fixture
from vector_test_support import FixtureStore


class EvaluationHistoryTests(unittest.TestCase):
    setUp = fixture.FeedbackTests.setUp
    call = fixture.FeedbackTests.call
    ref = fixture.FeedbackTests.ref
    correction = fixture.FeedbackTests.correction

    def sample(self, message=2):
        if message != 2:
            with db.connect() as connection:
                connection.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(?,'room','user','设备期限？')",
                                   (message - 1,))
                connection.execute("INSERT INTO messages(id,conversation_id,role,content,citation_status) VALUES(?,'room','assistant','原回答','withheld')",
                                   (message,))
        self.call("PUT", f"/api/conversations/room/messages/{message}/correction",
                  json={"answer": self.quote, "citations": [self.ref()]})
        with db.connect() as connection:
            case = connection.execute("SELECT id FROM badcases WHERE answer_message_id=?", (message,)).fetchone()[0]
        base = "/api/admin/badcases/" + case
        self.call("PATCH", base, user=3, status=204,
                  json={"status": "attributed", "cause": "generation_error"})
        return self.call("POST", base + "/evaluation", user=3,
                         json={"question": "设备借用期限？", "expected_action": "answer",
                               "expected_answer": self.quote, "correction_version": 1}).json()["id"]

    @contextmanager
    def model(self, side_effect=None):
        with db.connect() as connection:
            candidate = {**sources.public_citation(citations.chunk(connection, "public"), 1), "distance": 0.04,
                         "choices": {1: {"text": self.quote, "start": 0, "end": len(self.quote)}}}
        with (patch.dict(os.environ, {"RAG_CONFIDENCE_ENABLED": "false", "KB_CACHE_MODEL_REVISION": "test-version"}),
              patch.object(main, "has_ready_docs", return_value=True),
              patch.object(rag, "embeddings", return_value=SimpleNamespace(embed_query=lambda _: [1.0])),
              patch.object(main, "retrieve", return_value=({1: candidate}, [])),
              patch.object(rag, "vector_store", return_value=FixtureStore(SimpleNamespace(
                  get=lambda **_: {"ids": ["public"], "documents": [self.quote]}))),
              patch.object(rag, "chat_model") as mocked):
            invocation = mocked.return_value.bind.return_value.invoke
            invocation.return_value = SimpleNamespace(text='{"segments":[{"citations":[1],"span":1}]}')
            if side_effect is not None:
                invocation.side_effect = side_effect
            yield invocation

    def run_sample(self, sample_id):
        return self.call("POST", f"/api/admin/evaluation-set/{sample_id}/run", user=3).json()

    def counts(self):
        with db.connect() as connection:
            return tuple(connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                         for name in ("evaluation_runs", "evaluation_results"))

    def error_call(self, path, payload=None):
        client = TestClient(main.app, raise_server_exceptions=False)
        old_client, self.client = self.client, client
        try:
            return self.call("POST", path, user=3, status=500, **({"json": payload} if payload else {}))
        finally:
            self.client = old_client
            client.close()

    def test_persists_actual_metrics_versions_citations_and_origin_after_reopen(self):
        sample_id = self.sample()
        with self.model():
            result = self.run_sample(sample_id)
        self.assertEqual(self.counts(), (1, 1))
        self.assertEqual((result["actual_action"], result["cited_count"], result["text_match"]), ("answer", 1, True))
        self.assertTrue(result["citations"])
        self.assertIsInstance(result["reason_codes"], list)
        self.assertGreaterEqual(result["model_ms"], 0)
        db.init()  # Simulate startup against the same database, not an in-memory cache.
        old_client, self.client = self.client, TestClient(main.app)
        self.addCleanup(self.client.close)
        detail = self.call("GET", "/api/admin/evaluation-runs/" + result["run_id"], user=3).json()
        self.client = old_client
        self.assertEqual(detail["results"], [result])
        self.assertEqual(detail["model_version"]["configured"], "test-version")
        self.assertEqual(detail["prompt_version"], main.RAG_PROMPT_VERSION)
        self.assertEqual(len(detail["prompt_digest"]), 64)
        self.assertEqual(detail["metrics"]["sample_count"], 1)
        self.assertEqual(detail["metrics"]["action_accuracy"], 1)
        origin = result["sample_snapshot"]["origin"]
        self.assertEqual((origin["conversation_id"], origin["answer_message_id"], origin["content"]),
                         ("room", 2, "资料不足"))

    def test_auto_initial_retries_and_records_one_run_with_remediation(self):
        sample_id = self.sample()
        with self.model(side_effect=RuntimeError("offline")):
            main.run_initial_evaluations(Event())
        self.assertEqual(self.counts(), (0, 0))
        with db.connect() as conn:
            row = conn.execute("SELECT initial_state,initial_due FROM evaluation_samples WHERE id=?", (sample_id,)).fetchone()
            self.assertEqual(row[0], "queued")
            self.assertGreater(row[1], 0)
            conn.execute("UPDATE evaluation_samples SET initial_due=0 WHERE id=?", (sample_id,))
        with self.model(side_effect=lambda _: SimpleNamespace(text='{"segments":[]}')):
            main.run_initial_evaluations(Event())
            main.run_initial_evaluations(Event())
        self.assertEqual(self.counts(), (1, 1))
        with db.connect() as conn:
            row = conn.execute("SELECT initial_state,initial_run_id FROM evaluation_samples WHERE id=?", (sample_id,)).fetchone()
            self.assertEqual(row[0], "complete")
            self.assertEqual(conn.execute("SELECT run_by FROM evaluation_runs WHERE run_id=?", (row[1],)).fetchone()[0], "系统自动首评")
            self.assertEqual(conn.execute("SELECT source_run FROM evaluation_remediations WHERE sample_id=?", (sample_id,)).fetchone()[0], row[1])

    def test_new_correction_blocks_inflight_result_and_shows_changes_from_admission(self):
        sample_id = self.sample()
        original = main.prepare_evaluation

        def intervene(*args):
            prepared = original(*args)
            self.correction("中间修订")
            self.call("PUT", self.path + "/correction", json={"answer": "新建议", "citations": []})
            return prepared

        with self.model(), patch.object(main, "prepare_evaluation", side_effect=intervene):
            main.run_initial_evaluations(Event())
        self.assertEqual(self.counts(), (0, 0))
        row = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"][0]
        self.assertEqual((row["id"], row["status"], row["initial_state"]), (sample_id, "needs_review", "needs_review"))
        base = "/api/admin/badcases/" + row["badcase_id"]
        self.call("GET", base, user=2, status=403)
        case = self.call("GET", base, user=3).json()
        change = case["correction_change"]
        self.assertEqual((change["previous_version"], case["correction"]["version"]), (1, 3))
        self.assertEqual(change["previous_answer"], self.quote)
        self.assertEqual([ref["chunk_id"] for ref in change["removed"]], ["public"])
        self.assertEqual(change["added"], [])
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='restricted' WHERE id='public'")
        hidden = self.call("GET", base, user=3).json()["correction_change"]
        self.assertNotIn("previous_answer", hidden)
        self.assertNotIn("removed", hidden)

    def test_combined_review_is_atomic_and_queues_one_sample(self):
        self.correction()
        case = self.call("GET", "/api/admin/badcases", user=3).json()["items"][0]
        base = "/api/admin/badcases/" + case["id"]
        review = {"status": "attributed", "expected_updated_at": case["updated_at"], "cause": "knowledge_missing",
                  "tags": ["期限"], "citations": [self.ref()]}
        body = {"question": "借多久？", "expected_action": "answer", "expected_answer": self.quote,
                "correction_version": 1, "review": review}
        self.call("POST", base+"/evaluation", user=1, status=403, json=body)
        self.call("POST", base+"/evaluation", user=3, status=422, json=body)
        review["note"] = "检查现有资料"
        self.call("POST", base+"/evaluation", user=3, status=422, json={**body, "expected_answer": ""})
        self.call("POST", base+"/evaluation", user=3, status=409, json={**body, "correction_version": 2})
        unchanged = self.call("GET", base, user=3).json()
        self.assertEqual((unchanged["status"], unchanged["note"], unchanged["tags"]), ("pending", "", []))
        result = self.call("POST", base+"/evaluation", user=3, json=body).json()
        self.call("POST", base+"/evaluation", user=3, json=body, status=409)
        updated = self.call("GET", base, user=3).json()
        self.assertEqual((updated["status"], updated["note"], updated["tags"]), ("in_evaluation", review["note"], ["期限"]))
        with self.model() as invoke:
            main.run_initial_evaluations(Event())
            main.run_initial_evaluations(Event())
            invoke.assert_called_once()
        row, = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"]
        self.assertEqual((row["id"], row["initial_state"]), (result["id"], "complete"))

    def test_paused_initial_resumes_once_after_account_kb_and_document_access_return(self):
        sample_id = self.sample()
        def update(sql):
            with db.connect() as conn:
                conn.execute(sql)
            main.run_initial_evaluations(Event())

        with self.model() as invoked:
            update("UPDATE users SET active=0 WHERE id=1")
            update("UPDATE knowledge_bases SET visibility='department',department='财务部' WHERE id='kb'")
            update("UPDATE users SET active=1 WHERE id=1")
            update("UPDATE documents SET department='销售部' WHERE id='public'")
            update("UPDATE users SET department='财务部' WHERE id=1")
            invoked.assert_not_called()
            paused = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"][0]
            self.assertEqual((paused["initial_state"], paused["initial_run_id"]), ("needs_review", None))
            update("UPDATE documents SET department='财务部' WHERE id='public'")
            main.run_initial_evaluations(Event())
            invoked.assert_called_once()
        self.assertEqual(self.counts(), (1, 1))
        current = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"][0]
        self.assertEqual((current["id"], current["initial_state"], current["initial_failures"]),
                         (sample_id, "complete", []))

    def test_initial_report_is_per_sample_and_survives_later_manual_run(self):
        passed, failed = self.sample(), self.sample(4)
        with self.model(side_effect=[SimpleNamespace(text='{"segments":[{"citations":[1],"span":1}]}'),
                                     SimpleNamespace(text='{"segments":[]}')]):
            batch = self.call("POST", "/api/admin/evaluation-runs", user=3, json={"sample_ids": [passed, failed]}).json()
        with self.model():
            self.run_sample(failed)
        self.call("GET", "/api/admin/evaluation-set", user=1, status=403)
        for _ in range(2):
            rows = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"]
            items = {row["id"]: row for row in rows}
            self.assertEqual(items[passed]["initial_failures"], [])
            self.assertEqual(items[failed]["initial_failures"], batch["results"][1]["failure_reasons"])
            self.assertEqual(items[failed]["remediation_stage"], "dispatch")
            self.assertEqual(items[failed]["initial_run_id"], batch["run_id"])
        self.assertEqual(self.counts(), (2, 3))

    def test_initial_outage_escalation_and_recovery(self):
        sample = self.sample()
        with self.model(side_effect=RuntimeError("offline")) as invoke:
            for now in (100, 159, 160, 280):
                with patch.object(main.time, "time", return_value=now):
                    main.run_initial_evaluations(Event())
            self.assertEqual(invoke.call_count, 3)
        row, = self.call("GET", "/api/admin/evaluation-set", user=3, params={"sample_id": sample}).json()["items"]
        self.assertEqual((row["initial_retry_count"], row["initial_due"]), (3, 520))
        path = "/api/closure/deadlines"
        self.assertTrue(any(item["stage"] == "首评服务异常" for item in self.call("GET", path, user=3).json()))
        self.assertFalse(any(item["id"] == sample for item in self.call("GET", path, user=1).json()))
        with self.model(), patch.object(main.time, "time", return_value=520):
            main.run_initial_evaluations(Event())
        self.assertFalse(any(item["id"] == sample for item in self.call("GET", path, user=3).json()))
        self.assertEqual(self.counts(), (1, 1))

    def test_two_workers_recover_expired_claim_and_invoke_model_once(self):
        sample_id = self.sample()
        with db.connect() as conn:
            conn.execute("UPDATE evaluation_samples SET initial_state='running',initial_token='expired',initial_due=0 WHERE id=?",
                         (sample_id,))
        entered, release = Event(), Event()

        def generate(_):
            entered.set()
            if not release.wait(10):
                raise TimeoutError()
            return SimpleNamespace(text='{"segments":[]}')

        with self.model(side_effect=generate) as invoke, ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(main.run_initial_evaluations, Event())
            try:
                self.assertTrue(entered.wait(10))
                pool.submit(main.run_initial_evaluations, Event()).result(timeout=10)
            finally:
                release.set()
            first.result(timeout=10)
            invoke.assert_called_once()
        self.assertEqual(self.counts(), (1, 1))

    def test_manual_first_run_completes_queue_and_fences_stale_worker(self):
        sample_id = self.sample()
        with db.connect() as conn:
            conn.execute("UPDATE evaluation_samples SET initial_state='running',initial_token='old' WHERE id=?", (sample_id,))
        with self.model():
            self.run_sample(sample_id)
            with self.assertRaises(main.HTTPException) as error:
                main.execute_evaluation_run([sample_id], main.SYSTEM_RETEST, single=True, initial_token="old")
            self.assertEqual(error.exception.status_code, 409)
            main.run_initial_evaluations(Event())
        self.assertEqual(self.counts(), (1, 1))

    def test_review_changed_edition_rechecks_scope_and_queues_only_new_version(self):
        sample = self.sample()
        path = "/api/admin/evaluation-set/" + sample
        with db.connect() as conn:
            conn.execute("UPDATE documents SET version=2 WHERE id='public'")
            conn.execute("UPDATE document_chunks SET version=2,chunk_id='edition2' WHERE chunk_id='public'")
        listing = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"][0]
        self.assertIn("更新到版本 2", listing["review_reason"])
        editions = "/api/admin/evaluation-editions"
        self.call("GET", editions, user=1, status=403)
        with db.connect() as conn:
            main.closure.record_alerts(conn, 1000)
            main.closure.record_alerts(conn, 1200)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM closure_alerts WHERE source_id=?", (sample,)).fetchone()[0], 1)
        deadlines = "/api/closure/deadlines"
        notice, = [item for item in self.call("GET", deadlines, user=3).json() if item["id"] == sample]
        self.assertEqual((notice["stage"], notice["owner"]), ("制度换版待复核", "reviewer"))
        self.assertFalse(any(item["id"] == sample for item in self.call("GET", deadlines, user=1).json()))
        edition, = self.call("GET", editions, user=3).json()["items"]
        self.assertEqual((edition["id"], edition["badcase_id"]), (sample, listing["badcase_id"]))
        self.assertEqual([item["chunk_id"] for item in edition["replacements"]], ["edition2"])
        with patch.object(main, "has_ready_docs") as ready:
            main.run_initial_evaluations(Event())
            main.run_initial_evaluations(Event())
            ready.assert_not_called()
        self.call("GET", path + "/review", user=1, status=403)
        draft = self.call("GET", path + "/review", user=3).json()
        self.assertEqual((draft["question"], draft["expected_answer"], draft["citations"]), ("设备借用期限？", self.quote, []))
        self.assertEqual([ref["chunk_id"] for ref in draft["replacements"]], ["edition2"])
        body = dict(question=draft["question"], expected_action="answer", expected_answer=self.quote,
                    correction_version=1, citations=[self.ref("private")])
        self.call("POST", path + "/revise", user=3, json=body, status=422)
        body["citations"] = draft["replacements"]
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=1")
        self.call("POST", path + "/revise", user=3, json=body, status=409)
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=1 WHERE id=1")
        result = self.call("POST", path + "/revise", user=3, json=body).json()
        self.assertEqual(result["version"], 2)
        self.call("POST", path + "/revise", user=3, json=body, status=409)
        with patch.object(main, "has_ready_docs", return_value=False):
            main.run_initial_evaluations(Event())
        self.assertEqual(self.counts(), (1, 1))
        new, old = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"]
        self.assertEqual(old["initial_state"], "superseded")
        self.assertEqual(self.call("GET", editions, user=3).json()["items"], [])
        self.assertFalse(any(item["id"] == sample for item in self.call("GET", deadlines, user=3).json()))
        self.assertEqual((new["id"], new["initial_state"], old["status"]), (result["id"], "complete", "superseded"))

    def test_repeated_runs_append_and_preserve_historical_snapshot(self):
        sample_id = self.sample()
        with self.model():
            first, second = self.run_sample(sample_id), self.run_sample(sample_id)
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(self.counts(), (2, 2))
        with db.connect() as connection:
            connection.execute("DELETE FROM conversations WHERE id='room'")
        # Admin history is an audit snapshot, not a current employee source view.
        detail = self.call("GET", "/api/admin/evaluation-runs/" + first["run_id"], user=3).json()
        self.assertEqual(detail["results"], [first])
        self.assertEqual(self.counts(), (2, 2))

    def test_batch_groups_two_samples_and_metrics_in_one_run(self):
        ids = [self.sample(), self.sample(4)]
        with self.model():
            run = self.call("POST", "/api/admin/evaluation-runs", user=3, json={"sample_ids": ids}).json()
        self.assertEqual(self.counts(), (1, 2))
        self.assertEqual({item["sample_id"] for item in run["results"]}, set(ids))
        self.assertEqual({item["run_id"] for item in run["results"]}, {run["run_id"]})
        self.assertEqual((run["metrics"]["sample_count"], run["metrics"]["action_match_count"]), (2, 2))
        read = self.call("GET", "/api/admin/evaluation-runs/" + run["run_id"], user=3).json()
        self.assertEqual(read["metrics"], run["metrics"])
        self.assertEqual(sorted(read["results"], key=lambda x: x["sample_id"]),
                         sorted(run["results"], key=lambda x: x["sample_id"]))

    def test_model_failure_in_second_question_writes_no_partial_run(self):
        ids = [self.sample(), self.sample(4)]
        with self.model(side_effect=[SimpleNamespace(text='{"segments":[]}'), RuntimeError("model offline")]):
            self.call("POST", "/api/admin/evaluation-runs", user=3, status=502, json={"sample_ids": ids})
        self.assertEqual(self.counts(), (0, 0))

    def test_low_confidence_refusal_reasons_are_retained(self):
        sample_id = self.sample()
        with (self.model(side_effect=lambda _: SimpleNamespace(text='{"segments":[]}')),
              patch.dict(os.environ, {"RAG_CONFIDENCE_ENABLED": "true", "RAG_LOW_CONFIDENCE_ACTION": "refuse"})):
            result = self.run_sample(sample_id)
        self.assertEqual((result["actual_action"], result["confidence"], result["citations"]), ("refuse", "low", []))
        self.assertTrue(result["reason_codes"])
        read = self.call("GET", "/api/admin/evaluation-runs/" + result["run_id"], user=3).json()
        self.assertEqual(read["results"], [result])
        self.assertEqual(read["metrics"]["answer_rate"], 0)

    def test_database_failure_rolls_back_run_and_all_results(self):
        ids = [self.sample(), self.sample(4)]
        with db.connect() as connection:
            connection.execute(f"""CREATE TRIGGER fail_second_result BEFORE INSERT ON evaluation_results
                WHEN NEW.sample_id='{ids[1]}' BEGIN SELECT RAISE(ABORT,'acceptance failure'); END""")
        with self.model(), patch.object(evaluation_history, "save", wraps=evaluation_history.save) as saved:
            self.error_call("/api/admin/evaluation-runs", {"sample_ids": ids})
        saved.assert_called_once()
        self.assertEqual(self.counts(), (0, 0))

    def test_response_encoding_failure_rolls_back_before_success(self):
        sample_id = self.sample()
        with self.model(), patch.object(main, "JSONResponse", side_effect=ValueError("encoding failed")) as encode:
            self.error_call(f"/api/admin/evaluation-set/{sample_id}/run")
        encode.assert_called_once()
        self.assertEqual(self.counts(), (0, 0))

    def test_commit_failure_does_not_return_success_or_keep_rows(self):
        sample_id = self.sample()
        original = db.connect
        reached_commit = []

        @contextmanager
        def failing_commit():
            with original() as connection:
                yield connection
                if connection.in_transaction and connection.execute("SELECT count(*) FROM evaluation_runs").fetchone()[0]:
                    reached_commit.append(True)
                    raise sqlite3.OperationalError("commit fault")

        with self.model(), patch.object(db, "connect", failing_commit):
            self.error_call(f"/api/admin/evaluation-set/{sample_id}/run")
        self.assertEqual(self.counts(), (0, 0))
        self.assertEqual(reached_commit, [True])

    def test_duplicate_sample_ids_are_rejected_and_primary_key_prevents_duplicate_result(self):
        sample_id = self.sample()
        self.call("POST", "/api/admin/evaluation-runs", user=3, status=422,
                  json={"sample_ids": [sample_id, sample_id]})
        with self.model():
            result = self.run_sample(sample_id)
        with self.assertRaises(sqlite3.IntegrityError), db.connect() as connection:
            connection.execute("INSERT INTO evaluation_results SELECT * FROM evaluation_results WHERE run_id=?",
                               (result["run_id"],))
        self.assertEqual(self.counts(), (1, 1))

    def test_read_endpoints_require_current_total_admin(self):
        sample_id = self.sample()
        with self.model():
            result = self.run_sample(sample_id)
        paths = ["/api/admin/evaluation-runs", "/api/admin/evaluation-runs/" + result["run_id"]]
        with db.connect() as connection:
            connection.execute("UPDATE users SET department='财务部',department_admin=1 WHERE id=1")
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 401)
            self.call("GET", path, status=403)
        with db.connect() as connection:
            connection.execute("UPDATE users SET role='user' WHERE id=3")
        for path in paths:
            self.call("GET", path, user=3, status=403)
        self.assertEqual(self.counts(), (1, 1))

    def test_admin_or_owner_change_during_model_prevents_persistence(self):
        for user_id in (3, 1):
            with self.subTest(user_id=user_id):
                with db.connect() as connection:
                    connection.execute("UPDATE users SET active=1 WHERE id IN (1,3)")
                sample_id = self.sample()

                def disabled(_prompt):
                    with db.connect() as connection:
                        connection.execute("UPDATE users SET active=0 WHERE id=?", (user_id,))
                    return SimpleNamespace(text='{"segments":[]}')

                with self.model(side_effect=disabled):
                    self.call("POST", f"/api/admin/evaluation-set/{sample_id}/run", user=3, status=401)
                self.assertEqual(self.counts(), (0, 0))

    def test_history_filters_time_boundaries_pagination_and_not_found(self):
        ids = [self.sample(), self.sample(4)]
        with self.model():
            first, second = self.run_sample(ids[0]), self.run_sample(ids[1])
        with db.connect() as connection:
            for item, stamp in ((first, '2026-01-01T00:00:00.000Z'), (second, '2026-01-02T00:00:00.000Z')):
                connection.execute("UPDATE evaluation_runs SET run_at=? WHERE run_id=?", (stamp, item["run_id"]))
        path = "/api/admin/evaluation-runs"
        page = self.call("GET", path, user=3, params={"limit": 1}).json()
        self.assertTrue(page["has_more"])
        self.assertEqual(page["items"][0]["run_id"], second["run_id"])
        following = self.call("GET", path, user=3, params={"limit": 1, "offset": 1}).json()
        self.assertEqual(following["items"][0]["run_id"], first["run_id"])
        self.assertFalse(following["has_more"])
        filtered = self.call("GET", path, user=3, params={"sample_id": ids[0],
                             "from_time": "2026-01-01T00:00:00Z", "until_time": "2026-01-02T00:00:00Z"}).json()
        self.assertEqual([item["run_id"] for item in filtered["items"]], [first["run_id"]])
        for params in ({"from_time": "2026-01-01"}, {"from_time": "2026-01-02T00:00:00Z", "until_time": "2026-01-01T00:00:00Z"}):
            self.call("GET", path, user=3, status=422, params=params)
        self.call("GET", path + "/not-a-run", user=3, status=404)

    def test_legacy_sqlite_upgrade_is_additive_and_rerunnable(self):
        with db.connect() as connection:
            connection.execute("DROP TABLE evaluation_results")
            connection.execute("DROP TABLE evaluation_runs")
            before = [tuple(row) for row in connection.execute("SELECT * FROM badcases")]
            users = [tuple(row) for row in connection.execute("SELECT * FROM users")]
        db.init()
        db.init()
        with db.connect() as connection:
            evaluation_history.require_schema(connection)
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM badcases")], before)
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM users")], users)
        self.assertEqual(self.counts(), (0, 0))

    def test_mysql_upgrade_uses_fresh_schema_with_unique_result_and_run_foreign_key(self):
        runs, results = migrate_evaluation_history_mysql.statements()
        self.assertIn("CREATE TABLE IF NOT EXISTS `evaluation_runs`", runs)
        self.assertIn("PRIMARY KEY (`run_id`,`sample_id`)", results)
        self.assertIn("REFERENCES `evaluation_runs` (`run_id`)", results)


if __name__ == "__main__":
    unittest.main()

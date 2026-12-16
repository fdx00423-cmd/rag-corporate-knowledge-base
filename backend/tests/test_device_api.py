import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

import main
import db
import environment_security
from env_test_support import body_bytes


USER = {"id": 7, "username": "device", "role": "employee", "department": "研发部", "token_version": 1}


def done_event(content="出差前需在系统提交申请，审批通过后订票。", citations=None, confidence=None):
    return main.sse("done", {
        "id": "msg-1",
        "content": content,
        "citations": citations if citations is not None else [
            {"number": 1, "filename": "差旅管理办法.md", "location": "第三章 出行申请",
             "excerpt": "原文片段", "chunk_id": "c1", "document_id": "d1", "version": 1},
        ],
        "citation_status": "verified",
        "confidence": confidence if confidence is not None else {"level": "high", "score": 88, "raw_score": 0.9},
        "disposition": "answer",
    })


class ParseFramesTests(unittest.TestCase):
    def test_single_frame(self):
        frames = main.parse_sse_frames(main.sse("start", {"id": "a1"}))
        self.assertEqual(frames, [("start", {"id": "a1"})])

    def test_multiple_frames_in_one_chunk(self):
        chunk = main.sse("progress", {"message": "检索"}) + main.sse("done", {"id": "a1"})
        self.assertEqual(main.parse_sse_frames(chunk), [
            ("progress", {"message": "检索"}),
            ("done", {"id": "a1"}),
        ])

    def test_crlf_and_missing_data(self):
        self.assertEqual(main.parse_sse_frames("event: ping\r\n\r\n"), [("ping", None)])

    def test_trailing_and_leading_blank_blocks(self):
        chunk = "\n\n" + main.sse("done", {"id": "a1"}) + "\n\n"
        self.assertEqual(main.parse_sse_frames(chunk), [("done", {"id": "a1"})])

    def test_invalid_json_does_not_raise(self):
        self.assertEqual(main.parse_sse_frames("event: done\ndata: {not json}\n\n"), [("done", None)])


class AnswerPayloadTests(unittest.TestCase):
    def setUp(self):
        self.turn = {"conversation_id": "conv-1"}
        self.answer = {
            "id": "msg-1",
            "content": "短答案",
            "citations": [{"number": 1, "filename": "a.md", "location": "L1", "excerpt": "x" * 500}],
            "citation_status": "verified",
            "confidence": {"level": "high", "score": 88, "raw_score": 0.91, "reason_codes": ["ok"]},
            "disposition": "answer",
        }

    def test_compact_shape(self):
        payload = main.device_answer_payload(self.turn, self.answer, 12.5, 1200)
        self.assertEqual(payload["conversation_id"], "conv-1")
        self.assertEqual(payload["message_id"], "msg-1")
        self.assertEqual(payload["answer"], "短答案")
        self.assertFalse(payload["truncated"])
        self.assertEqual(payload["confidence"], {"level": "high", "score": 88})
        self.assertEqual(payload["citations"], [{"number": 1, "filename": "a.md", "location": "L1"}])
        self.assertEqual(payload["elapsed_ms"], 12.5)

    def test_citation_payload_is_stripped(self):
        """A device must not receive excerpts, locators or urls."""
        payload = main.device_answer_payload(self.turn, self.answer, 1.0, 1200)
        self.assertEqual(set(payload["citations"][0]), {"number", "filename", "location"})

    def test_truncation_adds_ellipsis(self):
        payload = main.device_answer_payload(self.turn, {**self.answer, "content": "答" * 50}, 1.0, 10)
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["answer"], "答" * 10 + "…")

    def test_missing_fields_tolerated(self):
        payload = main.device_answer_payload({"conversation_id": "c"}, {}, 0.0, 100)
        self.assertEqual(payload["answer"], "")
        self.assertEqual(payload["citations"], [])
        self.assertEqual(payload["confidence"], {"level": None, "score": None})

    def test_citation_list_is_capped(self):
        citations = [{"number": i, "filename": f"{i}.md", "location": "L"} for i in range(30)]
        payload = main.device_answer_payload(self.turn, {**self.answer, "citations": citations}, 1.0, 1200)
        self.assertEqual(len(payload["citations"]), main.DEVICE_CITATION_LIMIT)


class MaxCharsTests(unittest.TestCase):
    def test_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEVICE_ANSWER_MAX_CHARS", None)
            self.assertEqual(main.device_answer_max_chars(), main.DEVICE_ANSWER_MAX_CHARS_DEFAULT)

    def test_clamped_to_sane_bounds(self):
        with patch.dict(os.environ, {"DEVICE_ANSWER_MAX_CHARS": "5"}):
            self.assertEqual(main.device_answer_max_chars(), 200)
        with patch.dict(os.environ, {"DEVICE_ANSWER_MAX_CHARS": "999999"}):
            self.assertEqual(main.device_answer_max_chars(), 4000)

    def test_garbage_falls_back(self):
        with patch.dict(os.environ, {"DEVICE_ANSWER_MAX_CHARS": "many"}):
            self.assertEqual(main.device_answer_max_chars(), main.DEVICE_ANSWER_MAX_CHARS_DEFAULT)


class DeviceEndpointTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db,'DATA',Path(directory)))
        self.enterContext(patch.dict(os.environ,JWT_SECRET='device-api-unit-test-secret-'*3,KB_SQL_BACKEND='sqlite'))
        db.init()
        self.device_id = 'a'*32
        with db.connect() as connection:
            connection.execute("INSERT INTO users(id,username,password_hash,role,department,token_version) VALUES(7,'device','unused','user','研发部',1)")
            connection.execute("INSERT INTO environment_devices(id,name,location,mode,temperature_limit,humidity_limit,hold_seconds) VALUES(?,'test','test','live',30,70,0)",(self.device_id,))
            self.key = environment_security.issue(connection,self.device_id,7)['device_key']
        self.http = TestClient(main.app)
        original_request = self.http.request
        def signed(method,path,**kwargs):
            if path == '/api/device/ask':
                body = body_bytes(kwargs.pop('json'))
                kwargs['content'] = body
                kwargs['headers'] = {'Content-Type':'application/json',**(kwargs.get('headers') or {}),
                    **environment_security.signing_headers(self.key,self.device_id,method,path,body)}
            return original_request(method,path,**kwargs)
        self.http.request = signed
        self._patchers = []
        self.addCleanup(self._teardown)
        main.app.dependency_overrides[main.current_user] = lambda: USER
        self._patch(main, "device_conversation", return_value="conv-1")
        self._patch(main, "begin_answer_turn", return_value={"conversation_id": "conv-1"})

    def _teardown(self):
        for patcher in reversed(self._patchers):
            patcher.stop()
        main.app.dependency_overrides.clear()
        self.http.close()

    def _patch(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        self._patchers.append(patcher)
        return patcher.start()

    def use_events(self, *chunks):
        async def events():
            for chunk in chunks:
                yield chunk
        self._patch(main, "answer_events", return_value=events())

    def test_ask_returns_compact_answer(self):
        self.use_events(main.sse("progress", {"message": "检索"}),
                        main.sse("start", {"id": "msg-1"}), done_event())
        response = self.http.post("/api/device/ask", json={"kb_id": "kb1", "question": " 出差怎么申请 "})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["answer"], "出差前需在系统提交申请，审批通过后订票。")
        self.assertEqual(body["conversation_id"], "conv-1")
        self.assertEqual(body["citations"][0]["filename"], "差旅管理办法.md")
        self.assertIn("elapsed_ms", body)

    def test_question_is_stripped_before_use(self):
        self.use_events(done_event())
        self.http.post("/api/device/ask", json={"kb_id": "kb1", "question": "  出差怎么申请  "})
        turn_payload = main.begin_answer_turn.call_args[0][1]
        self.assertEqual(turn_payload.content, "出差怎么申请")

    def test_existing_conversation_is_forwarded(self):
        self.use_events(done_event())
        self.http.post("/api/device/ask",
                       json={"kb_id": "kb1", "question": "q", "conversation_id": "conv-9"})
        self.assertEqual(main.device_conversation.call_args[0][2], "conv-9")

    def test_error_event_becomes_502(self):
        self.use_events(main.sse("error", {"message": "回答生成失败，请检查模型配置或稍后重试。"}))
        response = self.http.post("/api/device/ask", json={"kb_id": "kb1", "question": "q"})
        self.assertEqual(response.status_code, 502)
        self.assertIn("回答生成失败", response.json()["detail"])

    def test_missing_kb_access_returns_404(self):
        main.device_conversation.side_effect = main.HTTPException(404, "知识库不可用")
        response = self.http.post("/api/device/ask", json={"kb_id": "nope", "question": "q"})
        self.assertEqual(response.status_code, 404)

    def test_empty_question_rejected(self):
        response = self.http.post("/api/device/ask", json={"kb_id": "kb1", "question": "   "})
        self.assertEqual(response.status_code, 422)

    def test_requires_authentication(self):
        main.app.dependency_overrides.clear()
        response = self.http.post("/api/device/ask", json={"kb_id": "kb1", "question": "q"})
        self.assertIn(response.status_code, (401, 403))


class StreamContractTests(unittest.TestCase):
    def test_stream_still_delegates_to_answer_events(self):
        """The SSE route must keep the same generator, wrapped in a streaming response."""
        sent = {"turn": None}

        def fake_begin(conversation_id, payload, user):
            sent["turn"] = (conversation_id, payload.content)
            return {"conversation_id": conversation_id}

        async def fake_events(turn, user):
            yield main.sse("done", {"id": "m"})

        with patch.object(main, "begin_answer_turn", fake_begin), \
                patch.object(main, "answer_events", fake_events):
            response = main.stream("conv-1", main.Question(content="q"), USER)
        self.assertEqual(sent["turn"], ("conv-1", "q"))
        self.assertEqual(response.media_type, "text/event-stream")
        self.assertEqual(response.headers["cache-control"], "no-cache")


if __name__ == "__main__":
    unittest.main()

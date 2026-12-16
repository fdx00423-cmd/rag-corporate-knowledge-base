import asyncio
import json
import logging
import sqlite3
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from anyio import CancelScope
from fastapi import HTTPException

import db
import main
import test_cache


class StreamCleanupTests(unittest.TestCase):
    quote = test_cache.CacheTests.quote
    question = test_cache.CacheTests.question
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call

    def room(self):
        return self.call("POST", "/api/conversations", status=201, json={"kb_id": "kb"}).json()["id"]

    def stream(self, room):
        return main.stream(room, main.Question(content=self.question), {"id": 1, "token_version": 0}).body_iterator

    async def answer_id(self, body):
        start = await anext(body)
        return json.loads(start.split("data: ", 1)[1])["id"]

    def state(self, answer):
        with db.connect() as connection:
            row = connection.execute("""
                SELECT m.status,e.state,e.disposition,e.reason_codes
                FROM messages m JOIN confidence_events e ON e.message_id=m.id
                WHERE m.id=?
            """, (answer,)).fetchone()
        return tuple(row)

    def test_R01_cleanup_keeps_event_loop_available(self):
        room = self.room()
        real_connect = db.connect
        cleanup_finished = threading.Event()

        @contextmanager
        def slow_connect():
            time.sleep(0.25)
            with real_connect() as connection:
                yield connection
            cleanup_finished.set()

        async def scenario():
            body = self.stream(room)
            answer = await self.answer_id(body)

            async def other_turn_heartbeat():
                await asyncio.sleep(0.01)
                return not cleanup_finished.is_set()

            with patch.object(db, "connect", slow_connect):
                heartbeat = asyncio.create_task(other_turn_heartbeat())
                await asyncio.sleep(0)
                await body.aclose()
                self.assertTrue(await heartbeat, "heartbeat ran only after database cleanup")
            self.assertEqual(self.state(answer)[:3], ("failed", "cancelled", "cancelled"))

        asyncio.run(scenario())

    def test_cancel_scope_does_not_interrupt_cleanup(self):
        room = self.room()

        async def scenario():
            body = self.stream(room)
            answer = await self.answer_id(body)
            with CancelScope() as scope:
                scope.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await body.athrow(asyncio.CancelledError("client cancelled"))
            self.assertEqual(self.state(answer)[:3], ("failed", "cancelled", "cancelled"))

        asyncio.run(scenario())

    def test_N1_cleanup_error_does_not_replace_original_exception_and_is_logged(self):
        for error_type in (GeneratorExit, asyncio.CancelledError):
            with self.subTest(error_type=error_type):
                room = self.room()

                async def scenario():
                    body = self.stream(room)
                    answer = await self.answer_id(body)
                    with patch.object(db, "connect", side_effect=sqlite3.OperationalError("database down")):
                        with self.assertLogs(main.log, level=logging.WARNING) as logs:
                            with self.assertRaises(error_type) as raised:
                                await body.athrow(error_type("client closed"))
                    self.assertEqual(str(raised.exception), "client closed")
                    record = next(message for message in logs.output if "stream_cleanup_failed" in message)
                    self.assertIn(f"conversation_id={room}", record)
                    self.assertIn(f"answer_message_id={answer}", record)
                    self.assertIn("error_type=OperationalError", record)
                    self.assertEqual(self.state(answer)[:2], ("streaming", "pending"))

                asyncio.run(scenario())

    def test_background_recovery_retries_after_rollback_without_another_question(self):
        room = self.room()
        _, answer, _ = main.start_turn(room, 1, self.question, main.confidence.Settings())
        with patch.dict(main.failed_stream_cleanups, {}, clear=True):
            def tick():
                stop = threading.Event()
                with patch.object(stop, "wait", side_effect=[False, True]):
                    main.stream_cleanup_worker(stop)
            with patch.object(main.confidence_store, "close", side_effect=sqlite3.OperationalError("offline")):
                main.close_stream_turn(room, answer, "failed", "generation_failed", True)
                tick()
                self.assertEqual(self.state(answer)[:2], ("streaming", "pending"))
                self.assertIn(room, main.failed_stream_cleanups)
            tick()
            tick()
            self.assertEqual(self.state(answer)[:2], ("failed", "failed"))
            self.assertNotIn(room, main.failed_stream_cleanups)
            with db.connect() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM answer_freshness WHERE answer_message_id=?",
                                              (answer,)).fetchone()[0], 1)

    def test_background_cleanup_cannot_close_graph_or_newer_turn(self):
        room, published = self.ask()
        _, active, _ = main.start_turn(room, 1, self.question, main.confidence.Settings())
        graph = self.room()
        _, checkpoint, _ = main.start_turn(graph, 1, self.question, main.confidence.Settings(), checkpointed=True)
        pending = {key: (answer, "cancelled", "request_cancelled", False)
                   for key, answer in [(room, published["id"]), (graph, checkpoint)]}
        stop = threading.Event()
        with patch.dict(main.failed_stream_cleanups, pending, clear=True), patch.object(stop, "wait", side_effect=[False, True]):
            main.stream_cleanup_worker(stop)
            self.assertFalse(main.failed_stream_cleanups)
        self.assertEqual(self.state(published["id"])[:2], ("done", "scored"))
        for answer in (active, checkpoint):
            self.assertEqual(self.state(answer)[:2], ("streaming", "pending"))

    def test_N1b_next_ordinary_turn_recovers_only_the_failed_cleanup(self):
        room = self.room()

        async def scenario():
            previous = self.stream(room)
            old_answer = await self.answer_id(previous)
            with self.assertRaises(HTTPException) as conflict:
                self.stream(room)
            self.assertEqual(conflict.exception.status_code, 409)
            self.assertEqual(self.state(old_answer)[:2], ("streaming", "pending"))

            with patch.object(main.confidence_store, "close", side_effect=sqlite3.OperationalError("write failed")):
                try:
                    await previous.aclose()
                except sqlite3.OperationalError:
                    pass  # Exercise the next request independently of N1.
                self.assertEqual(self.state(old_answer)[:2], ("streaming", "pending"))
                with self.assertRaises(sqlite3.OperationalError):
                    self.stream(room)
                self.assertEqual(self.state(old_answer)[:2], ("streaming", "pending"))

            next_turn = self.stream(room)
            new_answer = await self.answer_id(next_turn)
            self.assertNotEqual(new_answer, old_answer)
            self.assertEqual(self.state(old_answer), ("failed", "cancelled", "cancelled", '["request_cancelled"]'))
            self.assertEqual(self.state(new_answer)[:2], ("streaming", "pending"))
            await next_turn.aclose()

        asyncio.run(scenario())

    def test_graph_and_published_answer_are_not_reclaimed(self):
        graph_room = self.room()
        _, graph_answer, _ = main.start_turn(
            graph_room, 1, self.question, main.confidence.Settings(), checkpointed=True,
        )
        with self.assertRaises(HTTPException) as conflict:
            self.stream(graph_room)
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertEqual(self.state(graph_answer)[:2], ("streaming", "pending"))

        room, published = self.ask()
        scored = self.state(published["id"])
        self.assertEqual(scored[:2], ("done", "scored"))

        async def scenario():
            next_turn = self.stream(room)
            await self.answer_id(next_turn)
            await next_turn.aclose()

        asyncio.run(scenario())
        self.assertEqual(self.state(published["id"]), scored)

    ask = test_cache.CacheTests.ask

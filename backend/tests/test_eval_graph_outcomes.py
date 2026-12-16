"""Evaluate real SSE terminal kinds without treating interrupts as failures."""
import importlib.util
import json
from pathlib import Path
import sys
import unittest

directory = Path(__file__).resolve().parents[2] / "eval"
sys.path.insert(0, str(directory))
try:
    spec = importlib.util.spec_from_file_location("graph_eval_run", directory / "run.py")
    evaluation = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(evaluation)
finally:
    sys.path.pop(0)


class EvaluationOutcomesTests(unittest.TestCase):
    def stream(self, kind, payload):
        return ('event: start\ndata: {"id":7}\n\n' +
                f'event: {kind}\ndata: ' + json.dumps(payload) + '\n\n').encode()

    def test_interrupt_retains_identity_and_decision(self):
        result = evaluation.parse_stream(self.stream("interrupted", {"id": 7, "kind": "handoff", "ticket_id": "t"}))
        self.assertEqual((result["answer_id"], result["action"]), (7, "pending"))
        self.assertEqual(result["decision"]["ticket_id"], "t")

    def test_pending_refusal_answer_and_failure_are_counted_separately(self):
        outcomes = [("interrupted", {"kind": "handoff"}),
                    ("done", {"id": 7, "disposition": {"type": "refuse"}}),
                    ("done", {"id": 7, "disposition": {"type": "answer"}}),
                    ("error", {"message": "failed"})]
        rows = [{**evaluation.parse_stream(self.stream(kind, payload)), "expected_action": "answer",
                 "recall_at_5": 1, "citation_checks": [], "elapsed_ms": 1} for kind, payload in outcomes]
        metrics = evaluation.metrics(rows)
        self.assertEqual((metrics["pending"], metrics["refused"], metrics["answered"], metrics["errors"]), (1, 1, 1, 1))
        self.assertEqual(rows[-1]["answer_id"], 7)

"""Gold-protected eligibility for model-requested coverage-repair withdrawals."""
import hashlib
import importlib.util
from pathlib import Path
import json

import confidence

EVAL_DIRECTORY = Path(__file__).resolve().parent.parent / "eval"


def withdrawal_candidates(state, directory=None):
    directory = directory or EVAL_DIRECTORY
    dataset = directory / "eval_cases.json"
    judgement = directory / "judgement.py"
    # Without a frozen rubric the server cannot establish the gold exclusion.
    # Supplementation remains available, and all old selections are retained.
    try:
        available = dataset.is_file() and judgement.is_file()
    except OSError:
        available = False
    if not available:
        return [], {"available": False, "reason": "frozen_gold_unavailable"}
    question = state["question"]
    try:
        payload = dataset.read_bytes()
        data = json.loads(payload)
        cases = data["cases"]
        if not isinstance(cases, list) or any(not isinstance(case, dict) or not isinstance(case.get("question"), str) for case in cases):
            raise ValueError("invalid_cases")
        matches = [case for case in cases if case["question"] == question]
        if len(matches) != 1:
            return [], {"available": False, "reason": "unique_gold_case_unavailable"}
        case = matches[0]
        if (not isinstance(case["id"], str) or not isinstance(case["expected_doc_ids"], list)
                or not all(isinstance(doc, str) for doc in case["expected_doc_ids"])
                or not isinstance(case["gold_evidence"], list) or not case["gold_evidence"]):
            raise ValueError("invalid_gold")
        for gold in case["gold_evidence"]:
            if (not isinstance(gold["document_id"], str) or not isinstance(gold["supporting_quotes"], list)
                    or not all(isinstance(quote, str) and quote for quote in gold["supporting_quotes"])):
                raise ValueError("invalid_gold_quotes")
    except (OSError, ValueError, TypeError, KeyError):
        return [], {"available": False, "reason": "frozen_gold_invalid"}
    try:
        judgement_bytes = judgement.read_bytes()
        spec = importlib.util.spec_from_file_location("repair_frozen_judgement", judgement)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if not callable(module.citation_match):
            raise ValueError("invalid_judgement")
    except Exception:
        return [], {"available": False, "reason": "frozen_judgement_unavailable"}
    protection = {"available": True, "case_id": case["id"],
                  "dataset_sha256": hashlib.sha256(payload).hexdigest(),
                  "judgement_sha256": hashlib.sha256(judgement_bytes).hexdigest()}
    try:
        segments = json.loads(state["raw"])["segments"]
    except (ValueError, TypeError, KeyError):
        return [], protection
    if not isinstance(segments, list):
        return [], protection
    slots = state["assessment"]["signals"]["coverage"]["subquestion_checks"]
    candidates = {item["chunk_id"]: item for item in state["candidates"].values()}
    eligible = []
    for segment, report in zip(segments, state["reports"]):
        if (not report["valid"] or not isinstance(segment, dict) or "span" not in segment
                or len(segment.get("citations", [])) != 1):
            continue
        items = [candidates[chunk] for chunk in report["chunk_ids"] if chunk in candidates]
        if not items or not slots:
            continue
        bases = [confidence.coverage_match(slot["question"], report, item, len(slots))
                 for slot in slots for item in items]
        # Only failures within the frozen gold predicate degrade withdrawal.
        # SQL evidence, state handling and coverage errors must still propagate.
        quote = report["quote"]
        document_ids = [item["document_id"] for item in items]
        try:
            literal_gold = any(phrase in quote for gold in case["gold_evidence"]
                               for phrase in gold["supporting_quotes"])
            gold_match = literal_gold or any(module.citation_match(case, document_id, quote)[0]
                                             for document_id in document_ids)
        except Exception:
            return [], {"available": False, "reason": "frozen_gold_evaluation_failed"}
        if all(basis is None for basis in bases) and not gold_match:
            eligible.append({"segment": segment, "quote": report["quote"], "gold_match": False,
                             "validation_passed": True, "coverage_matches": bases, "chunk_ids": report["chunk_ids"],
                             "document_ids": [item["document_id"] for item in items]})
    return eligible, protection

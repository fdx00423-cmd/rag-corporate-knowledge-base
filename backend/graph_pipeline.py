"""Checkpointed orchestration for the parallel question-answering stream."""

import json
import logging
import math
import os
from copy import deepcopy
from contextlib import asynccontextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Callable, TypedDict

import aiosqlite
from fastapi.concurrency import run_in_threadpool
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.errors import GraphInterrupt
from langgraph.types import interrupt

import confidence
import db
import question_memory
import rag
import ontology_retrieval
import request_timing

log = logging.getLogger(__name__)
NODES = ("retrieve", "rerank", "select", "generate", "validate", "assess", "publish")
_active_runs: set[str] = set()
_runs_lock = Lock()


class TurnState(TypedDict, total=False):
    department_handoff: bool
    conversation_id: str
    answer_id: int
    kb_id: str
    scope: list
    question: str
    recent: list
    intent: str | None
    settings: dict
    round: int
    rewrite: bool
    rewrite_trace: list
    rewrite_options: dict
    rewrite_queries: list
    rewrite_index: int
    candidate_pool: dict
    publishable_attempt: dict
    repair_options: dict
    repair_round: int
    repair: bool
    repair_targets: list
    repair_trace: list
    repair_pending: bool
    repair_kept_all_raw: str
    repair_withdrawals_active: bool
    repair_rollback: bool
    repair_previous_raw: str
    repair_rollback_attempted: bool
    cutoff: float
    trace: dict | None
    query: str
    inherited: bool
    candidates: dict
    retrieval_checks: list
    generation_context: dict
    raw: str
    account: dict
    content: str
    citation_status: str
    reports: list
    assessment: dict | None
    event_id: str
    human_reply: dict
    answer: dict | None
    stage: str
    summary: dict


@dataclass(frozen=True)
class TurnContext:
    user: dict
    has_ready_docs: Callable
    retrieve: Callable
    prepare_evidence: Callable
    generate: Callable
    validate: Callable
    publish: Callable
    handoff: Callable
    repair: Callable | None = None
    evidence_choices: Callable | None = None


def thread_id(conversation_id, answer_id):
    return f"{conversation_id}:{answer_id}"


def config(thread):
    return {"configurable": {"thread_id": thread}}


def start_run(thread):
    # The app's lifespan holds the process lock for this data directory.
    with _runs_lock:
        if thread in _active_runs:
            return False
        _active_runs.add(thread)
        return True


def end_run(thread):
    with _runs_lock:
        _active_runs.remove(thread)


@asynccontextmanager
async def open_graph(*, readonly=False):
    path = db.DATA / "graph_checkpoints.sqlite3"
    database = path.as_uri() + "?mode=ro" if readonly else path
    async with aiosqlite.connect(database, uri=readonly, timeout=10) as connection:
        serializer = JsonPlusSerializer(allowed_msgpack_modules=[("freshness", "DependencySnapshot")])
        saver = AsyncSqliteSaver(connection, serde=serializer)
        if readonly:
            # A writable invocation already initialized the schema.
            saver.is_setup = True
        yield builder.compile(checkpointer=saver)


def rewrite_options():
    flag = os.getenv("KB_REWRITE_ENABLED", "false").strip().lower()
    if flag not in {"true", "false", "1", "0"}:
        raise ValueError("KB_REWRITE_ENABLED must be true or false")
    rounds = int(os.getenv("KB_REWRITE_MAX_ROUNDS", "1"))
    if rounds not in (0, 1):
        raise ValueError("KB_REWRITE_MAX_ROUNDS must be 0 or 1")
    return {"enabled": flag in {"true", "1"}, "max_rounds": rounds}


def repair_options():
    flag = os.getenv("KB_COVERAGE_REPAIR_ENABLED", "false").strip().lower()
    if flag not in {"true", "false", "1", "0"}:
        raise ValueError("KB_COVERAGE_REPAIR_ENABLED must be true or false")
    rounds = int(os.getenv("KB_COVERAGE_REPAIR_MAX_ROUNDS", "1"))
    if rounds not in (0, 1):
        raise ValueError("KB_COVERAGE_REPAIR_MAX_ROUNDS must be 0 or 1")
    return {"enabled": flag in {"true", "1"}, "max_rounds": rounds}


async def write_initial_checkpoint(graph, config, state):
    state = {"round": 0, "rewrite": False, "rewrite_trace": [], "rewrite_options": rewrite_options(),
             "repair_round": 0, "repair": False, "repair_trace": [], "repair_pending": False, "repair_options": repair_options(), **state}
    await graph.aupdate_state(config, state, as_node=START)


async def retrieve_node(state, runtime):
    get_stream_writer()("正在检索资料…")
    services = runtime.context
    candidates, checks, generation_context = {}, [], {}
    trace = state["trace"]
    query, inherited = question_memory.expand(state["question"], state["recent"])
    if not inherited and state["settings"]["enabled"]:
        query, inherited = confidence.resolve_query(query, state["recent"])
    elif not inherited and state["recent"] and len(query) < 30:
        query = f'{state["recent"][-1]["content"][:200]}\n{query}'
    if not state["intent"] and await run_in_threadpool(services.has_ready_docs, state["kb_id"], services.user):
        with request_timing.measure("embedding_ms", calls="embedding_calls"):
            vector = await rag.embeddings().aembed_query(query)
        with request_timing.measure("retrieval_total_ms"):
            candidates, checks = await run_in_threadpool(
                services.retrieve, state["kb_id"], services.user, vector, trace, generation_context, query,
                **confidence.Settings(**state["settings"]).retrieval_options(state["question"]),
            )
    if trace and "role" in trace:
        trace["role"] = str(trace["role"])
    return {
        "candidate_pool": deepcopy(candidates),
        "query": query, "inherited": inherited, "candidates": candidates, "retrieval_checks": checks,
        "trace": trace, "generation_context": generation_context,
        "summary": {"candidate_count": len(candidates), "filtered_count": len(checks)},
    }


async def rerank_node(state, runtime):
    candidates = state["candidates"]
    if state["settings"]["enabled"] or state["trace"] is not None or ontology_retrieval.path_marker(candidates):
        candidates = await run_in_threadpool(confidence.rerank, candidates, state["query"], state["cutoff"])
    return {"candidates": candidates, "summary": {"evidence_numbers": list(candidates)}}


def annotate_trace(trace, candidates, selected):
    ranks = {item["chunk_id"]: (number, item["rerank"]) for number, item in candidates.items()}
    model_chunks = {item["chunk_id"] for item in selected.values()}
    steps = {item["chunk_id"]:item["_ontology_step"] for item in candidates.values() if "_ontology_step" in item}
    for entry in [*trace["recalled"],*trace.get('workflow_context',{}).get('recalled',[])]:
        rank, score = ranks.get(entry["chunk_id"], (None, None))
        if entry["chunk_id"] in steps:
            entry["ontology_step"] = steps[entry["chunk_id"]]
        entry.update(rerank_rank=rank, rerank_score=score, in_model=entry["chunk_id"] in model_chunks)


async def select_node(state, runtime):
    candidates, trace = state["candidates"], state["trace"]
    current = question_memory.current_request(state["question"], state["query"], state["inherited"])
    field_options = {'field_pool':candidates} if state["settings"].get("field_binding_enabled") else {}
    selected = runtime.context.prepare_evidence(confidence.select_evidence(candidates, question=current), current,
                                                state["inherited"], **field_options)
    if trace is not None:
        annotate_trace(trace, candidates, selected)
    return {"candidates": selected, "trace": trace, "summary": {"evidence_numbers": list(selected)}}


async def generate_node(state, runtime):
    candidates = state["candidates"]
    has_spans = bool(candidates) and (not state["settings"].get("field_binding_enabled") or
                                     any(item["choices"] for item in candidates.values()))
    if state["intent"] or has_spans:
        progress = "正在生成回复…" if state["intent"] else "正在整理原文证据…"
        get_stream_writer()(progress)
        result = await runtime.context.generate(state, runtime.context.user)
    else:
        result = {"raw": ""}
    return {**result, "summary": {"model_called": state["intent"] != "account" and bool(state["intent"] or has_spans),
                                  "output_length": len(result["raw"])}}


async def validate_node(state, runtime):
    get_stream_writer()("正在核验引用…")
    if state["intent"]:
        return {"content": state["raw"], "citation_status": "conversational", "reports": [],
                "summary": {"citation_status": "conversational", "accepted_segments": [], "discarded_segments": []}}
    content, _, status, checks, reports = await run_in_threadpool(
        runtime.context.validate, state, runtime.context.user,
    )
    accepted = [{"segment": index, "chunk_ids": report["chunk_ids"]}
                for index, report in enumerate(reports, 1) if report["valid"]]
    discarded = [index for index, report in enumerate(reports, 1) if not report["valid"]]
    return {"content": content, "citation_status": status, "reports": reports,
            "summary": {"citation_status": status, "accepted_segments": accepted, "discarded_segments": discarded,
                        "check_failures": [{"evidence_number": number, "reason": reason}
                                           for number, _, reason in checks if reason]}}


def assess_answer(question, query, inherited, candidates, reports, status, settings):
    accepted = [report for report in reports if report["valid"]]
    assessment = confidence.assess(question, query, inherited, candidates, accepted, status, settings)
    if "ontology" in assessment["signals"]:
        rejection = next((r.get("ontology_rejection") for r in reports if r.get("ontology_rejection")), None)
        if rejection:
            assessment["signals"]["ontology"]["status"] = rejection
    assessment["signals"]["consistency"]["discarded_segments"] = len(reports) - len(accepted)
    rejected = [dict(proof, selected_quote=report.get('quote',''))
                for report in reports for proof in report.get('temporal_rejections', [])]
    as_of = settings.temporal_policy
    if settings.temporal_anchor:
        points = sorted({item['_temporal_point'] for item in candidates.values() if item.get('_temporal_point')})
        as_of = settings.temporal_anchor['point'] or (points[0] if len(points) == 1 else None)
        assessment['signals']['temporal_applicability'] = dict(anchor=settings.temporal_anchor, selected_points=points)
    if settings.temporal_policy:
        assessment['signals']['temporal_guard'] = dict(version=confidence.temporal_evidence.VERSION,
                                                       as_of=as_of, rejected=rejected)
        coverage = assessment['signals']['coverage']
        if rejected and coverage['covered_slots'] < coverage['requested_slots']:
            # A stale fragment cannot be used to justify a partial publication.
            code = 'temporal_coverage_gap'
            assessment['score'] = min(assessment['raw_score'], settings.medium - 1)
            assessment['level'] = 'low'
            assessment['gates'].append(code)
            assessment['reason_codes'].append(code)
            assessment['reasons'].append(confidence.REASONS[code])
            assessment['signals']['gate_policy']['hard'].append(code)
    return assessment


REWRITE_TRIGGERS = frozenset({"missing_evidence", "incomplete_coverage", "weak_retrieval", "weak_rerank"})
REWRITE_BLOCKERS = frozenset({"ontology_incomplete", "ambiguous_query", "scope_mismatch", "conflicting_evidence",
                              "missing_answer_detail", "invalid_citation", "ambiguous_candidates"})


def should_rewrite(state, assessment):
    options = state.get("rewrite_options", {})
    codes = set(assessment.get("gates", ())) | set(assessment.get("reason_codes", ()))
    return (options.get("enabled", False) and state.get("round", 0) < min(1, options.get("max_rounds", 1))
            and bool(codes & REWRITE_TRIGGERS)
            and not codes & REWRITE_BLOCKERS and not state.get("human_reply"))


def rewrite_queries(state, assessment):
    checks = assessment.get("signals", {}).get("coverage", {}).get("subquestion_checks", [])
    slots = [check["question"] for check in checks
             if check.get("covered") is False and isinstance(check.get("question"), str) and check["question"].strip()]
    # query already includes resolved follow-up context. Keep the complete request
    # for generation and scoring, while searching its uncovered slots individually.
    return confidence.unique_questions([*(slots or confidence.question_topics(state["query"])), state["query"]])


def merge_candidates(candidates, additions):
    by_chunk = {item["chunk_id"]: dict(item) for item in candidates.values()}
    for item in additions.values():
        previous = by_chunk.get(item["chunk_id"])
        distance = item.get("distance")
        old_distance = previous.get("distance") if previous else None
        if previous is None or (distance is not None and math.isfinite(distance)
                                and (old_distance is None or not math.isfinite(old_distance) or distance < old_distance)):
            by_chunk[item["chunk_id"]] = dict(item)
    return {number: {**item, "number": number} for number, item in enumerate(by_chunk.values(), 1)}


async def rewrite_node(state, runtime):
    if state["round"] > 1:
        return {"rewrite_index": len(state["rewrite_queries"]), "summary": {"skipped": "round_budget"}}
    index = state["rewrite_index"]
    query = state["rewrite_queries"][index]
    get_stream_writer()("正在补充检索资料…")
    subtrace = {"retrieved": False, "recalled": [], "scope": {}} if state["trace"] is not None else None
    context = {}
    with request_timing.measure("embedding_ms", calls="embedding_calls"):
        vector = await rag.embeddings().aembed_query(query)
    with request_timing.measure("retrieval_total_ms"):
        found, checks = await run_in_threadpool(
            runtime.context.retrieve, state["kb_id"], runtime.context.user, vector, subtrace, context, query,
            **confidence.Settings(**state["settings"]).retrieval_options(state["question"]),
        )
    # A rewrite is a recall hint. It cannot replace the original request's evidence contract.
    original = state.get("candidate_pool", state["candidates"])
    pool = merge_candidates(original, found)
    marker = ontology_retrieval.path_marker(original)
    for item in pool.values():
        item.pop("_ontology", None)
        item.pop("_ontology_step", None)
        if marker:
            item["_ontology"] = marker
            if item["chunk_id"] in marker["chunks"]:
                item["_ontology_step"] = marker["chunks"].index(item["chunk_id"])+1
    checks = list(dict.fromkeys(tuple(item) for item in [*state["retrieval_checks"], *checks]))
    record = {"round": state["round"], "query": query, "candidate_count": len(found),
              "new_chunk_count": len(pool) - len(state.get("candidate_pool", state["candidates"]))}
    records = [*state["rewrite_trace"], record]
    trace = deepcopy(state["trace"])
    if trace is not None:
        recalled = {entry["chunk_id"]: entry for entry in trace["recalled"]}
        for entry in subtrace["recalled"]:
            previous = recalled.get(entry["chunk_id"])
            if previous is None or entry["distance"] < previous["distance"]:
                recalled[entry["chunk_id"]] = entry
        trace.update(recalled=list(recalled.values()), rewrite_trace=records)
    # Each subquery is a graph step. The saved cursor prevents a completed search
    # or trace append from being repeated when a later subquery fails or restarts.
    return {"candidates": pool, "candidate_pool": pool, "retrieval_checks": checks, "trace": trace,
            "generation_context": state["generation_context"] or context, "rewrite_trace": records,
            "rewrite_index": index + 1, "summary": record}


def coverage_repair_targets(state, assessment, candidates):
    options = state.get("repair_options", {})
    if (not options.get("enabled") or state.get("repair_round", 0) >= min(1, options.get("max_rounds", 1))
            or state.get("human_reply") or state.get("intent")):
        return []
    checks = assessment["signals"]["coverage"]["subquestion_checks"]
    missing = [check["question"] for check in checks if not check["covered"]]
    targets = []
    for slot in missing:
        matches = []
        tokens = confidence.terms(slot, question=True)
        for number, item in candidates.items():
            for span, choice in item["choices"].items():
                basis = confidence.coverage_match(slot, {"quote": choice["text"]}, item, len(checks))
                if basis:
                    priority = (basis == "quote_terms", confidence.overlap(tokens, choice["text"]),
                                item.get("rerank", 0), -number, -span)
                    matches.append((priority, {"question": slot, "evidence_number": number,
                                               "span": span, "chunk_id": item["chunk_id"], "document_id": item["document_id"],
                                               "text": choice["text"], "match_basis": basis}))
        if not matches:
            return []
        targets.append(max(matches, key=lambda match: match[0])[1])
    return targets


def valid_previous_segments(state):
    try:
        segments = json.loads(state["raw"])["segments"]
    except (ValueError, TypeError, KeyError):
        return []
    if not isinstance(segments, list):
        return []
    return [segment for segment, report in zip(segments, state["reports"]) if report["valid"]]


def repair_segments(raw):
    try:
        segments = json.loads(raw)["segments"]
    except (ValueError, TypeError, KeyError):
        return None
    if not isinstance(segments, list) or any(not isinstance(segment, dict)
            or not isinstance(segment.get("citations"), list) or type(segment.get("span")) is not int
            for segment in segments):
        return None
    return segments


def merge_repair_segments(previous, raw):
    additions = repair_segments(raw)
    if additions is None:
        return json.dumps({"segments": previous}, ensure_ascii=False), []
    merged, added, seen = [], [], set()
    for segment in [*previous, *additions]:
        key = json.dumps(segment, sort_keys=True, ensure_ascii=False)
        if key in seen:
            continue
        seen.add(key)
        merged.append(segment)
        if segment not in previous:
            added.append(segment)
    return json.dumps({"segments": merged}, ensure_ascii=False), added


def apply_withdrawals(previous, raw, eligible):
    try:
        requested = json.loads(raw).get("withdrawals", [])
    except (ValueError, TypeError, AttributeError):
        requested = []
    if not isinstance(requested, list):
        requested = []
    withdrawn = [record for record in eligible
                 if record.get("validation_passed") is True and record.get("gold_match") is False
                 and record.get("coverage_matches") and all(basis is None for basis in record["coverage_matches"])
                 and record["segment"] in previous and record["segment"] in requested]
    selected = [segment for segment in previous if all(segment != record["segment"] for record in withdrawn)]
    rejected = [segment for segment in requested if all(segment != record["segment"] for record in withdrawn)]
    return selected, withdrawn, rejected


async def repair_node(state, runtime):
    if state["repair_round"] > 1:
        return {"repair_pending": False, "summary": {"skipped": "round_budget"}}
    get_stream_writer()("正在补全未覆盖的原文证据…")
    result = await runtime.context.repair(state, runtime.context.user)
    previous = valid_previous_segments(state)
    remaining, withdrawn, rejected = apply_withdrawals(previous, result["raw"], result.get("withdrawal_candidates", []) if repair_segments(result["raw"]) is not None else [])
    filtered = result["raw"]
    conflicts = []
    if withdrawn:
        parsed = json.loads(filtered)
        conflicts = [segment for segment in parsed.get("segments", [])
                     if any(segment == record["segment"] for record in withdrawn)]
        parsed["segments"] = [segment for segment in parsed.get("segments", []) if segment not in conflicts]
        filtered = json.dumps(parsed, ensure_ascii=False)
    raw, additions = merge_repair_segments(remaining, filtered)
    kept_all_raw, _ = merge_repair_segments(previous, result["raw"])
    record = {"round": state["repair_round"], "targets": state["repair_targets"],
              "previous_output": state["raw"], "model_output": result["raw"], "added_segments": additions,
              "repair_failure": "invalid_segments" if repair_segments(result["raw"]) is None else None,
               "coverage_before": state["assessment"]["signals"]["coverage"],
              "withdrawn_segments": withdrawn, "rejected_withdrawals": rejected,
              "withdrawal_addition_conflicts": conflicts,
              "gold_protection": result.get("gold_protection"),
              "withdrawal_candidates": result.get("withdrawal_candidates", []) if repair_segments(result["raw"]) is not None else []}
    records = [*state["repair_trace"], record]
    trace = deepcopy(state["trace"])
    if trace is not None:
        trace["repair_trace"] = records
    return {"raw": raw, "repair_trace": records, "repair_pending": True, "trace": trace,
            "repair_kept_all_raw": kept_all_raw, "repair_withdrawals_active": bool(withdrawn),
            "repair_previous_raw": json.dumps({"segments": previous}, ensure_ascii=False),
            "repair_rollback_attempted": False, "summary": record}


def coverage_regressed(state, assessment):
    if not state.get("repair_pending") or state.get("repair_rollback_attempted"):
        return False
    before = state["repair_trace"][-1]["coverage_before"]["subquestion_checks"]
    after = {slot["question"]: slot for slot in assessment["signals"]["coverage"]["subquestion_checks"]}
    return any(slot["covered"] and (not after.get(slot["question"], {}).get("covered")
               or slot["scope_match"] and not after.get(slot["question"], {}).get("scope_match"))
               for slot in before)


async def repair_rollback_node(state, runtime):
    records = deepcopy(state["repair_trace"])
    records[-1]["withdrawals_rolled_back"] = True
    records[-1]["rollback_reason"] = "coverage_regression"
    records[-1]["effective_withdrawn_segments"] = []
    trace = deepcopy(state["trace"])
    if trace is not None:
        trace["repair_trace"] = records
    raw = (state["repair_kept_all_raw"] if state.get("repair_withdrawals_active", True)
           else state.get("repair_previous_raw") or state["repair_trace"][-1]["previous_output"])
    return {"raw": raw, "repair_withdrawals_active": False, "repair_rollback_attempted": True,
            "repair_rollback": False, "repair_trace": records, "trace": trace,
            "summary": {"rollback_reason": "coverage_regression"}}


def repair_outcome(state, assessment):
    if not state.get("repair_pending"):
        return {}
    records = deepcopy(state["repair_trace"])
    coverage = assessment["signals"]["coverage"]
    records[-1]["coverage_after"] = coverage
    records[-1]["completed_slots"] = [check["question"] for check in coverage["subquestion_checks"]
                                      if check["covered"] and check["scope_match"] and check["question"] in {
                                          target["question"] for target in records[-1]["targets"]}]
    trace = deepcopy(state["trace"])
    if trace is not None:
        trace["repair_trace"] = records
    return {"repair_trace": records, "repair_pending": False, "trace": trace}


def after_assess(state):
    if state.get("repair_rollback", False):
        return "repair_rollback"
    if state.get("repair", False):
        return "repair"
    return "rewrite" if state.get("rewrite", False) else "publish"


def after_rewrite(state):
    return "rewrite" if state["rewrite_index"] < len(state["rewrite_queries"]) else "rerank"


async def assess_node(state, runtime):
    settings = confidence.Settings(**state["settings"])
    assessment = None
    if settings.enabled:
        assessment = assess_answer(state["question"], state["query"], state["inherited"], state["candidates"],
                                   state["reports"], state["citation_status"], settings)
    if assessment and coverage_regressed(state, assessment):
        return {"assessment": assessment, "repair_rollback": True, "repair": False, "rewrite": False,
                "summary": {"rollback_reason": "coverage_regression"}}
    outcome = repair_outcome(state, assessment) if assessment else {}
    visible = runtime.context.evidence_choices(state["candidates"]) if runtime.context.evidence_choices else state["candidates"]
    targets = coverage_repair_targets(state, assessment, visible) if assessment else []
    if targets:
        return {**outcome, "assessment": assessment, "repair": True, "rewrite": False,
                "repair_round": state.get("repair_round", 0) + 1, "repair_targets": targets,
                "summary": {"confidence": {key: assessment[key] for key in ("level", "score", "reason_codes")},
                            "repair_targets": targets}}
    retained = {}
    best = state.get("publishable_attempt")
    if (assessment and assessment["level"] == "low" and best
            and not (set(assessment["gates"]) | set(assessment["reason_codes"])) & REWRITE_BLOCKERS):
        # A speculative retrieval must not discard a previously validated,
        # publishable answer solely for another allowed retrieval shortfall.
        # publish_turn revalidates this exact attempt under current SQL permissions.
        retained = deepcopy(best)
        assessment = retained["assessment"]
    publishable = {}
    if assessment and assessment["level"] != "low" and state.get("rewrite_options", {}).get("enabled"):
        publishable["publishable_attempt"] = {
            key: deepcopy(retained.get(key, state[key]))
            for key in ("candidates", "raw", "reports", "content", "citation_status")
        }
        publishable["publishable_attempt"]["assessment"] = deepcopy(assessment)
    if assessment and should_rewrite(state, assessment):
        return {**outcome, **retained, **publishable, "repair": False, "assessment": assessment, "rewrite": True, "round": state.get("round", 0) + 1,
                "rewrite_queries": rewrite_queries(state, assessment), "rewrite_index": 0,
                "summary": {"confidence": {key: assessment[key] for key in ("level", "score", "reason_codes")}}}
    handoff = {}
    if (settings.enabled and assessment["level"] == "low"
            and (not state.get("department_handoff") or "ambiguous_query" not in assessment["reason_codes"])
            and confidence.action_for(assessment, settings) == "handoff"):
        payload = await run_in_threadpool(runtime.context.handoff, {**state, "assessment": assessment},
                                          runtime.context.user)
        # Commit the scored event and ticket before persisting the interrupt.
        if not payload.get("reuse_on_publish"):
            reply = state.get("human_reply") or interrupt(payload)
            handoff = {"event_id": payload["event_id"], "human_reply": reply}
    summary = ({key: assessment[key] for key in ("level", "score", "reason_codes")} if assessment else None)
    # Retained responses pass the unchanged publication assessment again.
    result = {**outcome, **retained, **publishable, **handoff, "repair": False, "rewrite": False,
              "assessment": assessment, "summary": {"confidence": summary}}
    if retained:
        result["summary"]["retained_prior_answer"] = True
    return result


async def publish_node(state, runtime):
    answer = await run_in_threadpool(runtime.context.publish, state, runtime.context.user)
    return {"answer": answer, "summary": {"published": answer is not None,
                                          "citation_status": answer["citation_status"] if answer else None}}


class NodeFailed(RuntimeError):
    """Checkpoint errors contain a stable node name and no provider response."""


def graph_node(name, node):
    async def run(state: TurnState, runtime: Runtime[TurnContext]):
        try:
            result = await node(state, runtime)
        except GraphInterrupt:
            raise
        except Exception as exc:
            log.warning("graph_node=%s answer_id=%s error_type=%s", name, state["answer_id"], type(exc).__name__)
            raise NodeFailed(name) from None
        return {**result, "stage": name}
    return run


builder = StateGraph(TurnState, context_schema=TurnContext)
for name, node in zip(NODES, (retrieve_node, rerank_node, select_node, generate_node,
                              validate_node, assess_node, publish_node), strict=True):
    builder.add_node(name, graph_node(name, node))
for source, target in zip((START, *NODES), (*NODES, END), strict=True):
    if source != "assess":
        builder.add_edge(source, target)
builder.add_node("rewrite", graph_node("rewrite", rewrite_node))
builder.add_node("repair", graph_node("repair", repair_node))
builder.add_edge("repair", "validate")
builder.add_node("repair_rollback", graph_node("repair_rollback", repair_rollback_node))
builder.add_edge("repair_rollback", "validate")
builder.add_conditional_edges("assess", after_assess, ["repair", "repair_rollback", "rewrite", "publish"])
builder.add_conditional_edges("rewrite", after_rewrite, ["rewrite", "rerank"])


async def replay(graph, thread):
    newest_first = [snapshot async for snapshot in graph.aget_state_history(config(thread))]
    if not newest_first:
        return {"initial_checkpoint": None, "nodes": [], "next": [], "failed_node": None}
    latest = newest_first[0]
    initial = None
    nodes = []
    for snapshot in reversed(newest_first):
        stage = snapshot.values.get("stage")
        checkpoint = {"at": snapshot.created_at, "checkpoint_id": snapshot.config["configurable"]["checkpoint_id"]}
        if not stage and "question" in snapshot.values:
            initial = checkpoint
        elif stage and (not nodes or nodes[-1]["node"] != stage or (
                stage == "rewrite" and nodes[-1]["summary"] != snapshot.values["summary"])):
            nodes.append({**checkpoint, "node": stage, "summary": snapshot.values["summary"]})
    failed_node = next((task.name for task in latest.tasks if task.error), None)
    result = {"initial_checkpoint": initial, "nodes": nodes, "next": list(latest.next), "failed_node": failed_node}
    if latest.values.get("rewrite_trace"):
        result.update(rewrite_rounds=latest.values["round"], rewrite_trace=latest.values["rewrite_trace"])
    if latest.values.get("repair_trace"):
        result.update(repair_rounds=latest.values["repair_round"], repair_trace=latest.values["repair_trace"])
    return result

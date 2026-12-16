"""Read-only evidence selection for gap approval."""

import json
from typing import NamedTuple

import confidence


UNANSWERABLE = "原缺口问题仍无法由补充文档回答，请补充相关资料后重试。"
UNAVAILABLE = "知识缺口复验服务不可用，请稍后重试，或填写理由后人工确认关闭。"
TIMEOUT = "知识缺口复验超时，请稍后重试，或填写理由后人工确认关闭。"
READ_FAILED = "知识缺口复验读取未完成，请稍后重试。"
ORIGINAL_ACCOUNT_UNAVAILABLE = "原提问账号已停用或删除，无法复验；总管理员确认后可人工关闭。"
DEPARTMENT_ACCOUNT_UNAVAILABLE = "原提问账号已停用或删除，无法复验。责任部门管理员确认后可人工关闭。"
SUPPLEMENTS_INACCESSIBLE = "原提问账号当前无法访问任何补充文档。"
MANUAL_REASONS = (UNAVAILABLE, TIMEOUT, ORIGINAL_ACCOUNT_UNAVAILABLE, DEPARTMENT_ACCOUNT_UNAVAILABLE)
CONFLICT_DETAIL = "检索到的资料存在相互矛盾的内容，请核对当前有效版本。"
BLOCK_GENERATION = {"scope_mismatch", "conflicting_evidence", "ambiguous_query"}


class ReplayResult(NamedTuple):
    status: int
    reason: str | None
    evidence: list
    failed_cases: list | None = None
    answers: dict | None = None


async def evaluate(plan, replay):
    if plan["original_account_unavailable"]:
        reason = DEPARTMENT_ACCOUNT_UNAVAILABLE if plan["department_only"] else ORIGINAL_ACCOUNT_UNAVAILABLE
        if plan["inaccessible_supplements"]:
            reason = SUPPLEMENTS_INACCESSIBLE
        return ReplayResult(422, reason, [])
    return await replay(plan)


def deterministic_spans(question, candidates, supplement_ids, settings):
    """Select source spans with the same coverage and scope rules as answering."""
    slots = confidence.coverage_questions(question, question, False)
    remaining = set(range(len(slots)))
    options = []
    for number, candidate in candidates.items():
        if candidate["document_id"] not in supplement_ids:
            continue
        for span, choice in candidate["choices"].items():
            report = {"valid": True, "chunk_ids": [candidate["chunk_id"]], "quote": choice["text"]}
            assessment = confidence.assess(question, question, False, candidates, [report], "verified", settings)
            checks = assessment["signals"]["coverage"]["subquestion_checks"]
            covered = {i for i, check in enumerate(checks) if check["covered"] and check["scope_match"]}
            if covered:
                options.append((covered, assessment["raw_score"], {"citations": [number], "span": span}))
    chosen = []
    while options and remaining:
        covered, _, segment = max(options, key=lambda entry: (len(entry[0] & remaining), entry[1]))
        if not covered & remaining:
            break
        chosen.append(segment)
        remaining -= covered
    return json.dumps({"segments": chosen}), bool(chosen)


def explain_assessment(assessment):
    gates = assessment["gates"]
    checks = assessment["signals"]["coverage"]["subquestion_checks"]
    missing = [check["question"] for check in checks if not check["covered"] or not check["scope_match"]]
    explanations = {
        "conflicting_evidence": CONFLICT_DETAIL,
        "scope_mismatch": "片段中的适用条件与原问题不一致，请核对对象、范围或单位。",
        "subject_mismatch": "片段说明的对象与原问题不一致，请补充对应对象的资料。",
        "ambiguous_query": "原问题指代不清，复验无法确定要回答的对象。",
        "missing_evidence": "已检索到所选资料，但未找到能核验答案的原文。请补充直接回答这个问题的段落。",
        "incomplete_coverage": "已检索到所选资料，但原文只回答了部分内容，请补齐未覆盖的部分。",
        "invalid_citation": "回答引用的原文未通过核验，请核对所选资料的正文和版本。",
    }
    detail = next((message for gate, message in explanations.items() if gate in gates),
                  "已检索到所选资料，但答案的置信度不足，请核对正文是否直接回答了原问题。")
    return detail, missing


def can_generate(case, candidates, supplement_ids, assessment, partial):
    if BLOCK_GENERATION.intersection(assessment["gates"]):
        return False
    historical_generation_issue = "invalid_citation" in case["reasons"]
    return partial or (historical_generation_issue and any(
        item["document_id"] in supplement_ids and item["rerank"] > 0 for item in candidates.values()
    ))

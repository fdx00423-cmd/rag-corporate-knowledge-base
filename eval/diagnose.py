"""Read-only per-case attribution of saved RAG evaluations.

Reads JSON files only and prints Markdown or JSON to stdout. No backend imports,
requests, model calls, rescoring, or database access.
"""
import argparse
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import sys

REFERENCE = Path(__file__).parent / "baselines/quality-20261128-213450-batch4d/results.json"
GATE_CODES = frozenset({"missing_evidence", "invalid_citation", "incomplete_coverage", "ambiguous_query",
                        "scope_mismatch", "conflicting_evidence"})
KNOWN_MISSES = (
    ("X03", "53bc3770bfdc1961b4e2c8287b18108a", "部门负责人确认预算，采购部组织询价；", "预算与询价"),
    ("X03", "53bc3770bfdc1961b4e2c8287b18108a", "未经审批不得先下单后补流程。", "禁止先下单"),
    ("F02", "1a5deea62f9ce7e0cd21a21ac8056826", "超出标准须在预订前取得部门负责人和财务负责人的书面批准。", "超标事前书面批准"),
)


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def load_run(path):
    path = path / "results.json" if path.is_dir() else path
    data = load_json(path)
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"{path} 缺少非空 cases 数组")
    ids = [case["id"] for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path} 存在重复题目 ID")
    return {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "data": data, "cases": {case["id"]: case for case in cases}}


def confidence_event(case):
    event = case.get("confidence_event") or {}
    result = dict(event)
    for field in ("reason_codes", "gates", "signals"):
        if isinstance(result.get(field), str):
            result[field] = json.loads(result[field])
    return result


def rewrite_details(case):
    trace = case.get("trace") or {}
    return trace.get("rewrite_trace") or case.get("rewrite_trace") or []


def retained_status(case, audit=None):
    if "retained_prior_answer" in case:
        return {"value": case["retained_prior_answer"], "source": "results.json"}
    nodes = (case.get("graph_trace") or {}).get("nodes")
    if nodes is not None:
        return {"value": any(node.get("summary", {}).get("retained_prior_answer", False) for node in nodes),
                "source": "results.json graph_trace"}
    entry = (audit or {}).get(case["id"])
    if entry:
        return {"value": any(item.get("retained_prior_answer", False) for item in entry["assessments"]),
                "source": "offline graph audit"}
    return {"value": None, "source": "未记录"}


def load_audit(path, run):
    if path is None:
        return {}
    data = load_json(path)
    expected_hash = run["data"].get("dataset_sha256")
    if expected_hash and data.get("dataset_sha256") != expected_hash:
        raise ValueError("离线回放摘要与结果的 dataset_sha256 不一致")
    result = {}
    for entry in data.get("rewrite_audits", []):
        case = run["cases"].get(entry["case"])
        if case is None:
            continue
        answer_id = (case.get("answer") or {}).get("id")
        if answer_id != entry.get("answer_id"):
            raise ValueError(f"{entry['case']} 离线回放摘要的 answer_id 不一致")
        if entry["queries"] != rewrite_details(case):
            raise ValueError(f"{entry['case']} 离线回放摘要的 rewrite_trace 不一致")
        result[entry["case"]] = entry
    return result


def known_miss(case_id, citation):
    # Exact saved original text plus case/document identity, never case ID alone.
    for ident, doc_id, excerpt, label in KNOWN_MISSES:
        if (case_id, citation.get("document_id"), citation.get("excerpt")) == (ident, doc_id, excerpt):
            return label
    return None


def citation_rows(run):
    return [(case, citation) for case in run["cases"].values() for citation in case.get("citation_checks", [])]


def totals(run):
    cases = list(run["cases"].values())
    citations = citation_rows(run)
    correct = sum(citation.get("correct") is True for _, citation in citations)
    answers = sum(case.get("action") == "answer" for case in cases)
    return {"cases": len(cases), "answered": answers, "answer_rate": answers / len(cases),
            "correct_citations": correct, "citation_count": len(citations),
            "incorrect_citations": sum(citation.get("correct") is False for _, citation in citations),
            "citation_accuracy": correct / len(citations) if citations else None,
            "out_of_scope_correct_refusals": [c["id"] for c in cases
                if c.get("expected_action") == "refuse" and c.get("action") == "refuse"],
            "out_of_scope_other_actions": [c["id"] for c in cases
                if c.get("expected_action") == "refuse" and c.get("action") != "refuse"]}


def unanswered_report(run):
    rows = []
    reasons, gates, gate_reasons = Counter(), Counter(), Counter()
    for case in run["cases"].values():
        if case.get("expected_action") != "answer" or case.get("action") == "answer":
            continue
        event = confidence_event(case)
        coverage = (event.get("signals") or {}).get("coverage") or {}
        checks = coverage.get("subquestion_checks")
        codes = event.get("reason_codes") or []
        stored_gates = event.get("gates")
        gate_codes = [code for code in codes if code in GATE_CODES]
        reasons.update(set(codes))
        gates.update(set(stored_gates or []))
        gate_reasons.update(set(gate_codes))
        rewrite = rewrite_details(case)
        rows.append({
            "id": case["id"], "category": case.get("category"), "question": case.get("question"),
            "action": case.get("action"), "level": event.get("level"), "score": event.get("score"),
            "reason_codes": codes, "gates": stored_gates, "gate_reason_codes": gate_codes,
            "coverage": {"covered": coverage.get("valid", coverage.get("covered_slots")),
                         "expected": coverage.get("expected"), "subquestions": coverage.get("subquestions"),
                         "uncovered_questions": [item.get("question") for item in checks
                                                  if item.get("covered") is False] if checks is not None else None,
                         "subquestion_checks": checks},
            "recall_at_5": case.get("recall_at_5"),
            "rewrite_rounds": len({item["round"] for item in rewrite}), "rewrite_trace": rewrite,
        })
    return {"count": len(rows), "cases": rows, "by_reason_code": dict(sorted(reasons.items())),
            "by_stored_gate": dict(sorted(gates.items())), "by_gate_reason_code": dict(sorted(gate_reasons.items())),
            "stored_gates_missing": sum(row["gates"] is None for row in rows)}


def citations_report(run, gold):
    rows = []
    combinations, categories = Counter(), Counter()
    for case, citation in citation_rows(run):
        if citation.get("correct") is not False:
            continue
        verified, matched = citation.get("verified"), citation.get("gold_match")
        if verified is False:
            category = "source_verification_failure"
        elif verified is True and matched is False:
            category = "gold_miss"
        else:
            category = "inconsistent_or_missing_flags"
        categories[category] += 1
        combinations[f"verified={verified}, gold_match={matched}"] += 1
        rubric = gold.get(case["id"], {})
        doc_id = citation.get("document_id")
        evidence = [item for item in rubric.get("gold_evidence", []) if item["document_id"] == doc_id]
        rows.append({"case_id": case["id"], **citation, "diagnostic_category": category,
                     "known_miss": known_miss(case["id"], citation),
                     "document_in_expected_set": doc_id in case.get("expected_doc_ids", []),
                     "gold_rubric_mode": rubric.get("citation_judgement", {}).get("mode", "supporting_quotes"),
                     "frozen_supporting_quotes": [q for item in evidence for q in item["supporting_quotes"]],
                     "frozen_semantic_points": rubric.get("citation_judgement", {}).get("points", []),
                     "source_non_200": citation.get("source_status") != 200 if "source_status" in citation else None,
                     "source_excerpt_mismatch": citation.get("source_match") != citation.get("excerpt")
                                                if "source_match" in citation else None})
    by_document = Counter(row.get("document_id") for row in rows)
    return {"count": len(rows), "by_document": dict(sorted(by_document.items(), key=lambda item: str(item[0]))),
            "by_category": dict(sorted(categories.items())),
            "by_verified_gold_match": dict(sorted(combinations.items())),
            "known_exact_count": sum(row["known_miss"] is not None for row in rows), "citations": rows}


def counts(case):
    citations = case.get("citation_checks", [])
    return {"total": len(citations), "correct": sum(c.get("correct") is True for c in citations),
            "incorrect": sum(c.get("correct") is False for c in citations)}


def multiset_citations(case):
    return Counter((c.get("document_id"), c.get("excerpt"), c.get("verified"), c.get("gold_match"), c.get("correct"))
                   for c in case.get("citation_checks", []))


def citation_difference(old, new):
    difference = multiset_citations(new) - multiset_citations(old)
    return [{"document_id": key[0], "excerpt": key[1], "verified": key[2], "gold_match": key[3],
             "correct": key[4], "count": count} for key, count in sorted(difference.items(), key=lambda item: str(item[0]))]


def regression_report(reference, current):
    changes = []
    for ident in sorted(reference["cases"].keys() | current["cases"].keys()):
        old = reference["cases"].get(ident, {})
        new = current["cases"].get(ident, {})
        before, after = counts(old), counts(new)
        added, removed = citation_difference(old, new), citation_difference(new, old)
        if added or removed:
            changes.append({"id": ident, "reference_action": old.get("action"), "current_action": new.get("action"),
                            "reference": before, "current": after, "added": added, "removed": removed})
    former_answer = sorted(ident for ident, old in reference["cases"].items()
                           if old.get("expected_action") == "answer" and old.get("action") == "answer"
                           and ident in current["cases"] and current["cases"][ident].get("action") != "answer")
    old_bad = Counter((c["id"], cite.get("document_id"), cite.get("excerpt"))
                      for c, cite in citation_rows(reference) if cite.get("correct") is False)
    new_bad = Counter((c["id"], cite.get("document_id"), cite.get("excerpt"))
                      for c, cite in citation_rows(current) if cite.get("correct") is False)
    def records(items):
        return [{"case_id": key[0], "document_id": key[1], "excerpt": key[2], "count": n}
                for key, n in sorted(items.items())]
    return {"reference": totals(reference), "current": totals(current),
            "same_incorrect_citation_multiset": old_bad == new_bad,
            "new_incorrect": records(new_bad - old_bad), "absent_reference_incorrect": records(old_bad - new_bad),
            "changed_cases": changes, "formerly_answered_now_unanswered": former_answer}


def comparison_report(a, b, audit_a, audit_b):
    rows = []
    for ident in sorted(a["cases"].keys() | b["cases"].keys()):
        old, new = a["cases"].get(ident), b["cases"].get(ident)
        if old is None or new is None:
            rows.append({"id": ident, "presence": "only_b" if old is None else "only_a"})
            continue
        rewrites_a, rewrites_b = rewrite_details(old), rewrite_details(new)
        row = {"id": ident, "presence": "both", "action_a": old.get("action"), "action_b": new.get("action"),
               "score_a": confidence_event(old).get("score"), "score_b": confidence_event(new).get("score"),
               "new_chunks_a": sum(r.get("new_chunk_count", 0) for r in rewrites_a),
               "new_chunks_b": sum(r.get("new_chunk_count", 0) for r in rewrites_b),
               "rewrite_rounds_a": len({r["round"] for r in rewrites_a}),
               "rewrite_rounds_b": len({r["round"] for r in rewrites_b}),
               "retained_a": retained_status(old, audit_a), "retained_b": retained_status(new, audit_b),
               "citation_counts_a": counts(old), "citation_counts_b": counts(new)}
        row["changed_fields"] = [field for field in ("action", "score", "new_chunks", "rewrite_rounds", "citation_counts")
                                 if row[field + "_a"] != row[field + "_b"]]
        rows.append(row)
    return rows


def build_report(a, b=None, reference=None, gold=None, audit_a=None, audit_b=None):
    runs = {"a": a, **({"b": b} if b else {})}
    warnings = []
    for label, run in [*runs.items(), *([("reference", reference)] if reference else [])]:
        if run["data"].get("dataset_sha256") != a["data"].get("dataset_sha256"):
            warnings.append(f"{label} 与 A 的 dataset_sha256 不同或缺失")
        if set(run["cases"]) != set(a["cases"]):
            warnings.append(f"{label} 与 A 的题目集合不同，差异中会列出仅单边存在的题目")
    return {"inputs": {name: {"path": run["path"], "sha256": run["sha256"]}
                       for name, run in [*runs.items(), *([("reference", reference)] if reference else [])]},
            "warnings": warnings,
            "unanswered": {name: {"totals": totals(run), **unanswered_report(run)} for name, run in runs.items()},
            "citation_misses": {name: citations_report(run, gold or {}) for name, run in runs.items()},
            "historical_comparison": {name: regression_report(reference, run) for name, run in runs.items()}
                                     if reference else {},
            "a_b_comparison": comparison_report(a, b, audit_a or {}, audit_b or {}) if b else [],
            "notes": ["仅统计 cases 末轮，anchor 不重复计入 30 题指标。",
                      "gates 为 null 表示结果未保存独立 gates，gate_reason_codes 仅分类已记录的原因代码。",
                      "retained_prior_answer 为 null 表示所供文件无法确定，不能据此判为 false。",
                      "已知三条通过 case_id、document_id、excerpt 完全一致识别。",
                      "正确性及 gold_match 沿用结果中的标记，未重新评分。",
                      "各比例分母随发布引用集合变化，逐题计数同时展示正确引用的增加与消失。"]}


def value(item):
    if item is None:
        return "未记录"
    if isinstance(item, bool):
        return "是" if item else "否"
    if isinstance(item, (list, dict)):
        return json.dumps(item, ensure_ascii=False)
    return str(item).replace("\n", " ")


def rate(number):
    if number is None:
        return "无引用"
    percentage = (Decimal(str(number)) * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{percentage}%"


def markdown(report, section="all"):
    lines = ["# 30 题逐题归因诊断", ""]
    for name, source in report["inputs"].items():
        lines += [f"- {name.upper()} 输入 {source['path']}，SHA-256 {source['sha256']}"]
    lines += ["", *[f"- {note}" for note in report["warnings"]], ""]
    lines += ["## 归因速览", ""]
    for label, data in report["unanswered"].items():
        misses = report["citation_misses"][label]
        descriptions = [f"{row['id']}（score={value(row['score'])}，coverage="
                        f"{value(row['coverage']['covered'])}/{value(row['coverage']['expected'])}）"
                        for row in data["cases"]]
        lines += [f"- {label.upper()} 可答题未答 {data['count']} 题　{'、'.join(descriptions) or '无'}。"
                  f"原因聚合 {value(data['by_reason_code'])}。",
                  f"- {label.upper()} 源校验失败 {misses['by_category'].get('source_verification_failure', 0)} 条，"
                  f"已验证且 gold 未命中 {misses['by_category'].get('gold_miss', 0)} 条。"
                  f"全部未命中 {misses['count']} 条中，已知三条原句出现 {misses['known_exact_count']} 条。"]
        historical = report["historical_comparison"].get(label)
        if historical:
            before, after = historical["reference"], historical["current"]
            lines += [f"- {label.upper()} 历史回答 {before['answered']}/{before['cases']} → "
                      f"{after['answered']}/{after['cases']}，丢失可回答题 {value(historical['formerly_answered_now_unanswered'])}。"
                      f"引用 {before['correct_citations']}/{before['citation_count']}（{rate(before['citation_accuracy'])}）→ "
                      f"{after['correct_citations']}/{after['citation_count']}（{rate(after['citation_accuracy'])}）。"
                      f"未命中原句集合相同={value(historical['same_incorrect_citation_multiset'])}。"]
            lines += [f"  - 新增未命中 {row['case_id']}，doc_id={row['document_id']}，原句 {row['excerpt']}"
                      for row in historical["new_incorrect"]]
    if report["a_b_comparison"]:
        kept = [row["id"] for row in report["a_b_comparison"]
                if row.get("retained_b", {}).get("value") is True]
        unknown = sum(row.get("retained_b", {}).get("value") is None for row in report["a_b_comparison"])
        lines += [f"- B 的 retained_prior_answer 已确认触发 {value(kept)}，未记录 {unknown} 题。"]
    lines += [""]
    if section in {"all", "unanswered"}:
        lines += ["## 报告一　可答题未答", ""]
        for label, data in report["unanswered"].items():
            totals_ = data["totals"]
            lines += [f"### {label.upper()}", "",
                      f"回答 {totals_['answered']}/{totals_['cases']}（{rate(totals_['answer_rate'])}），可答题未答 {data['count']} 题。",
                      f"库外正确拒答 {len(totals_['out_of_scope_correct_refusals'])} 题，ID 为 {value(totals_['out_of_scope_correct_refusals'])}。",
                      f"库外其他处置 {value(totals_['out_of_scope_other_actions'])}。", "",
                      f"- 未答题 reason_code 聚合 {value(data['by_reason_code'])}",
                      f"- 已保存 gates 聚合 {value(data['by_stored_gate'])}，独立 gates 缺失 {data['stored_gates_missing']} 题",
                      f"- 已记录原因中的门禁代码聚合 {value(data['by_gate_reason_code'])}", ""]
            for row in data["cases"]:
                coverage = row["coverage"]
                lines += [f"#### {row['id']}　{row['question']}", "",
                          f"- category={row['category']}，action={row['action']}，level={value(row['level'])}，score={value(row['score'])}",
                          f"- reason_codes={value(row['reason_codes'])}，gates={value(row['gates'])}",
                          f"- coverage={value(coverage['covered'])}/{value(coverage['expected'])}，recall@5={value(row['recall_at_5'])}",
                          f"- 未覆盖子问题 {value(coverage['uncovered_questions'])}",
                          f"- subquestion_checks={value(coverage['subquestion_checks'])}",
                          f"- 改写 {row['rewrite_rounds']} 轮"]
                lines += [f"  - 第 {q['round']} 轮，子查询 {q['query']}，召回 {q.get('candidate_count')}，新增片段 {q.get('new_chunk_count')}"
                          for q in row["rewrite_trace"]]
                lines += [""]
    if section in {"all", "citations"}:
        lines += ["## 报告二　引用未命中", ""]
        for label, data in report["citation_misses"].items():
            lines += [f"### {label.upper()}", "", f"未命中 {data['count']} 条，已知三条的原句精确匹配 {data['known_exact_count']} 条。",
                      f"- 分类聚合 {value(data['by_category'])}",
                      f"- document_id 聚合 {value(data['by_document'])}",
                      f"- verified/gold_match 聚合 {value(data['by_verified_gold_match'])}", ""]
            for row in data["citations"]:
                lines += [f"#### {row['case_id']} 引用 {row.get('number')}", "",
                          f"- document_id={row.get('document_id')}",
                          f"- 原文 {row.get('excerpt')}",
                          f"- 分类 {row['diagnostic_category']}，verified={value(row.get('verified'))}，gold_match={value(row.get('gold_match'))}",
                          f"- 源接口状态 {value(row.get('source_status'))}，原文不一致={value(row['source_excerpt_mismatch'])}",
                          f"- 已知未匹配原句 {row['known_miss'] or '未命中已知三条的原句'}",
                          f"- 文档属于期望集合={value(row['document_in_expected_set'])}，标注模式={row['gold_rubric_mode']}",
                          f"- 冻结支持短语 {value(row['frozen_supporting_quotes'])}",
                          f"- 已记录 semantic_points={value(row.get('semantic_points'))}", ""]
    if section in {"all", "regression"}:
        lines += ["## 报告三　相对历史结果的缺口与逐题变化", ""]
        for label, data in report["historical_comparison"].items():
            old, new = data["reference"], data["current"]
            lines += [f"### {label.upper()} 对比历史", "",
                      f"引用 {old['correct_citations']}/{old['citation_count']}（{rate(old['citation_accuracy'])}）→ "
                      f"{new['correct_citations']}/{new['citation_count']}（{rate(new['citation_accuracy'])}）。",
                      f"回答 {old['answered']}/{old['cases']} → {new['answered']}/{new['cases']}；历史可答而本轮未答 {value(data['formerly_answered_now_unanswered'])}。",
                      f"未命中引用是否为历史相同原句多重集合　{value(data['same_incorrect_citation_multiset'])}。", "",
                      f"- 新增未命中 {value(data['new_incorrect'])}",
                      f"- 本轮未出现的历史未命中 {value(data['absent_reference_incorrect'])}", ""]
            for row in data["changed_cases"]:
                lines += [f"#### {row['id']} 引用集合变化", "",
                          f"- action {value(row['reference_action'])} → {value(row['current_action'])}",
                          f"- 历史计数 {value(row['reference'])}；本轮计数 {value(row['current'])}"]
                lines += [f"- 新增 {value(cite)}" for cite in row["added"]]
                lines += [f"- 消失 {value(cite)}" for cite in row["removed"]]
                lines += [""]
        if not report["historical_comparison"]:
            lines += ["未提供历史结果文件，仅凭 91.89% 无法定位历史引用原句变化。", ""]
        if report["a_b_comparison"]:
            lines += ["### A → B 逐题对比", ""]
            for row in report["a_b_comparison"]:
                if row["presence"] != "both":
                    lines += [f"- {row['id']}　{row['presence']}"]
                    continue
                lines += [f"- {row['id']}　action {value(row['action_a'])} → {value(row['action_b'])}，"
                          f"score {value(row['score_a'])} → {value(row['score_b'])}，"
                          f"改写轮数 {row['rewrite_rounds_a']} → {row['rewrite_rounds_b']}，"
                          f"新增片段 {row['new_chunks_a']} → {row['new_chunks_b']}，"
                          f"retained_prior_answer {value(row['retained_a']['value'])} → {value(row['retained_b']['value'])}，"
                          f"变化字段 {value(row['changed_fields'])}"]
            lines += [""]
    lines += ["## 归因摘要", ""]
    for label, data in report["unanswered"].items():
        misses = report["citation_misses"][label]
        lines += [f"- {label.upper()} 可答题未答 {data['count']} 题，集中在 {value(data['by_reason_code'])}。"
                  f"库外正确拒答 {len(data['totals']['out_of_scope_correct_refusals'])} 题单列。"
                  f"源校验失败 {misses['by_category'].get('source_verification_failure', 0)} 条，"
                  f"已验证且 gold 未命中 {misses['by_category'].get('gold_miss', 0)} 条，"
                  f"已知三条原句出现 {misses['known_exact_count']} 条。"]
    lines += ["", *[f"- {note}" for note in report["notes"]], ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--a", type=Path, required=True, help="results.json or its directory")
    parser.add_argument("--b", type=Path, help="optional comparison results.json or directory")
    parser.add_argument("--reference", type=Path, default=REFERENCE, help="historical results; defaults to batch4d when present")
    parser.add_argument("--gold", type=Path, default=Path(__file__).with_name("eval_cases.json"))
    parser.add_argument("--audit-a", type=Path, help="optional offline rewrite_audits JSON")
    parser.add_argument("--audit-b", type=Path, help="optional offline rewrite_audits JSON")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown")
    parser.add_argument("--report", choices=["all", "unanswered", "citations", "regression"], default="all")
    args = parser.parse_args(argv)
    try:
        a = load_run(args.a)
        b = load_run(args.b) if args.b else None
        if args.audit_b and b is None:
            raise ValueError("--audit-b requires --b")
        reference = load_run(args.reference) if args.reference.exists() else None
        if reference is None and args.reference != REFERENCE:
            raise ValueError(f"历史文件不存在 {args.reference}")
        gold_data = load_json(args.gold)
        gold = {case["id"]: case for case in gold_data["cases"]}
        report = build_report(a, b, reference, gold, load_audit(args.audit_a, a),
                              load_audit(args.audit_b, b) if b else {})
        gold_hash = hashlib.sha256(args.gold.read_bytes()).hexdigest()
        for label, run in [("a", a), *([("b", b)] if b else [])]:
            if run["data"].get("dataset_sha256") != gold_hash:
                report["warnings"].append(f"{label.upper()} 与 --gold 的 SHA-256 不一致或缺失，冻结短语仅供对照")
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.format == "json"
              else markdown(report, args.report))
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"diagnose: {error}\n")


if __name__ == "__main__":
    main()

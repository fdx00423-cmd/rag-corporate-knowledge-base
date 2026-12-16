"""Replay resolved department questions against current retrieval without posting to employee chats."""

import json
import re

from fastapi import HTTPException

import access
import gaps
import temporal_applicability
import temporal_evidence


def snapshot(conn, gap):
    baseline = gaps.regression_baseline(conn, gap["id"], gap["regression_baseline"])
    if not baseline:
        raise HTTPException(409, "尚无已核验的原问题可供回归")
    retained = json.loads(gap["regression_boundaries"] or "{}")
    viewer = access.Scope(access.DEPARTMENT_ADMIN, gap["owner_department"])
    allowed, args = access.knowledge_predicate(viewer)
    visible_books = {r[0] for r in conn.execute(f"SELECT k.id FROM knowledge_bases k WHERE k.deleting=0 AND {allowed}", args)}
    cases = []
    for case in gaps.approval_cases(conn, gap["id"]):
        expected = baseline.get(str(case["question_id"]))
        if expected is None or case["kb_id"] not in visible_books:
            continue
        publications = []
        role = gaps.requester_scope(case)
        if role and role.department == gap["owner_department"]:
            role = access.Scope("user", gap["owner_department"]) if role == "admin" else role
            kb_sql, kb_args = access.knowledge_predicate(role)
            doc_sql, doc_args = access.predicate(role)
            publications = [(row["id"], row["version"], row["index_generation"]) for row in conn.execute(f"""SELECT d.id,d.version,d.index_generation FROM documents d
                JOIN knowledge_bases k ON k.id=d.kb_id WHERE k.id=? AND k.deleting=0 AND {kb_sql} AND {doc_sql}
                AND d.status='ready' AND d.source_indexed=1 ORDER BY d.id""", (case["kb_id"], *kb_args, *doc_args))]
        wanted = {doc for doc, _ in expected["documents"]}
        wanted.update(ref["id"] for ref in gaps.stored_document_refs(gap))
        visible = [row[0] for row in publications]
        case.update(visible_supplements=visible if wanted.intersection(visible) else [],
                    publications=publications, relevant=sorted(wanted), expected=expected)
        cases.append(case)
    boundary_cases = []
    for case in cases:
        source_id = str(case["question_id"])
        specs = dict(retained.get(source_id, {}))
        visible = {row[0] for row in case["publications"]}
        anchor = temporal_applicability.resolve(case["question"], temporal_evidence.today())
        if visible and anchor["kind"] == "none":
            scope = (case["kb_id"], access.Scope("user", gap["owner_department"]))
            for policy, before, old, new in temporal_applicability.edition_boundaries(conn, scope, visible.intersection(case["relevant"])):
                for point, expected_doc in ((before, old), (policy["start"], new)):
                    key = json.dumps([point, new, expected_doc])
                    specs.setdefault(key, dict(point=point, family=policy["family"], documents=[old, new],
                                               expense=bool(policy.get("expense_basis")), expected_doc=expected_doc))
        for key, spec in specs.items():
            available = spec["expected_doc"] in visible
            date_label = "费用发生日为" if spec["expense"] else "截至"
            family = f"依据《{spec['family']}》，" if available else ""
            question = f"{date_label}{spec['point']}，{family}{case['question']}"
            allowed = [doc for doc in spec["documents"] if doc in visible]
            boundary_cases.append(dict(case, question_id=-(len(boundary_cases) + 1), question=question,
                                       visible_supplements=allowed if available else [], boundary=spec,
                                       original_id=source_id, boundary_key=key))
    cases.extend(boundary_cases)
    if not cases:
        raise HTTPException(409, "原问题已移除")
    return cases


async def run(cases, replay, boundary_records=None):
    eligible = [case for case in cases if case["visible_supplements"]]
    answers, failures, reason = {}, {}, None
    if eligible:
        result = await replay({"cases": eligible, "department_only": True, "retrieval_regression": True})
        answers = result.answers or {}
        failures = {item["number"]: item["detail"] for item in result.failed_cases or []}
        reason = result.reason
    rows = []
    number = 0
    for case in cases:
        state, detail = "unavailable", "原提问人当前无法检索原依据，或依据已撤下"
        boundary = case.get("boundary")
        if boundary is not None and boundary_records is not None:
            boundary = dict(boundary)
            boundary_records.setdefault(case["original_id"], {})[case["boundary_key"]] = boundary
        if case["visible_supplements"]:
            number += 1
            answer = answers.get(case["question_id"])
            if answer:
                if boundary is not None:
                    refs = answer["citations"]
                    correct = bool(refs) and all(ref["document_id"] == boundary["expected_doc"] for ref in refs)
                    detail = ("适用条款：" + gaps.redact(re.sub(r"\[\d+\]", "", answer["content"]))
                              + " · " + "、".join(dict.fromkeys(gaps.redact(ref["filename"]) for ref in refs))) if correct else "引用与该日期应适用的版本不符"
                    state = "failed"
                    if correct:
                        actual = gaps.regression_expectation(answer)
                        expected = boundary.setdefault("expected", actual)
                        state = "passed" if actual == expected else "changed"
                    rows.append({"question": gaps.redact(case["question"]), "state": state, "detail": detail})
                    continue
                rows.append(gaps.compare_regression(case["question"], case["expected"], gaps.regression_expectation(answer)))
                continue
            if number in failures:
                state, detail = "failed", failures[number]
            else:
                state, detail = "incomplete", reason or "复测未完成"
        rows.append({"question": gaps.redact(case["question"]), "state": state, "detail": detail})
    return {"at": gaps.timestamp(), "cases": rows}


def save_report(conn, gap_id, report, boundaries):
    conn.execute("UPDATE knowledge_gaps SET regression_report=?,regression_boundaries=? WHERE id=?",
                 (json.dumps(report), json.dumps(boundaries) if boundaries else None, gap_id))

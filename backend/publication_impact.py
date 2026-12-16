"""Compare the forecast for a published document with replay of historical department questions."""
import asyncio
import hashlib
from datetime import datetime
import json
import logging
from time import time

from fastapi import HTTPException

import access
import citations
import db
import gaps


def capture(conn, doc, version, forecast):
    rows = conn.execute(f"""SELECT DISTINCT g.id,g.owner_department,g.regression_baseline
        FROM gap_occurrences o JOIN knowledge_gaps g ON g.id=o.gap_id
        JOIN conversations c ON c.id=o.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id
        WHERE c.kb_id=? AND k.deleting=0 AND g.rule_version=? AND g.status IN ('pending','resolved')
        AND (? IS NULL OR g.owner_department=?) AND {access.employee_knowledge_sql("k", "g.owner_department")}""",
        (doc["kb_id"], gaps.DEPARTMENT_RULE, doc["department"], doc["department"])).fetchall()
    groups = {}
    for row in rows:
        gap_id = row["id"]
        baseline = gaps.regression_baseline(conn, gap_id, row["regression_baseline"])
        predicted = gap_id in forecast
        if not baseline and not predicted:
            continue
        notices = {r["question_message_id"]: json.loads(r["resolution_notice"]) for r in conn.execute(
            "SELECT question_message_id,resolution_notice FROM gap_occurrences WHERE gap_id=? AND resolution_notice IS NOT NULL", (gap_id,))}
        cases = {}
        for case in gaps.approval_cases(conn, gap_id):
            if case["kb_id"] != doc["kb_id"]:
                continue
            qid = case["question_id"]
            expected = gaps.regression_expectation(notices[qid]) if qid in notices else baseline.get(str(qid))
            if predicted or expected:
                cases[str(qid)] = expected["hash"] if expected else None
        if cases:
            groups[gap_id] = dict(department=row["owner_department"], predicted=predicted,
                                  predicted_answers=forecast.get(gap_id, {}).get("answers", 0),
                                  predicted_questions=forecast.get(gap_id, {}).get("questions", []), cases=cases)
    report = dict(at=gaps.timestamp(), version=version, groups=groups)
    conn.execute("UPDATE documents SET release_impact=?,impact_pending=? WHERE id=?",
                 (json.dumps(report), int(bool(groups)), doc["id"]))


def current(conn, document_id):
    return conn.execute("""SELECT d.id,d.kb_id,d.version,d.index_generation,d.release_impact,d.department
        FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
        WHERE d.id=? AND d.classification='shared' AND d.status='ready' AND d.source_indexed=1
        AND d.impact_pending=1 AND k.deleting=0""", (document_id,)).fetchone()


def inputs(conn, doc, gap_id, group, qid):
    gap = conn.execute("SELECT status,revision,owner_department FROM knowledge_gaps WHERE id=?", (gap_id,)).fetchone()
    if not gap or gap["owner_department"] != group["department"]:
        return [], None
    cases = []
    for case in gaps.approval_cases(conn, gap_id):
        if case["kb_id"] != doc["kb_id"] or str(case["question_id"]) != qid:
            continue
        role = gaps.requester_scope(case)
        if not role or role.department != group["department"]:
            continue
        # The department report may only include evidence available to both the requester and department.
        visible_role = access.Scope("user", group["department"]) if role == "admin" else role
        kb_sql, kb_args = access.knowledge_predicate(visible_role)
        doc_sql, doc_args = access.predicate(visible_role)
        case["publications"] = [tuple(r) for r in conn.execute(f"""SELECT d.id,d.version,d.index_generation FROM documents d
            JOIN knowledge_bases k ON k.id=d.kb_id WHERE k.id=? AND k.deleting=0 AND {kb_sql} AND {doc_sql}
            AND d.status='ready' AND d.source_indexed=1 ORDER BY d.id""", (doc["kb_id"], *kb_args, *doc_args))]
        case["visible_supplements"] = [r[0] for r in case["publications"]]
        if doc["id"] in case["visible_supplements"]:
            cases.append(case)
    return cases, dict(gap)


def save_notice(conn, gap_id, case, answer):
    for room, message in case["notice_targets"].items():
        row = conn.execute("""SELECT resolution_notice FROM gap_occurrences
            WHERE gap_id=? AND conversation_id=? AND answer_message_id=?""", (gap_id, room, message)).fetchone()
        if row and row[0]:
            saved = json.loads(row[0])
            if gaps.regression_expectation(saved) == gaps.regression_expectation(answer):
                continue
            # Old installations may still derive their accepted baseline from this card.
            gap = conn.execute("SELECT regression_baseline FROM knowledge_gaps WHERE id=?", (gap_id,)).fetchone()
            if not gap[0]:
                baseline = gaps.regression_baseline(conn, gap_id, None)
                conn.execute("UPDATE knowledge_gaps SET regression_baseline=? WHERE id=?", (json.dumps(baseline), gap_id))
        conn.execute("""UPDATE gap_occurrences SET resolution_notice=? WHERE gap_id=?
            AND conversation_id=? AND answer_message_id=?""",
            (json.dumps({**answer, "answer_changed": True}, ensure_ascii=False), gap_id, room, message))


def classify_answer(conn, doc, gap_id, group, qid, snapshot, outcome):
    cases, gap = snapshot
    if not cases:
        return "unavailable"
    case, = cases
    answer = (outcome.answers or {}).get(case["question_id"])
    if not answer:
        return "unresolved"
    role = gaps.requester_scope(case)
    refs = answer["citations"]
    if not refs or not all(citations.current_snapshot(conn, ref, doc["kb_id"], role) for ref in refs):
        return "unavailable"
    used = any(ref["document_id"] == doc["id"] and ref["version"] == doc["version"] for ref in refs)
    before = group["cases"][qid]
    changed = before is not None and before != gaps.regression_expectation(answer)["hash"]
    if not used:
        return "other_change" if changed else "other_source"
    if changed:
        if gap["status"] == "resolved":
            save_notice(conn, gap_id, case, answer)
        return "changed" if case["question_id"] in group["predicted_questions"] else "unexpected"
    return "unchanged" if before else "answered"


def process(document_id, gap_id, qid, replay):
    with db.connect() as conn:
        conn.execute("BEGIN")
        doc = current(conn, document_id)
        if not doc:
            return
        group = json.loads(doc["release_impact"])["groups"].get(gap_id)
        if not group or qid not in group["cases"] or qid in group.get("results", {}):
            return
        snapshot = inputs(conn, doc, gap_id, group, qid)
    cases, _ = snapshot
    outcome = asyncio.run(replay(dict(cases=cases, department_only=True, retrieval_regression=True))) if cases else None
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        live = current(conn, document_id)
        if not live or (live["version"], live["index_generation"]) != (doc["version"], doc["index_generation"]):
            return
        report = json.loads(live["release_impact"])
        group = report["groups"][gap_id]
        results = group.setdefault("results", {})
        if qid in results or inputs(conn, live, gap_id, group, qid) != snapshot:
            return
        if outcome and outcome.status == 503:
            group.setdefault("retries", {})[qid] = time() + 60
        else:
            results[qid] = classify_answer(conn, live, gap_id, group, qid, snapshot, outcome)
            create_review_task(conn, live, group, gap_id, qid, results[qid], time())
            group.get("retries", {}).pop(qid, None)
            group["checked_at"] = gaps.timestamp()
        pending = any(len(item.get("results", {})) < len(item["cases"]) for item in report["groups"].values())
        conn.execute("UPDATE documents SET release_impact=?,impact_pending=? WHERE id=?",
                     (json.dumps(report), int(pending), document_id))


def run(stop, replay):
    with db.connect() as conn:
        jobs = [(r["id"], gap_id, qid) for r in conn.execute("""SELECT id,release_impact FROM documents
            WHERE impact_pending=1 AND status='ready' AND source_indexed=1""")
                for gap_id, group in json.loads(r["release_impact"])["groups"].items()
                for qid in group["cases"] if qid not in group.get("results", {})
                and group.get("retries", {}).get(qid, 0) <= time()]
    for document_id, gap_id, qid in jobs:
        if stop.is_set():
            return
        try:
            process(document_id, gap_id, qid, replay)
        except HTTPException as error:
            if error.status_code != 409:
                raise
        except Exception:
            logging.getLogger(__name__).exception("发布影响复查稍后重试 document=%s gap=%s", document_id, gap_id)


def create_review_task(conn, doc, group, gap_id, qid, state, created):
    predicted = int(qid) in group["predicted_questions"]
    if not ((predicted and state == "unresolved") or (not predicted and state in {"unexpected", "other_change"})):
        return
    key = hashlib.sha256(json.dumps([doc["id"], doc["version"], int(qid)]).encode()).hexdigest()
    conn.execute("""INSERT INTO publication_tasks(id,document_id,version,gap_id,question_id,department,reason,created_at)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
        (key, doc["id"], doc["version"], gap_id, int(qid), group["department"], state, created))


def backfill_tasks(conn):
    for doc in conn.execute("SELECT id,version,release_impact FROM documents WHERE release_impact IS NOT NULL"):
        report = json.loads(doc["release_impact"])
        if report.get("version") != doc["version"]:
            continue
        for gap_id, group in report["groups"].items():
            created = datetime.fromisoformat(group.get("checked_at") or report["at"]).timestamp()
            for qid, state in group.get("results", {}).items():
                create_review_task(conn, doc, group, gap_id, qid, state, created)


def department_tasks(conn, scope, task_id=None):
    if scope != access.DEPARTMENT_ADMIN or not scope.department:
        return []
    permitted, params = access.knowledge_predicate(scope)
    allowed, args = access.predicate(scope)
    return db.rows(conn.execute(f"""SELECT t.id,t.version,t.reason,t.created_at,t.reviewed_at,
        d.filename,o.sample AS question,g.topic FROM publication_tasks t
        JOIN documents d ON d.id=t.document_id JOIN knowledge_bases k ON k.id=d.kb_id
        JOIN knowledge_gaps g ON g.id=t.gap_id AND g.owner_department=t.department
        JOIN gap_occurrences o ON o.gap_id=t.gap_id AND o.question_message_id=t.question_id AND o.department=t.department
        JOIN conversations c ON c.id=o.conversation_id AND c.kb_id=k.id
        WHERE t.department=? AND k.deleting=0 AND {permitted} AND {allowed} AND d.status='ready'
        AND ((? IS NULL AND t.reviewed_at IS NULL) OR t.id=?) ORDER BY t.created_at,t.id""",
        (scope.department, *params, *args, task_id, task_id)))


def reports(conn, scope):
    kb_sql, kb_args = access.knowledge_predicate(scope)
    doc_sql, doc_args = access.predicate(scope)
    items = []
    for doc in conn.execute(f"""SELECT d.filename,d.id,d.kb_id,d.version,d.release_impact FROM documents d
        JOIN knowledge_bases k ON k.id=d.kb_id WHERE {kb_sql} AND {doc_sql} AND k.deleting=0
        AND d.status='ready' AND d.source_indexed=1 AND d.release_impact IS NOT NULL""", (*kb_args, *doc_args)):
        report = json.loads(doc["release_impact"])
        if report.get("version") != doc["version"]:
            continue
        rows = []
        predicted = answers = 0
        for gap_id, group in report["groups"].items():
            if group["department"] != scope.department:
                continue
            questions = conn.execute("""SELECT o.question_message_id,o.sample,g.topic FROM gap_occurrences o
                JOIN knowledge_gaps g ON g.id=o.gap_id JOIN conversations c ON c.id=o.conversation_id
                WHERE g.id=? AND g.owner_department=? AND c.kb_id=? AND o.department=?""",
                (gap_id, scope.department, doc["kb_id"], scope.department)).fetchall()
            local = [{"question": r["sample"], "topic": r["topic"], "predicted": r["question_message_id"] in group["predicted_questions"],
                      "state": group.get("results", {}).get(str(r["question_message_id"]), "pending")}
                     for r in questions if str(r["question_message_id"]) in group["cases"]]
            if local:
                predicted += int(group["predicted"])
                answers += group["predicted_answers"]
                rows.extend(local)
        if rows:
            items.append(dict(id=doc["id"], filename=doc["filename"], version=doc["version"], at=report["at"],
                              predicted=predicted, answers=answers, rows=rows))
    return sorted(items, key=lambda item: (item["at"], item["id"]), reverse=True)


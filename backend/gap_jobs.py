"""Durable replay of uploaded evidence, reviewed answers and published tickets."""
import asyncio
import hashlib
import json
import logging
import re
import unicodedata
from itertools import groupby
from time import time as time_now
from collections import defaultdict

from fastapi import HTTPException

import access
import db
import gaps
import gap_revalidation


RETRY_DELAYS = (60, 300, 900)


def save(conn, gap_id, job):
    conn.execute("UPDATE knowledge_gaps SET auto_review=? WHERE id=?",
                 (json.dumps(job) if job else None, gap_id))


def enqueue(conn, gap_id, origin, refs, actor_id=None):
    job = dict(origin=origin, documents=refs, actor_id=actor_id, phase="indexing", retries=0, due=0)
    save(conn, gap_id, job)
    conn.execute("UPDATE knowledge_gaps SET revision=revision+1 WHERE id=?", (gap_id,))


def schedule_retry(conn, gap_id, refs, actor_id, *, admin=False):
    save(conn, gap_id, dict(origin="admin_submission" if admin else "submission", documents=refs, actor_id=actor_id,
                            phase="retry", retries=0, due=time_now() + RETRY_DELAYS[0]))


def ticket_documents(conn, gap_id=None):
    # Include repeat asks attached to an existing ticket. The answer ID, owner,
    # KB and department must all match independently of the wording.
    rows = conn.execute("""
        SELECT DISTINCT g.id AS gap_id,d.id,d.kb_id,d.version
        FROM review_tickets t JOIN closure_reviews r ON r.kind='ticket' AND r.source_id=t.id
        JOIN (SELECT id AS ticket_id,answer_message_id AS answer_id FROM review_tickets
              UNION ALL SELECT ticket_id,answer_id FROM review_ticket_answers) link ON link.ticket_id=t.id
        JOIN gap_occurrences o ON o.answer_message_id=link.answer_id
        JOIN knowledge_gaps g ON g.id=o.gap_id AND g.owner_department=t.department
        JOIN conversations c ON c.id=o.conversation_id AND c.user_id=t.owner_id
        JOIN conversations original ON original.id=t.conversation_id AND original.kb_id=c.kb_id
        JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        JOIN documents d ON d.id=r.document_id AND d.kb_id=c.kb_id
        WHERE g.status='pending' AND g.rule_version=? AND t.department_key IS NOT NULL
          AND t.closed_at IS NOT NULL AND r.outcome='publish'
          AND d.classification='shared' AND d.department=t.department
          AND (? IS NULL OR g.id=?) ORDER BY g.id,d.id
    """, (gaps.DEPARTMENT_RULE, gap_id, gap_id))
    result = defaultdict(list)
    for row in rows:
        result[row["gap_id"]].append({key: row[key] for key in ("id", "kb_id", "version")})
    return result


def ticket_signature(refs):
    return hashlib.sha256(json.dumps(refs, sort_keys=True).encode()).hexdigest()


def collect_ticket_documents(conn):
    for gap_id, refs in ticket_documents(conn).items():
        state = conn.execute("SELECT ticket_review_signature,auto_review FROM knowledge_gaps WHERE id=?",
                             (gap_id,)).fetchone()
        signature = ticket_signature(refs)
        if state["ticket_review_signature"] == signature:
            continue
        job = json.loads(state["auto_review"]) if state["auto_review"] else None
        if job and job["origin"] != "ticket" and job["phase"] != "exhausted":
            continue
        enqueue(conn, gap_id, "ticket", refs)
        conn.execute("UPDATE knowledge_gaps SET ticket_review_signature=? WHERE id=?", (signature, gap_id))


def forecast_binding(filename, digest, classification, department):
    return hashlib.sha256(json.dumps([filename, digest, classification, department]).encode()).hexdigest()


def store_preview(conn, kb_id, binding, preview):
    from uuid import uuid4
    token = uuid4().hex
    now = time_now()
    conn.execute("DELETE FROM policy_forecasts WHERE created_at<?", (now - 30 * 86400,))
    conn.execute("INSERT INTO policy_forecasts(id,kb_id,binding,forecast,created_at) VALUES(?,?,?,?,?)",
                 (token, kb_id, binding, json.dumps(forecast_items(preview)), now))
    return token


def forecast_items(preview):
    return {item["id"]: {"answers": item["answers"], "questions": item["question_ids"]} for item in preview["items"]}


def save_forecast(conn, document_id, forecast):
    conn.execute("UPDATE documents SET release_impact=? WHERE id=?",
                 (json.dumps({"forecast": forecast}), document_id))


def record_policy_publication(conn, document_id, filename, version, excerpts):
    # Legacy library documents have no origin. Published workflow material uses
    # its explicit ticket or gap association instead of topic matching.
    row = conn.execute("""SELECT id,kb_id,department,classification,gap_review_origin,release_impact FROM documents WHERE id=?
        AND NOT EXISTS (SELECT 1 FROM closure_reviews WHERE document_id=?)""", (document_id, document_id)).fetchone()
    if row is None or row["gap_review_origin"] == "workflow":
        return
    excerpts = list(excerpts)
    previous = json.loads(row["release_impact"] or "{}")
    if row["classification"] == "shared" and gaps.enabled() and previous.get("version") != version:
        import publication_impact
        forecast = previous.get("forecast")
        if forecast is None:
            preview = policy_impact(conn, row["kb_id"], row["department"], access.Scope("admin"),
                                    filename, excerpts, include_ids=True)
            forecast = forecast_items(preview)
        publication_impact.capture(conn, row, version, forecast)
    signal = {"topics": policy_topics(filename, excerpts), "published_at": gaps.timestamp(), "version": version}
    conn.execute("UPDATE documents SET policy_publication=? WHERE id=?", (json.dumps(signal), document_id))


def policy_topics(filename, excerpts):
    text = filename + "\n" + "\n".join(excerpts)
    topics = []
    for _, domain, pattern, rules, _ in gaps.DOMAINS:
        if re.search(pattern, text, re.I):
            topics.append(f"{domain}通用问题")
            topics.extend(topic for _, topic, signals, _ in rules if re.search(signals, text, re.I))
    return topics


def question_text(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[\W_]+", "", gaps.FINGERPRINT_FILLER.sub("", text))


def policy_impact(conn, kb_id, department, role, filename, excerpts, *, include_ids=False):
    topics = policy_topics(filename, excerpts)
    local = role == access.DEPARTMENT_ADMIN
    actor_department = role.department if local else None
    rows = conn.execute(f"""SELECT g.id,g.domain,g.topic,g.status,MAX(g.document_refs) AS doc_refs,MIN(o.sample) AS sample,
            SUM(CASE WHEN o.resolution_notice IS NOT NULL AND g.status='resolved' THEN 1 ELSE 0 END) AS notices
        FROM knowledge_gaps g JOIN gap_occurrences o ON g.id=o.gap_id JOIN conversations c ON c.id=o.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id WHERE k.id=? AND k.deleting=0 AND g.rule_version=?
        AND g.status IN ('pending','resolved') AND (? IS NULL OR g.owner_department=?)
        AND (? IS NULL OR g.owner_department=?) AND {access.employee_knowledge_sql("k", "g.owner_department")}
        GROUP BY g.id,g.domain,g.topic,g.status ORDER BY g.topic,g.id""",
        (kb_id, gaps.DEPARTMENT_RULE, department, department, actor_department, actor_department))
    normalized = None
    matched, prior_ids = [], set()
    for row in rows.fetchall():
        if row["domain"] == "待分类":
            if normalized is None:
                normalized = [question_text(chunk) for chunk in excerpts]
            sample = question_text(row["sample"])
            if not sample or not any(sample in part for part in normalized):
                continue
        elif row["topic"] not in topics:
            continue
        item = {"id": row["id"], "topic": row["topic"], "answers": int(row["notices"])}
        if include_ids and not local:
            item["question_ids"] = [r[0] for r in conn.execute("""SELECT o.question_message_id FROM gap_occurrences o
                JOIN conversations c ON c.id=o.conversation_id WHERE o.gap_id=? AND c.kb_id=?
                AND (?<>'resolved' OR o.resolution_notice IS NOT NULL) ORDER BY o.question_message_id""",
                (row["id"], kb_id, row["status"]))]
        if local:
            item["questions"] = [r[0] for r in conn.execute("""SELECT DISTINCT o.sample FROM gap_occurrences o
                JOIN conversations c ON c.id=o.conversation_id WHERE o.gap_id=? AND c.kb_id=?
                AND o.department=? AND o.resolution_notice IS NOT NULL AND ?='resolved' ORDER BY o.sample""",
                (row["id"], kb_id, actor_department, row["status"]))]
        matched.append(item)
        prior_ids.update(ref["id"] for ref in json.loads(row["doc_refs"] or "[]"))
    documents = []
    if prior_ids:
        permitted, params = access.predicate(role)
        documents = [dict(doc) for doc in conn.execute(f"""SELECT d.id,d.filename,d.version FROM documents d
            WHERE d.kb_id=? AND d.status='ready' AND {permitted}
            AND (d.department IS NULL OR ? IS NULL OR d.department=?) ORDER BY d.filename,d.id""",
            (kb_id, *params, department, department)) if doc["id"] in prior_ids]
    return {"gaps": len(matched), "answers": sum(item["answers"] for item in matched),
            "items": matched if local or include_ids else [], "documents": documents}


def collect_policy_documents(conn, gap_id=None):
    # SQL limits candidate documents to each gap's actual KB and visibility.
    # A publication can precede the first scan which collects the question.
    candidates = conn.execute(f"""
        SELECT g.id,g.domain,g.topic,g.status,g.closed_at,g.feedback_hold_at,g.auto_review,g.policy_review_signature,g.revalidation_generation,
               g.revalidation_result,scope.first_seen,scope.sample,
               d.id AS doc_id,d.kb_id,d.version,d.index_generation,d.policy_publication
        FROM knowledge_gaps g JOIN (
            SELECT o.gap_id,c.kb_id,MIN(o.first_seen) AS first_seen,MIN(o.sample) AS sample FROM gap_occurrences o
            JOIN conversations c ON c.id=o.conversation_id GROUP BY o.gap_id,c.kb_id
        ) scope ON scope.gap_id=g.id JOIN knowledge_bases k ON k.id=scope.kb_id
        JOIN documents d ON d.kb_id=k.id
        WHERE g.rule_version=? AND g.status IN ('pending','resolved') AND k.deleting=0 AND (? IS NULL OR g.id=?)
          AND {access.employee_knowledge_sql("k", "g.owner_department")}
          AND d.classification='shared' AND (d.department IS NULL OR d.department=g.owner_department)
          AND d.status='ready' AND d.source_indexed=1 AND d.policy_publication IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM closure_reviews r WHERE r.document_id=d.id)
        ORDER BY g.id,d.id
    """, (gaps.DEPARTMENT_RULE, gap_id, gap_id))
    unclassified_text = {}
    for gap_id, rows in groupby(candidates.fetchall(), key=lambda r: r["id"]):
        refs, editions = [], []
        published_after_close = set()
        latest_publication = ""
        for row in rows:
            event = json.loads(row["policy_publication"])
            if event["version"] != row["version"] or event["published_at"] < row["first_seen"]:
                continue
            if row["domain"] == "待分类":
                doc_id = row["doc_id"]
                if doc_id not in unclassified_text:
                    chunks = conn.execute("SELECT excerpt FROM document_chunks WHERE document_id=? AND version=?",
                                          (doc_id, row["version"]))
                    unclassified_text[doc_id] = [question_text(chunk[0]) for chunk in chunks]
                sample = question_text(row["sample"])
                if not sample or not any(sample in chunk for chunk in unclassified_text[doc_id]):
                    continue
            elif row["topic"] not in event["topics"]:
                continue
            refs.append({"id": row["doc_id"], "kb_id": row["kb_id"], "version": row["version"]})
            edition = (row["doc_id"], row["version"], row["index_generation"])
            editions.append(edition)
            latest_publication = max(latest_publication, event["published_at"])
            if row["closed_at"] and event["published_at"] >= row["closed_at"]:
                published_after_close.add(edition)
        if not refs or (row["feedback_hold_at"] and latest_publication <= row["feedback_hold_at"]):
            continue
        signature = hashlib.sha256(json.dumps(editions).encode()).hexdigest()
        if row["policy_review_signature"] == signature:
            continue
        reviewed = {(ref["document_id"], ref["version"], ref["index_generation"])
                    for ref in json.loads(row["revalidation_generation"] or "[]")}
        if row["status"] == "resolved":
            if not published_after_close - reviewed:
                continue
            note = "相关制度已更新，重新核对原问题。"
            conn.execute("""UPDATE knowledge_gaps SET status='pending',open_stage=NULL,updated_at=?,updated_by='系统',note=?
                            WHERE id=?""", (gaps.timestamp(), note, gap_id))
            db.audit(conn, "系统", note, gap_id)
        if (not row["policy_review_signature"] and row["revalidation_result"] == "failed"
                and set(editions) <= reviewed):
            conn.execute("UPDATE knowledge_gaps SET policy_review_signature=? WHERE id=?", (signature, gap_id))
            continue
        active = json.loads(row["auto_review"] or "null")
        if active and active["origin"] != "policy" and active["phase"] != "exhausted":
            continue
        enqueue(conn, gap_id, "policy", refs)
        conn.execute("UPDATE knowledge_gaps SET policy_review_signature=? WHERE id=?", (signature, gap_id))


def load_gap(conn, gap_id):
    return conn.execute("""SELECT *,COALESCE(open_stage,status) AS workflow_status FROM knowledge_gaps
        WHERE id=? AND rule_version IN (?,?) AND status='pending' AND auto_review IS NOT NULL""",
                        (gap_id, gaps.DEPARTMENT_RULE, gaps.RULE_VERSION)).fetchone()


def evidence_context(conn, gap, job):
    scope = access.Scope(access.DEPARTMENT_ADMIN, gap["owner_department"])
    actor = None
    if gap["rule_version"] == gaps.RULE_VERSION:
        if job["origin"] not in {"admin_answer", "admin_upload", "admin_submission"}:
            raise HTTPException(409, "缺口处理范围已变化，请重新提交。")
        actor = conn.execute("SELECT id,username FROM users WHERE id=? AND active=1 AND role='admin'",
                             (job["actor_id"],)).fetchone()
        if actor is None:
            raise HTTPException(403, "提交人的总管理员权限已变化，请重新提交。")
        scope = access.Scope("admin")
    elif job["origin"].startswith("admin_"):
        raise HTTPException(409, "缺口处理范围已变化，请重新提交。")
    elif job["actor_id"] is not None:
        actor = conn.execute("""SELECT id,username FROM users WHERE id=? AND active=1 AND role='user'
            AND department_admin=1 AND department=?""", (job["actor_id"], scope.department)).fetchone()
        if actor is None or gap["assigned_username"] not in (None, actor["username"]):
            raise HTTPException(403, "提交人的部门权限或缺口负责人已变化，请本部门重新提交。")
    if job["origin"] == "ticket" and ticket_documents(conn, gap["id"]).get(gap["id"]) != job["documents"]:
        raise HTTPException(409, "关联工单的发布资料已变化，请重新核对。")
    permitted, params = access.knowledge_predicate(scope)
    allowed, doc_params = access.predicate(scope)
    ready = True
    for ref in job["documents"]:
        doc = conn.execute(f"""SELECT d.version,d.status,d.source_indexed FROM documents d
            JOIN knowledge_bases k ON k.id=d.kb_id WHERE d.id=? AND k.id=? AND k.deleting=0
            AND {permitted} AND {allowed}""", (ref["id"], ref["kb_id"], *params, *doc_params)).fetchone()
        if doc is None or doc["version"] != ref["version"] or doc["status"] == "deleting":
            raise HTTPException(409, "补充文档的版本或访问范围已变化，请重新提交。")
        if doc["status"] == "failed":
            raise HTTPException(422, "补充文档索引失败，请修复资料后重新上传并复验。")
        if doc["status"] != "ready" or not doc["source_indexed"]:
            ready = False
    if ready and job["origin"] == "admin_answer":
        ids = [ref["id"] for ref in job["documents"]]
        if gaps.reviewed_answer_refs(conn, gap["id"], ids) != job["documents"]:
            raise HTTPException(409, "原题、答复或提问人权限已变化，请核对后重新提交。")
    return scope, actor, ready


def record_error(conn, gap_id, reason):
    gaps.record_revalidation(conn, gap_id, "failed", [], [], reason)
    save(conn, gap_id, None)


def process(gap_id, make_plan, replay):
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        gap = load_gap(conn, gap_id)
        if gap is None:
            return
        job = json.loads(gap["auto_review"])
        if job["phase"] == "exhausted" or job["due"] > time_now():
            return
        ids = [ref["id"] for ref in job["documents"]]
        try:
            if len(ids) > 100:
                raise HTTPException(422, "关联文档超过单次复验上限，请选取可覆盖原题的资料。")
            scope, actor, ready = evidence_context(conn, gap, job)
            if not ready:
                return
            if job["phase"] == "indexing" and not (scope == "admin" and gap["workflow_status"] == "in_review"):
                note = {"ticket": "使用关联工单已发布的部门知识", "policy": "使用知识库新发布的制度复验",
                        "admin_upload": "总管理员上传资料并自动复验", "admin_answer": "原题答案已补齐，自动复验",
                        "upload": "上传资料并自动复验"}[job["origin"]]
                submit = gaps.GapUpdate(action="submit", revision=gap["revision"], note=note, document_ids=ids)
                gaps.transition(conn, gap, submit, actor["username"] if actor else "系统", scope == "admin", automated=True)
                db.audit(conn, "系统", note, gap_id)
            if job["phase"] == "indexing":
                job["phase"] = "review"
                save(conn, gap_id, job)
                gap = load_gap(conn, gap_id)
            approve = gaps.GapUpdate(action="approve", revision=gap["revision"], document_ids=ids)
            plan = make_plan(conn, gap, approve, scope, actor)
        except HTTPException as error:
            record_error(conn, gap_id, error.detail)
            return

    try:
        outcome = asyncio.run(gap_revalidation.evaluate(plan, replay))
    except HTTPException as error:
        outcome = gap_revalidation.ReplayResult(error.status_code, error.detail, [])
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Include asks committed during replay before deciding whether every
        # current case was covered. A changed snapshot is replayed next scan.
        gaps.refresh(conn)
        if job["origin"] == "policy":
            collect_policy_documents(conn, gap_id)
        current = load_gap(conn, gap_id)
        if current is None or (current["revision"], current["auto_review"]) != (gap["revision"], gap["auto_review"]):
            return
        try:
            scope, actor, ready = evidence_context(conn, current, job)
            if not ready or make_plan(conn, current, approve, scope, actor) != plan:
                return
        except HTTPException as error:
            record_error(conn, gap_id, error.detail)
            return
        status, reason, evidence, failed_cases, answers = outcome
        if status == 204:
            approval = dict(references=plan["references"], generation=plan["generation"], evidence=evidence, result="passed", cases=plan["cases"], answers=answers)
            action = gaps.transition(conn, current, approve, "系统", scope == "admin", approval=approval, automated=True)
            db.audit(conn, "系统", action, gap_id)
            return
        gaps.record_revalidation(conn, gap_id, "failed", plan["generation"], evidence, reason, failed_cases=failed_cases)
        if status != 503:
            save(conn, gap_id, None)
            return
        job["retries"] += int(job["phase"] == "retry")
        if job["retries"] == len(RETRY_DELAYS):
            job.update(phase="exhausted", due=0)
        else:
            job.update(phase="retry", due=time_now() + RETRY_DELAYS[job["retries"]])
        save(conn, gap_id, job)


def run(stop, make_plan, replay):
    with db.connect() as conn:
        jobs = [row["id"] for row in conn.execute("""SELECT id FROM knowledge_gaps WHERE rule_version IN (?,?)
            AND status='pending' AND auto_review IS NOT NULL""", (gaps.DEPARTMENT_RULE, gaps.RULE_VERSION))]
    for gap_id in jobs:
        if stop.is_set():
            break
        try:
            process(gap_id, make_plan, replay)
        except Exception:
            logging.getLogger(__name__).exception("缺口自动复验稍后重试 gap=%s", gap_id)

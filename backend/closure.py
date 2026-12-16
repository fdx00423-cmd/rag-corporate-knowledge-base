"""Post-closure knowledge review and role-scoped deadline inbox."""
from difflib import SequenceMatcher
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import access
import citations
import confidence
import sources
import temporal_applicability
import closure_knowledge
import db
import gaps
import gap_jobs
import regression_jobs
import publication_impact
import index_publish
import evaluation_remediation as remediation
import quality_weekly
import environment_work_orders as orders

SCHEMA = """
CREATE TABLE IF NOT EXISTS closure_reviews (
    kind VARCHAR(16) NOT NULL, source_id VARCHAR(64) NOT NULL,
    source_chunk_id VARCHAR(128), source_version BIGINT, source_excerpt LONGTEXT, source_recheck INTEGER NOT NULL DEFAULT 0,
    archive_note VARCHAR(1000), suggestion VARCHAR(16), outcome VARCHAR(16), note VARCHAR(1000) NOT NULL,
    document_id VARCHAR(64), reviewer VARCHAR(255) NOT NULL, reviewed_at VARCHAR(40) NOT NULL,
    PRIMARY KEY(kind,source_id)
)
"""

ALERT_SCHEMA = """
CREATE TABLE IF NOT EXISTS closure_alerts (
    kind VARCHAR(32) NOT NULL, source_id VARCHAR(128) NOT NULL,
    stage VARCHAR(32) NOT NULL, due VARCHAR(40) NOT NULL, recipient VARCHAR(255) NOT NULL,
    level VARCHAR(16) NOT NULL, created_at VARCHAR(40) NOT NULL,
    PRIMARY KEY(kind,source_id,stage,due,recipient,level)
)
"""


RETEST_CASES = f"""
    SELECT t.id,t.revision,t.owner_id AS user_id,t.department,c.kb_id,k.name AS kb_name,
        e.reason_codes,u.token_version,u.active,u.role,u.department AS reader_department,d.id AS document_id,d.version,
        d.index_generation, (u.role='admin' OR {access.employee_knowledge_sql("k", "u.department")}) AS kb_visible,
        (SELECT q.content FROM messages q WHERE q.conversation_id=t.conversation_id AND q.role='user'
         AND q.id<t.answer_message_id ORDER BY q.id DESC LIMIT 1) AS question
    FROM review_tickets t JOIN closure_reviews r ON r.kind='ticket' AND r.source_id=t.id
    LEFT JOIN confidence_events e ON e.id=t.event_id
    JOIN documents d ON d.id=r.document_id AND d.classification='shared' AND d.department=t.department
    JOIN conversations c ON c.id=t.conversation_id AND c.kb_id=d.kb_id
    JOIN knowledge_bases k ON k.id=c.kb_id JOIN users u ON u.id=t.owner_id
    WHERE t.department_key IS NOT NULL AND t.closed_at IS NOT NULL AND r.outcome='publish'
      AND d.status='ready' AND d.source_indexed=1 AND k.deleting=0
      AND (t.retest_version IS NULL OR ABS(t.retest_version)<>d.version)
"""


def retest_department_answers(replay):
    import citations
    import confidence

    with db.connect() as conn:
        cases = db.rows(conn.execute(RETEST_CASES))
    for case in cases:
        try:
            question = case["question"]
            reader = access.Scope(case["role"], case["reader_department"])
            passed = False
            if question and case["active"] and case["kb_visible"]:
                with db.connect() as conn:
                    answer = None
                    if len(confidence.requested_slots(question)) == 1:
                        answer = citations.published_ticket_answer(conn, case["kb_id"], reader, question,
                                                                  confidence.Settings.from_env(question).publication_policy)
                if answer:
                    passed = all(ref["document_id"] == case["document_id"] for ref in answer[1])
                else:
                    plan = {"cases": [dict(case, visible_supplements=[case["document_id"]],
                                           reasons=json.loads(case["reason_codes"] or "[]"))]}
                    status, _, evidence, _, _ = asyncio.run(replay(plan))
                    if status == 503:
                        continue
                    passed = status == 204 and any(ref["document_id"] == case["document_id"] for ref in evidence)
            # Readers, index versions and decisions can change while the model is running.
            with db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute(RETEST_CASES + " AND t.id=?", (case["id"],)).fetchone()
                if current is None or dict(current) != case:
                    continue
                conn.execute("UPDATE review_tickets SET retest_version=?,revision=revision+1 WHERE id=?",
                             (case["version"] if passed else -case["version"], case["id"]))
                db.audit(conn, "系统", "结单原题复测通过" if passed else "结单原题复测待部门复核", case["id"])
        except Exception:
            logging.getLogger(__name__).exception("结单复测稍后重试 ticket=%s", case["id"])


def record_alerts(conn, now):
    if remediation.feedback.enabled():
        remediation.feedback.sync_edition_tasks(conn, now)
    # A system scan sees all active queues. Personal inbox reads still check current permissions.
    for row in deadlines(conn, {"id": -1, "username": ""}, access.Scope("admin"), now, scan=True):
        if not (row["reminder"] or row["escalated"] or row["overdue"] or row.get("needs_attention")):
            continue
        recipients = ["总管理员队列"] if row["escalated"] else row["recipients"]
        for recipient in recipients:
            if recipient == "总管理员队列" and row.get("admin_completed"):
                continue
            conn.execute("""INSERT INTO closure_alerts(kind,source_id,stage,due,recipient,level,created_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(kind,source_id,stage,due,recipient,level) DO NOTHING""",
                (row["kind"],row["id"],row["stage"],str(row["due"]),recipient,
                 "needs_attention" if row.get("needs_attention") else
                 "escalated" if row["escalated"] else "overdue" if row["overdue"] else "reminder",gaps.timestamp()))


def worker(stop, replay, gap_plan):
    while not stop.is_set():
        try:
            with db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if gaps.enabled():
                    gaps.refresh(conn)
                    gap_jobs.collect_ticket_documents(conn)
                    gap_jobs.collect_policy_documents(conn)
                reopen_outdated_clauses(conn)
                record_alerts(conn, time.time())
            try:
                quality_weekly.generate()
            except Exception:
                logging.getLogger(__name__).exception("质量周报生成失败")
            if gaps.enabled():
                gap_jobs.run(stop, gap_plan, replay)
                publication_impact.run(stop, replay)
            retest_department_answers(replay)
        except Exception:
            logging.getLogger(__name__).exception("督办扫描失败")
        stop.wait(60)


def queue_review(conn, kind, item, suggestion, actor):
    conn.execute("""INSERT INTO closure_reviews(kind,source_id,suggestion,note,reviewer,reviewed_at)
        VALUES(?,?,?,?,?,?) ON CONFLICT(kind,source_id) DO NOTHING""",
        (kind,item,suggestion,"",actor,gaps.timestamp()))


class Archive(BaseModel):
    note: str = Field(min_length=1, max_length=1000)


class Supplement(BaseModel):
    revision: int | None = Field(default=None, ge=0)
    body: str = Field(min_length=1, max_length=1000)


class Decision(BaseModel):
    revision: int | None = Field(default=None, ge=0)
    reviewed_at: str | None = None
    outcome: Literal["publish", "existing", "individual"]
    note: str = Field(min_length=1, max_length=1000)
    kb_id: str | None = None
    document_id: str | None = None
    source_chunk_id: str | None = Field(default=None, min_length=1, max_length=128)
    source_version: int | None = Field(default=None, ge=1)
    body: str = Field(default="", max_length=20000)
    audience: Literal["admin", "department", "public"] = "admin"
    department: str | None = Field(default=None, max_length=80)


# Without an archived document, a legacy device's current binding is not historical evidence.
def backfill_alarm_scopes(conn):
    conn.execute("""INSERT INTO environment_alarm_review_scopes(alarm_id,kb_id)
        SELECT w.alarm_id,d.kb_id FROM environment_alarm_workflows w
        LEFT JOIN closure_reviews r ON r.kind='alarm' AND r.source_id=w.alarm_id
        LEFT JOIN documents d ON d.id=r.document_id
        WHERE w.state='closed' AND NOT EXISTS (
            SELECT 1 FROM environment_alarm_review_scopes cs WHERE cs.alarm_id=w.alarm_id)""")


REQUESTER_CAN_CONFIRM = f"""(employee.active=1 AND k.deleting=0 AND
    (employee.role='admin' OR {access.employee_knowledge_sql("k", "employee.department")}))"""


SOURCES = {
    "ticket": """SELECT t.id,t.question AS title,t.result AS result,c.kb_id,t.department,t.closed_at AS closed_at,
        t.department_key,t.revision,t.retest_version,owner.username AS draft_requester,handler.username AS draft_handler,owner.role AS requester_role,owner.department AS requester_department,owner.active AS requester_active
        FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
        LEFT JOIN users owner ON owner.id=t.owner_id LEFT JOIN users handler ON handler.id=t.handler_id WHERE t.closed_at IS NOT NULL AND t.result IS NOT NULL""",
    "alarm": """SELECT a.id,a.device_name AS title,a.resolution AS result,cs.kb_id,NULL AS department,w.updated_at AS closed_at,
        NULL AS department_key,NULL AS retest_version,NULL AS requester_role,NULL AS requester_department,NULL AS requester_active
        FROM environment_alarms a JOIN environment_alarm_workflows w ON w.alarm_id=a.id
        LEFT JOIN environment_alarm_review_scopes cs ON cs.alarm_id=a.id WHERE w.state='closed'"""
}


# Shared by the inbox and the write guard so only actionable reviews can be resubmitted.
REQUESTER_BLOCKED = f"""(s.requester_active=1 AND s.requester_role!='admin' AND
    (k.id IS NULL OR k.deleting=1 OR NOT COALESCE({access.employee_knowledge_sql("k","s.requester_department")},0)
     OR d.classification!='shared' OR (d.department IS NOT NULL AND
         (s.requester_department IS NULL OR s.requester_department!=d.department))))"""
REVIEW_JOINS = """LEFT JOIN documents d ON d.id=r.document_id AND d.kb_id=s.kb_id
    LEFT JOIN knowledge_bases k ON k.id=s.kb_id"""
REVIEW_STATE = f"""CASE
    WHEN s.department_key IS NOT NULL AND r.outcome='individual' THEN 'complete'
    WHEN s.department_key IS NOT NULL AND r.outcome='publish' AND d.status='ready' AND d.source_indexed=1
         AND NOT COALESCE({REQUESTER_BLOCKED},0) THEN CASE WHEN s.retest_version=d.version THEN 'complete'
         WHEN s.retest_version=-d.version THEN 'supplement' ELSE 'indexing' END
    WHEN s.department_key IS NOT NULL AND (r.outcome IS NULL OR r.outcome='submitted' OR
         (r.outcome='publish' AND (d.id IS NULL OR d.status NOT IN ('indexing','queued') OR
          COALESCE({REQUESTER_BLOCKED},0)))) THEN 'supplement'
    WHEN r.kind='ticket' AND r.suggestion='publish' AND r.outcome IS NULL AND r.document_id IS NULL
         AND k.deleting=0 AND {access.employee_knowledge_sql("k", "s.department")}
         AND EXISTS (SELECT 1 FROM users lead_user WHERE lead_user.role='user' AND lead_user.department_admin=1
                     AND lead_user.active=1 AND lead_user.department=s.department) THEN 'supplement'
    WHEN r.outcome='submitted' THEN 'review'
    WHEN r.outcome IS NULL THEN 'review'
    WHEN r.outcome='individual' THEN 'complete'
    WHEN r.outcome='existing' AND r.source_recheck=1 THEN 'review'
    WHEN r.outcome='existing' AND r.source_chunk_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM document_chunks clause WHERE clause.chunk_id=r.source_chunk_id AND clause.document_id=d.id
            AND clause.version=d.version AND clause.version=r.source_version) THEN 'review'
    WHEN d.status='ready' AND d.source_indexed=1 AND NOT COALESCE({REQUESTER_BLOCKED},0) THEN 'complete'
    WHEN d.status IN ('queued','indexing') THEN 'indexing'
    ELSE 'review' END"""


# Same readiness and requester-access checks as the global closure desk.
TICKET_KNOWLEDGE = f"""SELECT s.id,
    CASE WHEN r.outcome='individual' THEN 'individual'
         ELSE CASE ({REVIEW_STATE}) WHEN 'complete' THEN 'ready' WHEN 'supplement' THEN 'supplement'
                                    WHEN 'indexing' THEN 'indexing' ELSE 'review' END END AS stage
    FROM ({SOURCES['ticket']}) s JOIN closure_reviews r ON r.kind='ticket' AND r.source_id=s.id
    {REVIEW_JOINS} WHERE r.suggestion='publish' OR s.department_key IS NOT NULL"""


def source_question(source):
    return source["title"] if source["requester_role"] else source["title"] + " " + (source["result"] or "")


def clause_visible(conn, row, policy, scope, validity):
    if citations.publication_reason(row) is not None:
        return False
    doc = row["document_id"]
    if doc not in validity:
        validity[doc] = not policy or not citations.temporal_proof(conn, doc, policy, {}, scope)["blocked"]
    if not validity[doc]:
        return False
    try:
        locator = json.loads(row["locator"])
        return citations.context(conn, row, locator, row["excerpt"]) is not None
    except (ValueError, KeyError, TypeError):
        return False


def clause_query(reader):
    permitted, params = access.predicate(reader)
    return citations.VALIDATION_SELECT + f"""
        WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND c.version=d.version AND {permitted}
    """, params


def reopen_outdated_clauses(conn):
    # A separately uploaded edition can supersede a still-indexed file. Evaluate
    # the original question's date and the requester's current visibility.
    for kind, query in SOURCES.items():
        rows = conn.execute(f"""SELECT s.*, r.document_id FROM ({query}) s JOIN closure_reviews r
            ON r.kind=? AND r.source_id=s.id {REVIEW_JOINS}
            WHERE r.outcome='existing' AND r.source_chunk_id IS NOT NULL AND r.source_recheck=0
            AND r.source_version=d.version AND d.status='ready' AND d.source_indexed=1 AND k.deleting=0
            AND (s.department_key IS NULL)""", (kind,)).fetchall()
        for row in rows:
            reader = access.Scope("admin") if kind == "alarm" else access.Scope(row["requester_role"] or "user", row["requester_department"])
            allowed, args = access.predicate(reader)
            kb_allowed, kb_args = access.knowledge_predicate(reader)
            visible = conn.execute(f"""SELECT d.id FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
                WHERE d.id=? AND k.id=? AND {allowed} AND {kb_allowed}""",
                (row["document_id"], row["kb_id"], *args, *kb_args)).fetchone()
            if not visible:
                continue
            policy = confidence.Settings.from_env(source_question(row)).publication_policy
            if policy and citations.temporal_proof(conn, row["document_id"], policy, {}, (row["kb_id"], reader))["blocked"]:
                conn.execute("UPDATE closure_reviews SET source_recheck=1 WHERE kind=? AND source_id=?", (kind, row["id"]))


def compare_clause(conn, kb, reader, question, review):
    if review["outcome"] != "existing" or not review["source_chunk_id"]:
        return None
    permitted, params = access.predicate(reader)
    doc = conn.execute(f"SELECT d.id FROM documents d WHERE d.id=? AND d.kb_id=? AND {permitted}",
                       (review["document_id"], kb, *params)).fetchone()
    old = review["source_excerpt"] if doc else None
    comparison = {"version": review["source_version"], "excerpt": old, "matches": []}
    if not old:
        return comparison
    # Similarity to the approved text survives paragraph moves and changed deadlines.
    # Verify candidates against the current SQL original before exposing any text.
    terms = confidence.terms(old)
    query, params = clause_query(reader)
    documents = [doc["id"]]
    editions = temporal_applicability.visible_policies(conn, (kb, reader))
    family = editions.get(doc["id"], {}).get("family")
    if family:
        documents.extend(i for i, info in editions.items() if i != doc["id"] and info["family"] == family)
    marks = ",".join("?" for _ in documents)
    rows = conn.execute(query + f" AND d.id IN ({marks}) ORDER BY c.chunk_id", (kb, *params, *documents))
    ranked = []
    for row in rows:
        tokens = confidence.terms(row["excerpt"])
        similarity = len(terms & tokens) / max(1, len(terms | tokens))
        if similarity >= 0.3 or old == row["excerpt"]:
            ranked.append((similarity, row))
    validity = {}
    policy = confidence.Settings.from_env(question).publication_policy
    for _, row in sorted(ranked, key=lambda pair: -pair[0]):
        if not clause_visible(conn, row, policy, (kb, reader), validity):
            continue
        current = row["excerpt"]
        match = SequenceMatcher(None, old, current, autojunk=False)
        if match.ratio() < 0.5:
            continue
        citation = sources.public_citation(row, len(comparison["matches"]) + 1)
        citation["changes"] = [{"before": old[a:b], "after": current[c:d], "changed": tag != "equal"}
                               for tag, a, b, c, d in match.get_opcodes()]
        comparison["matches"].append(citation)
        if len(comparison["matches"]) == 3:
            break
    return comparison


def suggested_sources(conn, kb, reader, question):
    permitted, params = access.predicate(reader)
    documents = db.rows(conn.execute(f"""SELECT d.id,d.filename FROM documents d
        WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND {permitted}
        ORDER BY d.filename,d.id""", (kb, *params)))
    return {"documents": documents, "clauses": suggested_clauses(conn, kb, reader, question)}


def suggested_clauses(conn, kb, reader, question):
    query, params = clause_query(reader)
    terms = confidence.terms(question, question=True)

    if not terms:
        return []
    # Rank in SQL so the MySQL adapter does not buffer the whole library's excerpts.
    ranking_terms = sorted(terms, key=lambda term: (-len(term), term))[:32]
    score = " + ".join("CASE WHEN INSTR(LOWER(c.excerpt),?)>0 THEN 1 ELSE 0 END" for _ in ranking_terms)
    shortlist = conn.execute(query + f" ORDER BY ({score}) DESC,c.chunk_id LIMIT 80",
                             (kb, *params, *ranking_terms))
    ranked = sorted(((confidence.overlap(terms, row["excerpt"]), row) for row in shortlist),
                    key=lambda pair: pair[0], reverse=True)
    policy = confidence.Settings.from_env(question).publication_policy
    validity, clauses = {}, []
    for relevance, row in ranked:
        if relevance == 0 or (relevance < 0.18 and relevance * len(terms) < 3):
            break
        if clause_visible(conn, row, policy, (kb, reader), validity):
            clauses.append(sources.public_citation(row, len(clauses) + 1))
            if len(clauses) == 5:
                break
    return clauses


def review_list(conn, *, pending_only=False, department=None, scan=False):
    rows = []
    for kind, query in SOURCES.items():
        pending = f"WHERE ({REVIEW_STATE}) != 'complete'" if pending_only else ""
        params = [kind]
        if department is not None:
            if kind != "ticket":
                continue
            pending = f"WHERE s.department=? AND ({REVIEW_STATE})='supplement'"
            params.append(department)
        elif not pending_only:
            pending = f"WHERE ({REVIEW_STATE})!='supplement'"
        if department is None and kind == "ticket" and not scan:
            pending += (" AND " if pending else "WHERE ") + "s.department_key IS NULL"
        elif department is not None:
            pending += f" AND k.deleting=0 AND {access.employee_knowledge_sql('k', 's.department')}"
        fields = "s.id,s.title,s.department,s.department_key,s.closed_at,r.reviewed_at" if pending_only else "s.*,r.reviewed_at"
        for row in conn.execute(f"""SELECT {fields},r.archive_note,r.suggestion,r.outcome,r.note,r.reviewer,
            r.document_id,r.source_chunk_id,r.source_version,d.status AS document_status,{REVIEW_STATE} AS review_state,
            CASE WHEN d.id IS NOT NULL AND {REQUESTER_BLOCKED} THEN 1 ELSE 0 END AS requester_blocked
            FROM ({query}) s LEFT JOIN closure_reviews r ON r.kind=? AND r.source_id=s.id
            {REVIEW_JOINS} {pending}""", params):
            review = dict(row) | {"kind": kind, "needs_review": row["review_state"] == "review"}
            if not pending_only and kind == "ticket":
                requester, handler = review.pop("draft_requester"), review.pop("draft_handler")
                if review["needs_review"] and review["outcome"] != "submitted" and not review["department_key"]:
                    review["supplement_draft"] = closure_knowledge.reusable_draft(review["result"], requester, handler)
            rows.append(review)
    return sorted(rows, key=lambda row: (row["outcome"] is not None, row["kind"], row["id"]))


def reopen_placeholder_reviews(conn, *, managed):
    # Publication uses upload deduplication. A review can point to an independently
    # uploaded source, or several reviews can share one generated document.
    documents = conn.execute("""
        SELECT d.id,d.kb_id,d.filename,d.content,d.status FROM documents d
        JOIN knowledge_bases k ON k.id=d.kb_id
        WHERE k.deleting=0 AND d.status<>'deleting' AND (
            (d.status='ready' AND d.filename LIKE '工单经验-%') OR EXISTS (
                SELECT 1 FROM closure_reviews r WHERE r.document_id=d.id AND r.outcome='publish'))
    """)
    for doc in documents:
        if not closure_knowledge.placeholder(doc["content"].decode("utf-8-sig", errors="replace")):
            continue
        conn.execute("UPDATE closure_reviews SET outcome=NULL WHERE document_id=? AND outcome='publish'",
                     (doc["id"],))
        if closure_knowledge.GENERATED_FILENAME.fullmatch(doc["filename"]) and doc["status"] != "failed":
            if managed:
                # Normal withdrawal invalidates the old snapshot and supersedes in-flight tasks.
                # The indexer will report the content error until the reviewer publishes a new note.
                index_publish.enqueue(conn, kb_id=doc["kb_id"], document_id=doc["id"], purpose="rebuild")
            else:
                conn.execute("UPDATE documents SET status='failed', source_indexed=0, chunk_count=0, error=? WHERE id=?",
                             (closure_knowledge.QUALITY_MESSAGE, doc["id"]))


def epoch(value):
    if isinstance(value, (float, int)):
        return value
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def deadlines(conn, actor, scope, now, *, scan=False):
    rows = []
    def add(kind, item, stage, owner, mine, orphan, started_at, due, *, title, admin_owned=False, recipients=None, department_only=False, **location):
        if not scan and not mine and not (not department_only and scope == "admin" and (orphan or now >= due)):
            return
        overdue = now >= due
        rows.append(dict(kind=kind, id=item, title=title, stage=stage, owner=owner or "总管理员队列",
                         started_at=started_at, due=due, overdue=overdue, escalated=not department_only and bool(orphan or (overdue and not admin_owned)),
                         reminder=due-900 <= now < due, recipients=recipients or [owner or "总管理员队列"], **location))
    permitted, params = access.knowledge_predicate(scope)
    for t in conn.execute(f"""SELECT t.*,c.kb_id,u.username,u.active,u.role AS assignee_role,
            employee.username AS employee,employee.role AS requester_role,
            COALESCE({REQUESTER_CAN_CONFIRM},0) AS can_confirm FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
            JOIN knowledge_bases k ON k.id=c.kb_id LEFT JOIN users u ON u.id=t.assignee_id
            LEFT JOIN users employee ON employee.id=t.owner_id
            WHERE t.closed_at IS NULL AND k.deleting=0 AND {permitted}
            AND (?='admin' OR t.owner_id=? OR t.assignee_id=?)""", (*params,str(scope),actor["id"],actor["id"])):
        confirmation = t["status"] == "resolved"
        owner = t["employee"] if confirmation else t["username"]
        active = t["can_confirm"] if confirmation else t["active"]
        responsible = t["owner_id"] if confirmation else t["assignee_id"]
        hours, stage = {"pending": (4,"待接单"), "in_progress": (24,"待答复"), "resolved": (48,"待员工确认")}[t["status"]]
        started = epoch(t["updated_at"])
        department_only = bool(t["department_key"])
        department_archive = department_only and confirmation and not active and t["active"] and t["assignee_role"] == "user"
        if department_archive:
            responsible, owner = t["assignee_id"], t["username"]
        elif department_only and not active:
            owner = (t["department"] + " · 待部门管理员处理") if t["department"] else "待确定责任部门"
        add("人工工单",t["id"],stage,owner,responsible == actor["id"],not active,started,started+3600*hours,
            title=t["question"], department_only=department_only, admin_owned=(t["requester_role"] if confirmation else t["assignee_role"])=="admin",
            conversation=t["conversation_id"] if confirmation and responsible == actor["id"] else None, kb_id=t["kb_id"],
            can_archive=(not department_only and scope=="admin" and confirmation and not active)
                        or (department_archive and scope == access.DEPARTMENT_ADMIN and responsible == actor["id"]))
    if scope in ("admin", "department_admin"):
        owners = gaps.responsible_accounts(conn)
    if scope in ("admin", "department_admin") and gaps.enabled():
        for g in conn.execute(f"""SELECT g.id,g.topic,g.rule_version,g.open_stage,g.owner_department,g.assigned_username,g.updated_at,MAX(g.auto_review) AS auto_review,MAX(g.revalidation_result) AS last_result,
                MIN(o.first_seen) AS first_seen, COUNT(*) AS occurrences, COUNT(DISTINCT c.user_id) AS asker_count,
                MAX(CASE WHEN o.first_seen>g.closed_at THEN 1 ELSE 0 END) AS recurring, MAX(o.last_seen) AS last_trigger,
                MAX(CASE WHEN {access.employee_knowledge_sql("k", "g.owner_department")} THEN 1 ELSE 0 END) AS department_visible
                FROM knowledge_gaps g JOIN gap_occurrences o ON o.gap_id=g.id
                JOIN conversations c ON c.id=o.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id
                WHERE g.status='pending' AND k.deleting=0 AND {permitted} GROUP BY g.id,g.topic,g.rule_version,g.open_stage,g.owner_department,g.assigned_username,g.updated_at""",params):
            review = g["open_stage"] == "in_review"
            limited = g["rule_version"] == gaps.DEPARTMENT_RULE
            people = owners.get(g["owner_department"], []) if g["department_visible"] and (limited or not review) else []
            if g["assigned_username"]:
                people = [person for person in people if person == g["assigned_username"]]
            job = json.loads(g["auto_review"]) if g["auto_review"] else None
            if job and job["phase"] != "exhausted":
                continue  # The background worker owns the next step.
            needs_attention = limited and g["last_result"] == "failed"
            if scan and limited and not people:
                continue  # No eligible department recipient for this reminder.
            admin_queue = not limited and (review or not people)
            mine = (scope == "admin" and admin_queue) or actor["username"] in people
            stage = "待复核" if review else "补充中" if g["open_stage"] == "in_progress" else "待补充"
            if needs_attention:
                stage = "自动重试已用尽" if job else "复验待部门处理"
            started = epoch(g["updated_at"] or g["first_seen"])
            owner = "、".join(people)
            if limited and not owner:
                owner = g["owner_department"] or "待确定责任部门"
            add("知识缺口",g["id"],stage,owner,mine,
                not people and not review,started,started+(24 if review else 48)*3600,
                title=g["topic"], admin_owned=review, recipients=people,
                department_only=limited, needs_attention=needs_attention, asker_count=g["asker_count"],
                frequency=g["occurrences"], recurring=bool(g["recurring"]),
                gap_activity=(g["occurrences"], g["last_trigger"]))
        if scan or scope == access.DEPARTMENT_ADMIN:
            for gap, started, progress in regression_jobs.outages(conn, None if scan else scope.department):
                people = owners.get(gap["owner_department"], [])
                if people:
                    add("原题回归", gap["id"], "回归服务异常", "、".join(people), actor["username"] in people,
                        False, started, started+86400, title=gap["topic"], recipients=people,
                        department_only=True, needs_attention=True, **progress)
    for row in conn.execute(f"""SELECT {orders.ORDER_COLUMNS},u.role AS assignee_role FROM environment_alarms a {orders.ORDER_JOINS}
            WHERE {orders.STATE_SQL} NOT IN ('closed','legacy_processed') AND (?='admin' OR o.owner_id=?)""",
            (str(scope),actor["id"])):
        item = orders.public_summary(row, now)
        admin_step = item["state"] in ("pending_dispatch","pending_verification")
        owner = None if admin_step else item["owner"]
        mine = (scope == "admin" if admin_step else item["owner_id"] == actor["id"])
        stage = {"pending_dispatch":"待派工","assigned":"待接单","in_progress":"待维修","pending_verification":"待验收"}[item["state"]]
        started = item["updated_at"] if row["deadline_at"] is not None else item["opened_at"]
        add("环境工单",item["id"],stage,owner,mine,not admin_step and item["owner_unavailable"],started,item["deadline_at"],
            title=item["device_name"], device_id=item["device_id"], admin_owned=admin_step or row["assignee_role"]=="admin")
    if scope == "admin" and remediation.feedback.enabled():
        for item in conn.execute("""SELECT s.id,s.question,f.first_failed FROM evaluation_initial_failures f
                JOIN evaluation_samples s ON s.id=f.sample_id JOIN badcases b ON b.id=s.badcase_id
                JOIN conversations c ON c.id=b.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id
                WHERE s.initial_state IN ('queued','running') AND f.attempts>=? AND k.deleting=0""",
                (remediation.RETRY_ALERT,)):
            add("评估样本", item["id"], "首评服务异常", None, True, True,
                item["first_failed"], item["first_failed"]+86400, title=gaps.redact(item["question"]), admin_owned=True)
        for item in conn.execute(f"""SELECT s.id,s.question,b.updated_at,reviewer.username AS reviewer
                FROM evaluation_samples s JOIN badcases b ON b.id=s.badcase_id
                JOIN conversations c ON c.id=b.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id
                LEFT JOIN users reviewer ON reviewer.username=s.reviewed_by AND reviewer.active=1 AND reviewer.role='admin'
                WHERE b.status<>'ignored' AND k.deleting=0
                  AND COALESCE(s.correction_id,0)<>COALESCE({remediation.feedback.LATEST_CORRECTION},0)
                  AND NOT EXISTS (SELECT 1 FROM evaluation_samples n WHERE n.badcase_id=b.id AND n.version>s.version)"""):
            started = epoch(item["updated_at"])
            reviewer = item["reviewer"]
            add("评估样本", item["id"], "纠错待复核", reviewer,
                not reviewer or actor["username"] == reviewer, False, started, started+86400,
                title=gaps.redact(item["question"]), admin_owned=True, needs_attention=True)
        for item, _, _, changes in remediation.feedback.edition_impacts(conn, tracked=True):
            reviewer = item["reviewer"]
            started = item["started_at"]
            add("评估样本", item["id"], "制度换版待复核", reviewer,
                not reviewer or actor["username"] == reviewer, False, started, started+86400,
                title=gaps.redact(item["question"]) + " · " + "、".join(changes.values()),
                admin_owned=True, needs_attention=True)
    for row in remediation.listing(conn, actor, scope, active=True):
        if row["stage"] == "paused":
            continue
        if row["stage"] == "submitted" and remediation.feedback.enabled():
            if row["retry_count"] >= remediation.RETRY_ALERT:
                started = epoch(row["updated_at"])
                add("评估整改", row["sample_id"], "复测服务异常", None, scope == "admin", True,
                    started, started + 86400, title=row["task_title"] or "整改复测异常", admin_owned=True)
            continue
        if row["stage"] == "review":
            if scope != "admin":
                continue
            started = epoch(row["updated_at"])
            if row["reviewer_id"] is None:
                add("评估整改", row["sample_id"], "缺少独立验收人", None, True, True,
                    started, started+86400, title=row["task_title"] or "评估样本整改", admin_owned=True)
            elif scan or actor["id"] == row["reviewer_id"]:
                add("评估整改", row["sample_id"], "待验收", row["reviewer"], True, False,
                    started, started+86400, title=row["task_title"] or "评估样本整改",
                    admin_owned=True, needs_attention=True)
            continue
        owner_step = row["stage"] == "assigned"
        mine = row["owner_id"] == actor["id"] if owner_step else scope == "admin"
        started = epoch(row["updated_at"])
        stage = "负责人失效待转派" if row["needs_reassignment"] else remediation.STAGES[row["stage"]]
        add("评估整改", row["sample_id"], stage, row["owner"] if owner_step else None,
            mine, row["needs_reassignment"] or (owner_step and not row["owner_active"]), started, started+(48 if owner_step else 24)*3600,
            title=row["task_title"] or "评估样本整改", admin_owned=not owner_step or row["owner_role"]=="admin")
    if scope == "admin" or (scope == "department_admin" and scope.department):
        department = scope.department if scope == "department_admin" else None
        for pending in review_list(conn, pending_only=True, department=department, scan=scan):
            started = epoch(pending["reviewed_at"] or pending["closed_at"])
            if pending["review_state"] == "supplement":
                people = owners.get(pending["department"], [])
                owner = "、".join(people) or (pending["department"] or "待确定责任部门")
                add("结单知识补充", pending["id"], "待部门补充", owner, actor["username"] in people,
                    False, started, started+48*3600, title=pending["title"], recipients=people,
                    department_only=bool(pending["department_key"]))
            else:
                if pending["department_key"]:
                    continue
                stage = "等待知识入库" if pending["review_state"] == "indexing" else "待复核"
                add("结单知识复核", pending["id"], stage, None, True, False, started, started+86400,
                    title=pending["title"], source_kind=pending["kind"], admin_owned=True)
    if scope == access.DEPARTMENT_ADMIN and gaps.enabled():
        labels = {"unresolved": "预计涉及，复测仍未解决", "unexpected": "预览漏列，答案有变化",
                  "other_change": "预览漏列，答复改引其他制度"}
        for task in publication_impact.department_tasks(conn, scope):
            rows.append(dict(kind="发布影响核对", id=task["id"], title=task["question"], stage=labels[task["reason"]],
                             owner=scope.department, started_at=task["created_at"], due=None,
                             overdue=False, reminder=False, escalated=False, filename=task["filename"],
                             version=task["version"], topic=task["topic"]))
    if scope == "admin" and rows:
        targets = []
        for row in rows:
            # A new stage, reassignment or newly collected gap must remain actionable.
            identity = [row["kind"], row.get("source_kind"), row["id"], row["stage"],
                        row["owner"], row["due"], row.get("gap_activity")]
            key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
            row["completion_key"] = key
            targets.append(completion_target(row))
        completed = set()
        for start in range(0, len(targets), 400):
            batch = targets[start:start + 400]
            placeholders = ",".join("?" for _ in batch)
            completed.update(record[0] for record in conn.execute(
                f"SELECT target FROM audit_events WHERE action=? AND target IN ({placeholders})",
                (COMPLETED_ACTION, *batch)))
        for row, target in zip(rows, targets):
            row["admin_completed"] = target in completed
        if not scan:
            rows = [row for row in rows if not row["admin_completed"]]
    rows.sort(key=lambda x: (not (x["overdue"] or x["escalated"]), x["due"] if x["due"] is not None else x["started_at"], x["id"]))
    if scope == access.DEPARTMENT_ADMIN:
        # Preserve SLA ordering for other work and the boundary between overdue and upcoming tasks.
        for overdue in (True, False):
            positions = [i for i, row in enumerate(rows) if row["kind"] == "知识缺口" and row["overdue"] == overdue]
            ranked = sorted((rows[i] for i in positions),
                            key=lambda row: (row["recurring"], row["asker_count"], row["frequency"]), reverse=True)
            for i, row in zip(positions, ranked):
                rows[i] = row
    return rows


COMPLETED_ACTION = "督办已完成"


def completion_target(row):
    return f"{row['kind']} · {row['title'][:120]} · {row['stage']} · {row['completion_key']}"


class DeadlineCompletion(BaseModel):
    keys: list[str] = Field(min_length=1)


def router(current_user, fresh_role, require_admin, require_kb, upload):
    api = APIRouter(prefix="/api/closure")

    @api.get("/deadlines")
    def inbox(actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            return deadlines(conn, actor, fresh_role(conn,actor), time.time())

    @api.post("/publication-tasks/{task_id}/review", status_code=204)
    def acknowledge_publication(task_id: str, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = fresh_role(conn, actor)
            if not gaps.enabled() or not publication_impact.department_tasks(conn, scope, task_id):
                raise HTTPException(404, "待核对事项不存在")
            conn.execute("UPDATE publication_tasks SET reviewed_at=?,reviewed_by=? WHERE id=? AND reviewed_at IS NULL",
                         (time.time(), actor["username"], task_id))

    @api.post("/deadlines/complete")
    def complete_deadlines(payload: DeadlineCompletion, actor=Depends(current_user)):
        requested = set(payload.keys)
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            require_admin(conn, actor)
            active = deadlines(conn, actor, access.Scope("admin"), time.time())
            matched = [row for row in active if row["completion_key"] in requested]
            for row in matched:
                db.audit(conn, actor["username"], COMPLETED_ACTION, completion_target(row))
            return {"completed": len(matched)}

    @api.post("/tickets/{item}/archive")
    def archive(item: str, payload: Archive, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = fresh_role(conn, actor)
            if scope not in {"admin", access.DEPARTMENT_ADMIN}:
                raise HTTPException(403, "需要负责人权限")
            ticket = conn.execute(f"""SELECT t.status,t.closed_at,t.department,t.assignee_id,t.department_key,c.kb_id,COALESCE({REQUESTER_CAN_CONFIRM},0) AS can_confirm
                FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
                JOIN knowledge_bases k ON k.id=c.kb_id LEFT JOIN users employee ON employee.id=t.owner_id
                WHERE t.id=? AND k.deleting=0""", (item,)).fetchone()
            if ticket and ticket["department_key"]:
                if scope != access.DEPARTMENT_ADMIN or scope.department != ticket["department"] or ticket["assignee_id"] != actor["id"]:
                    raise HTTPException(403, "请由责任部门负责人核实")
                require_kb(conn, ticket["kb_id"], actor)
            else:
                require_admin(conn, actor)
            if not ticket or ticket["status"] != "resolved" or ticket["closed_at"] or ticket["can_confirm"]:
                raise HTTPException(409, "仅可接管提问人已停用或已失去知识库访问权的待确认工单")
            if not payload.note.strip():
                raise HTTPException(422, "请填写核实依据")
            now = gaps.timestamp()
            conn.execute("UPDATE review_tickets SET closed_at=?,updated_at=?,revision=revision+1 WHERE id=?",
                         (now,now,item))
            queue_review(conn, "ticket", item, "publish" if ticket["department_key"] else "review", actor["username"])
            # Keep the reason even after the knowledge reviewer records their own decision.
            db.audit(conn, actor["username"], "提问人无法确认工单人工归档", item)
            conn.execute("UPDATE closure_reviews SET archive_note=? WHERE kind='ticket' AND source_id=?",
                         (payload.note.strip(),item))
        return {"status": "archived"}

    @api.get("/alerts")
    def alerts(actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            require_admin(conn,actor)
            return db.rows(conn.execute("""SELECT a.* FROM closure_alerts a
                WHERE a.kind<>'原题回归' AND NOT EXISTS (SELECT 1 FROM review_tickets t WHERE t.id=a.source_id
                    AND t.department_key IS NOT NULL AND a.kind IN ('人工工单','结单知识补充','结单知识复核'))
                AND NOT EXISTS (SELECT 1 FROM knowledge_gaps g WHERE a.kind='知识缺口'
                    AND g.id=a.source_id AND g.rule_version IN (?,?))
                ORDER BY a.created_at DESC LIMIT 100""", (gaps.DEPARTMENT_RULE, gaps.ARCHIVED_RULE)))

    @api.post("/tickets/{item}/supplement", status_code=204)
    def supplement(item: str, payload: Supplement, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = fresh_role(conn, actor)
            if scope != access.DEPARTMENT_ADMIN:
                raise HTTPException(403, "需要部门管理员提交补充知识")
            ticket = conn.execute("""SELECT c.kb_id,t.revision FROM review_tickets t
                JOIN conversations c ON c.id=t.conversation_id
                WHERE t.id=? AND t.department=? AND t.department_key IS NULL AND t.closed_at IS NOT NULL""", (item, scope.department)).fetchone()
            if not ticket:
                raise HTTPException(404, "本部门无此已结工单")
            require_kb(conn, ticket["kb_id"], actor)
            if payload.revision is not None and payload.revision != ticket["revision"]:
                raise HTTPException(409, "工单已有更新，请核对最新内容和草稿")
            body = payload.body.strip()
            if closure_knowledge.placeholder(body):
                raise HTTPException(422, closure_knowledge.QUALITY_MESSAGE)
            changed = conn.execute("""UPDATE closure_reviews SET outcome='submitted',note=?,reviewer=?,reviewed_at=?
                WHERE kind='ticket' AND source_id=? AND suggestion='publish'
                  AND outcome IS NULL AND document_id IS NULL""", (body, actor["username"], gaps.timestamp(), item))
            if changed.rowcount != 1:
                raise HTTPException(409, "知识处理状态已更新，请刷新工单")
            db.audit(conn, actor["username"], "部门补充工单知识并提交复核", item)

    @api.get("/reviews")
    def reviews(actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            require_admin(conn,actor)
            return review_list(conn)

    @api.get("/reviews/{kind}/{item}/sources")
    def review_sources(kind: Literal["ticket", "alarm"], item: str, kb_id: str, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            require_admin(conn, actor)
            source = conn.execute(f"""SELECT s.*,r.outcome,r.document_id,r.source_chunk_id,r.source_version,r.source_excerpt,
                {REVIEW_STATE} AS review_state FROM ({SOURCES[kind]}) s
                LEFT JOIN closure_reviews r ON r.kind=? AND r.source_id=s.id {REVIEW_JOINS}
                WHERE s.id=?""", (kind, item)).fetchone()
            if not source or source["department_key"]:
                raise HTTPException(404, "已结工单不存在")
            if source["review_state"] != "review":
                raise HTTPException(409, "工单当前不在总管理员复核阶段")
            if source["kb_id"] and source["kb_id"] != kb_id:
                raise HTTPException(422, "请选择工单关联的知识库")
            require_kb(conn, kb_id, actor)
            reader = access.Scope("admin")
            if kind == "ticket":
                reader = access.Scope(source["requester_role"] or "user", source["requester_department"])
                require_kb(conn, kb_id, reader)
            question = source_question(source)
            result = suggested_sources(conn, kb_id, reader, question)
            result["comparison"] = compare_clause(conn, kb_id, reader, question, source)
            return result

    @api.post("/reviews/{kind}/{item}")
    def decide(kind: Literal["ticket","alarm"], item: str, payload: Decision, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = fresh_role(conn, actor)
            if scope not in {"admin", access.DEPARTMENT_ADMIN}:
                raise HTTPException(403, "需要管理员权限")
            source = conn.execute(f"SELECT * FROM ({SOURCES[kind]}) s WHERE id=?", (item,)).fetchone()
            if source is None:
                raise HTTPException(404,"已结工单不存在")
            limited = bool(source["department_key"])
            if limited:
                if scope != access.DEPARTMENT_ADMIN or not scope.department or scope.department != source["department"]:
                    raise HTTPException(403, "请由责任部门管理员复核")
                require_kb(conn, source["kb_id"], actor)
                if payload.revision != source["revision"]:
                    raise HTTPException(409, "工单知识已更新，请刷新后复核")
                if payload.outcome == "existing":
                    raise HTTPException(422, "请选择发布部门知识或仅适用本次")
                if payload.outcome == "publish" and (payload.audience != "department" or payload.department != scope.department):
                    raise HTTPException(422, "工单经验只可发布至责任部门")
            else:
                require_admin(conn,actor)
            prior = conn.execute(f"""SELECT r.outcome,r.reviewed_at,{REVIEW_STATE} AS review_state FROM ({SOURCES[kind]}) s
                JOIN closure_reviews r ON r.kind=? AND r.source_id=s.id {REVIEW_JOINS}
                WHERE s.id=?""",(kind,item)).fetchone()
            if not limited and prior and prior["review_state"] == "supplement":
                raise HTTPException(409,"待责任部门提交补充知识")
            if prior and prior["review_state"] not in ({"supplement", "review"} if limited else {"review"}):
                raise HTTPException(409,"工单已复核，请刷新")
            if prior and prior["outcome"] == "submitted" and prior["reviewed_at"] != payload.reviewed_at:
                raise HTTPException(409, "部门已提交补充知识，请刷新并核对正文")
            if not payload.note.strip():
                raise HTTPException(422,"请填写复核说明")
            if (payload.source_chunk_id is None) != (payload.source_version is None) or (
                    payload.source_chunk_id and payload.outcome != "existing"):
                raise HTTPException(422, "请选择完整的依据条款与版本")
            document_id = None
            source_excerpt = None
            if payload.outcome != "individual":
                kb = source["kb_id"] or payload.kb_id
                if not kb or (payload.kb_id and payload.kb_id != kb):
                    raise HTTPException(422,"请选择工单关联的知识库")
                require_kb(conn,kb,actor)
                reader = None
                if kind == "ticket" and source["requester_active"]:
                    reader = access.Scope(source["requester_role"],source["requester_department"])
                    require_kb(conn,kb,reader)
                if payload.outcome == "existing":
                    doc = conn.execute("SELECT id,classification,department FROM documents WHERE kb_id=? AND id=? AND status='ready' AND source_indexed=1",
                                       (kb,payload.document_id)).fetchone()
                    if not doc:
                        raise HTTPException(422,"请选择该知识库内已可检索的依据")
                    if reader is not None and not access.allowed(doc,reader):
                        raise HTTPException(422,"原提问人无权读取该依据")
                    if payload.source_chunk_id:
                        clause_reader = access.Scope(source["requester_role"] or "user", source["requester_department"]) if kind == "ticket" else scope
                        require_kb(conn, kb, clause_reader)
                        query, params = clause_query(clause_reader)
                        row = conn.execute(query + " AND d.id=? AND c.chunk_id=? AND c.version=?",
                                           (kb, *params, doc["id"], payload.source_chunk_id, payload.source_version)).fetchone()
                        policy = confidence.Settings.from_env(source_question(source)).publication_policy
                        if not row or not clause_visible(conn, row, policy, (kb, clause_reader), {}):
                            raise HTTPException(409, "所选条款已变化或无法核验，请重新选择")
                        source_excerpt = row["excerpt"]
                    document_id = doc["id"]
                else:
                    department = access.normalize_department(payload.department) if payload.audience == "department" else None
                    if closure_knowledge.placeholder(payload.body):
                        raise HTTPException(422, closure_knowledge.QUALITY_MESSAGE)
                    if payload.audience == "department" and not department:
                        raise HTTPException(422, "请选择知识适用部门")
                    classification = "restricted" if payload.audience=="admin" else "shared"
                    if reader is not None and not access.allowed({"classification":classification,"department":department},reader):
                        raise HTTPException(422,"该范围不包含原提问人。请选择可读取的范围，或将结论记为仅适用本次。")
                    result = upload(conn,kb_id=kb,filename=f"工单经验-{kind}-{item}.md",
                                    content=payload.body.strip().encode(),source_url=None,department=department,
                                    classification=classification)
                    document_id = result["id"]
            conn.execute("""INSERT INTO closure_reviews(kind,source_id,outcome,note,document_id,source_chunk_id,source_version,source_excerpt,reviewer,reviewed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(kind,source_id) DO UPDATE SET outcome=excluded.outcome,
                note=excluded.note,document_id=excluded.document_id,source_chunk_id=excluded.source_chunk_id,
                source_version=excluded.source_version,source_excerpt=excluded.source_excerpt,source_recheck=0,reviewer=excluded.reviewer,reviewed_at=excluded.reviewed_at""",
                (kind,item,payload.outcome,payload.note.strip(),document_id,payload.source_chunk_id,payload.source_version,source_excerpt,actor["username"],gaps.timestamp()))
            if limited:
                conn.execute("UPDATE review_tickets SET retest_version=NULL,revision=revision+1 WHERE id=?", (item,))
            if kind == "alarm" and document_id and source["kb_id"] is None:
                conn.execute("UPDATE environment_alarm_review_scopes SET kb_id=? WHERE alarm_id=? AND kb_id IS NULL",
                             (kb, item))
            db.audit(conn,actor["username"],"结单知识复核 "+payload.outcome,item)
        return {"document_id":document_id}
    return api


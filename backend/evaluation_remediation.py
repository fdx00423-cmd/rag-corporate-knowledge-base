"""Accountability for failed evaluation samples. Each revision has one durable event."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
import json
import logging
import hashlib
from time import time

import access
import db
import gaps
import feedback

TABLES = {
    "evaluation_edition_tasks": """sample_id VARCHAR(128) PRIMARY KEY, signature VARCHAR(64) NOT NULL,
        started_at DOUBLE NOT NULL, FOREIGN KEY(sample_id) REFERENCES evaluation_samples(id) ON DELETE CASCADE""",
    "evaluation_initial_failures": """sample_id VARCHAR(128) PRIMARY KEY, attempts INTEGER NOT NULL,
        first_failed DOUBLE NOT NULL, FOREIGN KEY(sample_id) REFERENCES evaluation_samples(id) ON DELETE CASCADE""",
    "quality_weekly_reports": """week_start VARCHAR(10) PRIMARY KEY, generated_at VARCHAR(40) NOT NULL, report LONGTEXT NOT NULL""",
    "evaluation_retries": """sample_id VARCHAR(64) PRIMARY KEY, revision INTEGER NOT NULL,
        attempts INTEGER NOT NULL, retry_due DOUBLE NOT NULL, lease_until DOUBLE NOT NULL""",
    "evaluation_remediations": """sample_id VARCHAR(64) PRIMARY KEY, kb_id VARCHAR(64) NOT NULL,
        source_run VARCHAR(64) NOT NULL, test_run VARCHAR(64), stage VARCHAR(20) NOT NULL,
        owner_id BIGINT, submitted_by BIGINT, revision INTEGER NOT NULL, updated_at VARCHAR(40) NOT NULL""",
    "evaluation_remediation_events": """sample_id VARCHAR(64) NOT NULL, revision INTEGER NOT NULL,
        stage VARCHAR(20) NOT NULL, actor VARCHAR(255) NOT NULL, note VARCHAR(1500) NOT NULL,
        run_id VARCHAR(64), created_at VARCHAR(40) NOT NULL, PRIMARY KEY(sample_id,revision)""",
}
STAGES = {"paused": "纠错待复核", "dispatch": "待派工", "assigned": "待整改", "submitted": "待复测", "review": "待验收", "closed": "已关单", "retired": "样本失效归档"}


def failures(result):
    reasons = []
    if not result["action_match"]:
        reasons.append("实际处置与预期不同")
    if result["retrieved_count"] < result["expected_count"]:
        reasons.append("未召回全部指定证据")
    if result["cited_count"] < result["expected_count"]:
        reasons.append("未引用全部指定证据")
    return reasons


ACTION_LABELS = {"answer": "回答", "refuse": "拒答", "clarify": "澄清", "handoff": "转人工"}


def evidence_gaps(result, actual_key, count_key):
    missing = max(0, result["expected_count"] - result[count_key])
    if not missing:
        return []
    expected = result.get("sample_snapshot", {}).get("citations") or []
    actual = result.get(actual_key)
    if actual is not None:
        seen = {r["chunk_id"] for r in actual}
        absent = {r["chunk_id"]: r for r in expected if r["chunk_id"] not in seen}
        if len(absent) == missing:
            return [" · ".join(str(r[k]) for k in ("filename", "location") if r.get(k)) or "指定条款"
                    for r in absent.values()]
    return [f"{missing} 条（历史记录未保留完整明细）"]


def result_brief(result):
    return {"action": ACTION_LABELS.get(result["actual_action"], result["actual_action"]),
            "expected_action": ACTION_LABELS.get(result["expected_action"], result["expected_action"]),
            "retrieved": f'{result["retrieved_count"]}/{result["expected_count"]}',
            "cited": f'{result["cited_count"]}/{result["expected_count"]}',
            "missing_retrieved": evidence_gaps(result, "input_sources", "retrieved_count"),
            "missing_cited": evidence_gaps(result, "citations", "cited_count")}


def assessment_brief(conn, row):
    def read_run(run_id):
        record = conn.execute("SELECT result FROM evaluation_results WHERE run_id=? AND sample_id=?",
                              (run_id, row["sample_id"])).fetchone()
        return json.loads(record["result"]) if record else None

    original = read_run(row["source_run"])
    if not original:
        return None
    before = result_brief(original)
    latest = read_run(row["test_run"]) if row["test_run"] else None
    after = result_brief(latest) if latest else None
    question = gaps.redact(original["question"], 300)
    assignment = [f"原题：{question}", f'预期{before["expected_action"]}，原评估实际{before["action"]}。']
    expected_answer = (original.get("sample_snapshot") or {}).get("expected_answer")
    if expected_answer:
        assignment.append("期望答复：" + gaps.redact(expected_answer, 200))
    diff = []
    if after:
        diff = [f'处置：{before["action"]} → {after["action"]}（预期{after["expected_action"]}）',
                f'指定证据召回：{before["retrieved"]} → {after["retrieved"]}',
                f'指定证据引用：{before["cited"]} → {after["cited"]}']
        if original.get("text_match") is not None and latest.get("text_match") is not None:
            match = {True: "包含", False: "未包含"}
            diff.append(f'期望答案原文：{match[original["text_match"]]} → {match[latest["text_match"]]}')
    for key, label in (("missing_retrieved", "未召回"), ("missing_cited", "未引用")):
        if before[key]:
            assignment.append(label + "：" + "、".join(before[key]))
        if after and after[key]:
            diff.append("复测仍" + label + "：" + "、".join(after[key]))
    def draft(lines):
        note = "\n".join(lines)
        return note if len(note) <= 1000 else note[:999] + "…"
    def display(result):
        if not result:
            return None
        keys = ("sample_id", "question", "actual_answer", "expected_action", "actual_action",
                "cited_count", "expected_count", "retrieved_count")
        return {**{k: result.get(k) for k in keys},
                "sample_snapshot": {"expected_answer": (result.get("sample_snapshot") or {}).get("expected_answer") or ""}}
    return {"revision": row["revision"], "original": display(original), "latest": display(latest),
            "assignment": draft(assignment), "comparison": diff, "acceptance": draft(diff),
            "before": before, "after": after}


def readable_brief(conn, task_row, run_id, scope, user_id):
    permitted, params = access.predicate(scope)
    for run in {task_row["source_run"], run_id}:
        record = conn.execute("SELECT result FROM evaluation_results WHERE sample_id=? AND run_id=?",
                              (task_row["sample_id"], run)).fetchone()
        if not record:
            return False
        snap = json.loads(record["result"]).get("sample_snapshot") or {}
        requester = conn.execute("SELECT department FROM users WHERE id=?", (snap.get("owner_id"),)).fetchone()
        if user_id != snap.get("owner_id") and not (requester and scope.department and requester["department"] == scope.department):
            return False
        documents = {ref.get("document_id") for ref in snap.get("citations", [])}
        for doc in documents:
            if not conn.execute(f"SELECT d.id FROM documents d WHERE d.kb_id=? AND d.id=? AND {permitted}",
                                (task_row["kb_id"], doc, *params)).fetchone():
                return False
    return True


def task(conn, sample):
    return conn.execute("SELECT * FROM evaluation_remediations WHERE sample_id=?", (sample,)).fetchone()


def event(conn, sample, revision, stage, actor, note, run=None):
    conn.execute("""INSERT INTO evaluation_remediation_events
        (sample_id,revision,stage,actor,note,run_id,created_at) VALUES(?,?,?,?,?,?,?)""",
        (sample, revision, stage, actor, note, run, gaps.timestamp()))


def move(conn, row, stage, actor, note, *, owner=None, sender=None, run=None, source=None, event_run=None):
    changed = conn.execute("""UPDATE evaluation_remediations SET stage=?,owner_id=?,submitted_by=?,
        source_run=?,test_run=?,revision=revision+1,updated_at=? WHERE sample_id=? AND revision=?""",
        (stage, owner, sender, source or row["source_run"], run, gaps.timestamp(), row["sample_id"], row["revision"]))
    if changed.rowcount != 1:
        raise HTTPException(409, "任务已更新，请刷新后重试")
    conn.execute("DELETE FROM evaluation_retries WHERE sample_id=?", (row["sample_id"],))
    event(conn, row["sample_id"], row["revision"]+1, stage, actor, note, event_run or run or source)


def assignment_options(conn, row):
    try:
        sample, _, refs = feedback.sample_for_run(conn, row["sample_id"])
        reader = access.Scope(sample["owner_role"], sample["department"])
        feedback.require_sample_scope(conn, sample["kb_id"], reader, sample["active"])
    except HTTPException:
        return [], "原样本、账号或引用需复核"

    context = conn.execute("""
        SELECT g.owner_department,g.assigned_username,k.department AS kb_department
        FROM badcases b JOIN conversations c ON c.id=b.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id
        LEFT JOIN gap_occurrences o ON o.conversation_id=b.conversation_id AND o.answer_message_id=b.answer_message_id
        LEFT JOIN knowledge_gaps g ON g.id=o.gap_id
        WHERE b.id=? AND b.status='in_evaluation'
    """, (sample["badcase_id"],)).fetchone()
    if not context or sample["kb_id"] != row["kb_id"]:
        return [], "原案例待复核"

    documents = {ref["document_id"] for ref in refs}
    departments = set()
    permitted, params = access.predicate(reader)
    for doc in documents:
        source = conn.execute(f"SELECT d.department FROM documents d WHERE d.id=? AND d.kb_id=? AND {permitted}",
                              (doc, row["kb_id"], *params)).fetchone()
        if source and source["department"]:
            departments.add(source["department"])
    if context["owner_department"]:
        departments.add(context["owner_department"])
    departments.discard(gaps.UNKNOWN_DEPARTMENT)
    if not departments:
        fallback = context["kb_department"] or sample["department"]
        if fallback and fallback != gaps.UNKNOWN_DEPARTMENT:
            departments.add(fallback)

    history = {}
    for previous in conn.execute("""
        SELECT t.owner_id,s.badcase_id,s.citations
        FROM evaluation_remediations t JOIN evaluation_samples s ON s.id=t.sample_id
        WHERE t.stage='closed' AND t.kb_id=? AND t.owner_id IS NOT NULL
    """, (row["kb_id"],)):
        related = previous["badcase_id"] == sample["badcase_id"] or any(
            ref["document_id"] in documents for ref in json.loads(previous["citations"]))
        if related:
            person = previous["owner_id"]
            history[person] = history.get(person, 0) + 1

    candidates = []
    for user in conn.execute("""SELECT id,username,department,role,department_admin FROM users
                                WHERE active=1 ORDER BY username"""):
        if departments and user["department"] not in departments:
            continue
        past = history.get(user["id"], 0)
        manager = user["role"] == "user" and user["department_admin"] and user["department"] in departments
        if not manager and not past:
            continue
        scope = access.Scope(user["role"], user["department"])
        permitted, params = access.knowledge_predicate(scope)
        if not conn.execute(f"SELECT k.id FROM knowledge_bases k WHERE k.id=? AND k.deleting=0 AND {permitted}",
                            (row["kb_id"], *params)).fetchone():
            continue
        permitted, params = access.predicate(scope)
        if any(not conn.execute(f"SELECT d.id FROM documents d WHERE d.id=? AND d.kb_id=? AND {permitted}",
                                (doc, row["kb_id"], *params)).fetchone() for doc in documents):
            continue
        assigned = manager and context["assigned_username"] == user["username"]
        reasons = []
        if assigned:
            reasons.append("原缺口负责人")
        if past:
            reasons.append(f"同案例或同制度已验收 {past} 次")
        if manager:
            reasons.append(user["department"] + "管理员")
        candidates.append({"id": user["id"], "username": user["username"], "reason": " · ".join(reasons),
                           "assigned": bool(assigned), "past": past})
    candidates.sort(key=lambda person: (not person["assigned"], -person["past"]))
    if len(departments) > 1:
        return candidates, "责任部门与制度归属涉及多个部门，请人工确认"
    if not departments:
        return candidates, "未确定责任部门，请人工确认"
    if not candidates:
        return [], "暂无具备相关权限的部门管理员或历史处理人"
    return candidates, "有多名可选负责人，请人工确认" if len(candidates) > 1 else ""


def auto_assign(conn, row):
    options, hold = assignment_options(conn, row)
    replacing = row["stage"] == "assigned"
    if hold or len(options) != 1:
        if replacing:
            move(conn, row, "dispatch", "系统自动转派", "原负责人已失去处理资格，转总管理员重新指派。"+hold,
                 run=row["test_run"])
        return
    owner = options[0]
    brief = assessment_brief(conn, row)
    note = f"自动指派给 {owner['username']}，依据为{owner['reason']}。"
    if brief:
        note += "\n" + brief["assignment"]
    actor = "系统自动转派" if replacing else "系统自动派工"
    move(conn, row, "assigned", actor, note[:1500], owner=owner["id"], run=row["test_run"],
         event_run=row["source_run"])


def assign_pending(conn):
    for row in conn.execute("SELECT * FROM evaluation_remediations WHERE stage='dispatch'").fetchall():
        auto_assign(conn, row)


def owner_available(conn, row):
    owner = conn.execute(f"""SELECT id,{access.ACCOUNT_ROLE_SQL} AS role,department FROM users
        WHERE id=? AND active=1""", (row["owner_id"],)).fetchone()
    if not owner:
        return False
    scope = access.Scope(owner["role"], owner["department"])
    permitted, params = access.knowledge_predicate(scope)
    if not conn.execute(f"SELECT k.id FROM knowledge_bases k WHERE k.id=? AND k.deleting=0 AND {permitted}",
                        (row["kb_id"], *params)).fetchone():
        return False
    sample = conn.execute("SELECT citations FROM evaluation_samples WHERE id=?", (row["sample_id"],)).fetchone()
    if not sample:
        return False
    permitted, params = access.predicate(scope)
    for ref in json.loads(sample["citations"]):
        if not conn.execute(f"SELECT d.id FROM documents d WHERE d.kb_id=? AND d.id=? AND {permitted}",
                            (row["kb_id"], ref["document_id"], *params)).fetchone():
            return False
    # A manual assignment may intentionally designate a specialist outside the candidate list.
    latest = conn.execute("""SELECT actor FROM evaluation_remediation_events WHERE sample_id=? AND stage='assigned'
        AND actor<>'系统自动复测' ORDER BY revision DESC LIMIT 1""", (row["sample_id"],)).fetchone()
    if latest and latest["actor"] in ("系统自动派工", "系统自动转派"):
        options, _ = assignment_options(conn, row)
        return any(person["id"] == owner["id"] for person in options)
    return True


def refresh_assignments(stop):
    with db.connect() as conn:
        pending = conn.execute("SELECT * FROM evaluation_remediations WHERE stage IN ('dispatch','assigned')").fetchall()
    for row in pending:
        if stop.is_set():
            break
        with db.connect() as conn:
            if row["stage"] == "assigned":
                if owner_available(conn, row):
                    continue
            else:
                options, hold = assignment_options(conn, row)
                if hold or len(options) != 1:
                    continue
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = task(conn, row["sample_id"])
            if not current or current["revision"] != row["revision"] or current["stage"] != row["stage"]:
                continue
            if current["stage"] == "assigned" and owner_available(conn, current):
                continue
            auto_assign(conn, current)


def observe(conn, result, actor, *, auto=True):
    reasons = failures(result)
    if not reasons:
        return
    sample, run = result["sample_id"], result["run_id"]
    row = task(conn, sample)
    note = "；".join(reasons)
    if not row:
        conn.execute("""INSERT INTO evaluation_remediations
            (sample_id,kb_id,source_run,stage,revision,updated_at) VALUES(?,?,?,'dispatch',1,?)""",
            (sample, result["sample_snapshot"]["kb_id"], run, gaps.timestamp()))
        event(conn, sample, 1, "dispatch", actor, note, run)
    elif row["stage"] in ("closed", "retired"):
        move(conn, row, "dispatch", actor, note, source=run)
    elif row["stage"] == "review":
        move(conn, row, "assigned", actor, note, owner=row["owner_id"], run=run)
        return
    else:
        return
    if auto:
        auto_assign(conn, task(conn, sample))


RETRY_ALERT = 3


def retry_delay(attempts):
    return min(60 * 2 ** min(attempts - 1, 5), 1800)


def initial_failure(conn, sample_id, token, blocked, now):
    # A manual run, correction or newer lease may have finished while the model was busy.
    if not conn.execute("SELECT 1 FROM evaluation_samples WHERE id=? AND initial_token=?",
                        (sample_id, token)).fetchone():
        return
    if blocked:
        conn.execute("DELETE FROM evaluation_initial_failures WHERE sample_id=?", (sample_id,))
        state, due = "needs_review", now
    else:
        previous = conn.execute("SELECT attempts FROM evaluation_initial_failures WHERE sample_id=?",
                                (sample_id,)).fetchone()
        attempts = previous["attempts"] + 1 if previous else 1
        if previous:
            conn.execute("UPDATE evaluation_initial_failures SET attempts=? WHERE sample_id=?", (attempts, sample_id))
        else:
            conn.execute("INSERT INTO evaluation_initial_failures(sample_id,attempts,first_failed) VALUES(?,1,?)",
                         (sample_id, now))
        state, due = "queued", now + retry_delay(attempts)
    conn.execute("""UPDATE evaluation_samples SET initial_state=?,initial_token=NULL,initial_due=?
                    WHERE id=? AND initial_token=?""", (state, due, sample_id, token))


def claim_retest(conn, sample, revision, now):
    row = task(conn, sample)
    if not row or row["stage"] != "submitted" or row["revision"] != revision:
        return False
    retry = conn.execute("SELECT * FROM evaluation_retries WHERE sample_id=?", (sample,)).fetchone()
    if retry:
        if max(retry["lease_until"], retry["retry_due"]) > now:
            return False
        conn.execute("UPDATE evaluation_retries SET lease_until=? WHERE sample_id=?", (now + 900, sample))
    else:
        conn.execute("""INSERT INTO evaluation_retries(sample_id,revision,attempts,retry_due,lease_until)
                        VALUES(?,?,0,0,?)""", (sample, revision, now + 900))
    return True


def run_submitted(stop, execute):
    with db.connect() as conn:
        tasks = conn.execute("""SELECT t.sample_id,t.revision FROM evaluation_remediations t
            LEFT JOIN evaluation_retries r ON r.sample_id=t.sample_id
            WHERE t.stage='submitted' AND COALESCE(r.retry_due,0)<=? AND COALESCE(r.lease_until,0)<=?
            ORDER BY t.updated_at,t.sample_id""", (time(), time())).fetchall()
    for item in tasks:
        if stop.is_set():
            return
        sample, revision = item["sample_id"], item["revision"]
        now = time()
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not claim_retest(conn, sample, revision, now):
                continue
        try:
            execute(sample, revision)
        except Exception as error:
            blocked = isinstance(error, HTTPException) and error.status_code in (401, 403, 404, 409)
            with db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                lease = conn.execute("""SELECT attempts FROM evaluation_retries
                    WHERE sample_id=? AND revision=? AND lease_until=?""", (sample, revision, now + 900)).fetchone()
                if not lease:
                    continue
                if blocked:
                    row = task(conn, sample)
                    move(conn, row, "assigned", "系统自动复测", "原样本、账号或引用已变化，请核对后重新提交或归档。",
                         owner=row["owner_id"], sender=row["submitted_by"])
                    continue
                attempts = lease["attempts"] + 1
                delay = retry_delay(attempts)
                conn.execute("""UPDATE evaluation_retries SET attempts=?,retry_due=?,lease_until=0
                                WHERE sample_id=?""", (attempts, time() + delay, sample))
                logging.getLogger(__name__).warning("整改复测异常 sample=%s attempt=%d retry=%ds error=%s",
                                                    sample, attempts, delay, type(error).__name__)


def retire_superseded(conn, case_id=None):
    # Caller holds the same write transaction as sample admission or startup backfill.
    case_filter = "AND s.badcase_id=?" if case_id is not None else ""
    rows = conn.execute(f"""
        SELECT s.id, s.version, s.initial_state, t.*,
               (SELECT MAX(n.version) FROM evaluation_samples n WHERE n.badcase_id=s.badcase_id) AS newest
        FROM evaluation_samples s LEFT JOIN evaluation_remediations t ON t.sample_id=s.id
        WHERE (t.stage NOT IN ('closed','retired') OR s.initial_state IN ('queued','running','needs_review'))
          {case_filter}
          AND EXISTS (SELECT 1 FROM evaluation_samples n WHERE n.badcase_id=s.badcase_id AND n.version>s.version)
    """, (case_id,) if case_id is not None else ()).fetchall()
    for row in rows:
        if row["initial_state"] in ("queued", "running", "needs_review"):
            conn.execute("DELETE FROM evaluation_initial_failures WHERE sample_id=?", (row["id"],))
            conn.execute("""UPDATE evaluation_samples SET initial_state='superseded',initial_token=NULL,
                            initial_due=NULL WHERE id=?""", (row["id"],))
        if row["stage"] and row["stage"] not in ("closed", "retired"):
            note = f"评估样本版本 {row['version']} 已由版本 {row['newest']} 替代，旧版整改单自动归档。"
            move(conn, row, "retired", "系统自动归档", note, owner=row["owner_id"],
                 sender=row["submitted_by"], run=row["test_run"])


def pause_changed_corrections(conn, conversation=None, message=None):
    condition = "AND b.conversation_id=? AND b.answer_message_id=?" if conversation else ""
    rows = conn.execute(f"""SELECT s.id,t.* FROM evaluation_samples s
        JOIN badcases b ON b.id=s.badcase_id
        LEFT JOIN evaluation_remediations t ON t.sample_id=s.id
        WHERE COALESCE(s.correction_id,0) <> COALESCE({feedback.LATEST_CORRECTION},0)
          AND NOT EXISTS (SELECT 1 FROM evaluation_samples n WHERE n.badcase_id=b.id AND n.version>s.version)
          {condition}""", (conversation, message) if conversation else ()).fetchall()
    for row in rows:
        conn.execute("""UPDATE evaluation_samples SET initial_state='needs_review',initial_token=NULL,initial_due=NULL
            WHERE id=? AND initial_state IN ('queued','running')""", (row["id"],))
        conn.execute("DELETE FROM evaluation_initial_failures WHERE sample_id=?", (row["id"],))
        if row["stage"] in ("dispatch", "assigned", "submitted", "review"):
            move(conn, row, "paused", "系统", "员工更新了纠错，已暂停旧版整改，等待复核。",
                 owner=row["owner_id"], sender=row["submitted_by"], run=row["test_run"])


def backfill(conn):
    retire_superseded(conn)
    # Import only the latest historical outcome of the current sample version.
    rows = conn.execute("""SELECT e.result,r.run_by FROM evaluation_results e JOIN evaluation_runs r ON r.run_id=e.run_id
        JOIN evaluation_samples s ON s.id=e.sample_id
        WHERE NOT EXISTS (SELECT 1 FROM evaluation_samples n WHERE n.badcase_id=s.badcase_id AND n.version>s.version)
        AND NOT EXISTS (SELECT 1 FROM evaluation_remediations t WHERE t.sample_id=e.sample_id)
        AND NOT EXISTS (SELECT 1 FROM evaluation_results n JOIN evaluation_runs nr ON nr.run_id=n.run_id
        WHERE n.sample_id=e.sample_id AND (nr.run_at>r.run_at OR (nr.run_at=r.run_at AND nr.run_id>r.run_id)))""").fetchall()
    for row in rows:
        observe(conn, json.loads(row["result"]), row["run_by"], auto=False)
    pause_changed_corrections(conn)


def listing(conn, actor, scope, active=False):
    permitted, params = access.knowledge_predicate(scope)
    clause = " AND t.stage NOT IN ('closed','retired')" if active else ""
    rows = db.rows(conn.execute(f"""SELECT t.*,u.username AS owner,u.active AS owner_active,u.role AS owner_role,
        CASE WHEN ?='admin' THEN s.question END AS task_title, first_event.created_at AS created_at,
        COALESCE(retry.attempts,0) AS retry_count,retry.retry_due,
        CASE WHEN t.stage='dispatch' AND current_event.actor='系统自动转派' THEN 1 ELSE 0 END AS needs_reassignment
        FROM evaluation_remediations t
        LEFT JOIN evaluation_retries retry ON retry.sample_id=t.sample_id AND retry.revision=t.revision
        LEFT JOIN evaluation_remediation_events current_event ON current_event.sample_id=t.sample_id AND current_event.revision=t.revision
        LEFT JOIN evaluation_remediation_events first_event ON first_event.sample_id=t.sample_id AND first_event.revision=1
        LEFT JOIN evaluation_samples s ON s.id=t.sample_id
        LEFT JOIN users u ON u.id=t.owner_id LEFT JOIN knowledge_bases k ON k.id=t.kb_id
        WHERE (?='admin' OR (t.owner_id=? AND k.deleting=0 AND {permitted})){clause}
        ORDER BY t.updated_at DESC,t.sample_id""", (str(scope),str(scope),actor["id"],*params)))
    if scope == "admin" and any(row["stage"] == "review" for row in rows):
        admins = conn.execute("SELECT id,username FROM users WHERE active=1 AND role='admin'").fetchall()
        for row in rows:
            if row["stage"] != "review":
                continue
            # Stable across scans. Removing a reviewer only reroutes their tasks.
            reviewer = max((u for u in admins if u["id"] != row["submitted_by"]),
                           key=lambda u: hashlib.sha256(f"{row['sample_id']}:{u['id']}".encode()).digest(),
                           default=None)
            row["reviewer_id"] = reviewer["id"] if reviewer else None
            row["reviewer"] = reviewer["username"] if reviewer else None
    return rows


class BatchItem(BaseModel):
    sample_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1)


class BatchChange(BaseModel):
    items: list[BatchItem] = Field(min_length=2, max_length=100)
    note: str = Field(min_length=1, max_length=1000)
    owner_id: int | None = None


def batch_key(conn, row, scope):
    sample, _, refs = feedback.sample_for_run(conn, row["sample_id"])
    reader = access.Scope(sample["owner_role"], sample["department"])
    feedback.require_sample_scope(conn, row["kb_id"], reader, sample["active"])
    feedback.require_sample_scope(conn, row["kb_id"], scope, True)
    if not refs:
        return None, []
    permitted, params = access.predicate(scope)
    documents = sorted({(ref["document_id"], ref["version"]) for ref in refs})
    names = []
    for document, version in documents:
        doc = conn.execute(f"SELECT d.filename FROM documents d WHERE d.kb_id=? AND d.id=? AND d.version=? AND {permitted}",
                           (row["kb_id"], document, version, *params)).fetchone()
        if not doc:
            raise HTTPException(403, "无权处理该制度的整改")
        names.append(f"{doc['filename']} v{version}")
    failure = conn.execute("SELECT result FROM evaluation_results WHERE sample_id=? AND run_id=?",
                           (row["sample_id"], row["test_run"] or row["source_run"])).fetchone()
    if not failure:
        return None, []
    reasons = tuple(failures(json.loads(failure["result"])))
    key = (row["kb_id"], tuple(documents), sample["cause"], reasons, row["stage"], row["owner_id"])
    return key, names


def grouped_tasks(conn, actor, scope):
    groups = {}
    for row in listing(conn, actor, scope, active=True):
        if row["stage"] not in ("dispatch", "assigned"):
            continue
        try:
            key, names = batch_key(conn, row, scope)
        except HTTPException:
            continue
        if not key:
            continue
        group = groups.setdefault(key, {"documents": names, "cause": feedback.CAUSES.get(key[2], key[2]),
            "reasons": key[3], "stage": row["stage"], "owner": row["owner"], "owner_id": row["owner_id"], "items": []})
        group["items"].append({field: row[field] for field in ("sample_id", "revision", "task_title")})
    return [group for group in groups.values() if len(group["items"]) > 1]


class Change(BaseModel):
    revision: int = Field(ge=1)
    note: str = Field(default="", max_length=1000)
    owner_id: int | None = None
    uses_brief: bool = False


def check(row, revision, stages):
    if row is None:
        raise HTTPException(404, "整改任务不存在")
    if row["revision"] != revision or row["stage"] not in stages:
        raise HTTPException(409, "整改任务状态已变化，请刷新")


def router(current_user, fresh_role, require_kb, execute):
    api = APIRouter(prefix="/api/closure/remediations")

    @api.get("")
    def tasks(actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            return listing(conn, actor, fresh_role(conn, actor))

    @api.get("/groups")
    def groups(actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = fresh_role(conn, actor)
            return grouped_tasks(conn, actor, scope) if feedback.enabled() else []

    @api.post("/batch")
    def batch(body: BatchChange, actor=Depends(current_user)):
        note = body.note.strip()
        if not note or len({item.sample_id for item in body.items}) != len(body.items):
            raise HTTPException(422, "请填写说明并核对重复样本")
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = fresh_role(conn, actor)
            if not feedback.enabled():
                raise HTTPException(404, "反馈评估未启用")
            assigning = body.owner_id is not None
            target_scope = scope
            if assigning:
                if scope != "admin":
                    raise HTTPException(403, "仅总管理员可批量派工")
                person = conn.execute(f"SELECT username,{access.ACCOUNT_ROLE_SQL} AS role,department FROM users WHERE id=? AND active=1",
                                      (body.owner_id,)).fetchone()
                if not person:
                    raise HTTPException(422, "请选择有效账号")
                target_scope = access.Scope(person["role"], person["department"])
            expected = None
            tasks = []
            for item in body.items:
                row = task(conn, item.sample_id)
                if not assigning and (not row or row["owner_id"] != actor["id"]):
                    raise HTTPException(403, "仅当前负责人可以批量提交整改")
                check(row, item.revision, ("dispatch",) if assigning else ("assigned",))
                key, _ = batch_key(conn, row, target_scope)
                if not key or (expected and expected != key):
                    raise HTTPException(409, "整改分组已变化，请刷新后再处理")
                expected = key
                tasks.append(row)
            for row in tasks:
                if assigning:
                    move(conn, row, "assigned", actor["username"], f"批量指派给 {person['username']}。{note}",
                         owner=body.owner_id)
                else:
                    move(conn, row, "submitted", actor["username"], note, owner=actor["id"], sender=actor["id"])
            return {"count": len(tasks)}

    @api.get("/{sample}/brief")
    def brief(sample: str, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            if fresh_role(conn, actor) != "admin":
                raise HTTPException(403, "需要总管理员权限")
            row = task(conn, sample)
            if not row:
                raise HTTPException(404, "整改任务不存在")
            if not feedback.enabled():
                raise HTTPException(404, "反馈评估未启用")
            summary = assessment_brief(conn, row)
            if summary and row["stage"] == "dispatch":
                summary["candidates"], summary["assignment_hint"] = assignment_options(conn, row)
            return summary

    @api.get("/{sample}/events")
    def history(sample: str, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = fresh_role(conn, actor)
            row = task(conn, sample)
            if not row or (scope != "admin" and row["owner_id"] != actor["id"]):
                raise HTTPException(404, "整改任务不存在")
            if scope != "admin":
                require_kb(conn, row["kb_id"], scope)
            events = db.rows(conn.execute("SELECT * FROM evaluation_remediation_events WHERE sample_id=? ORDER BY revision", (sample,)))
            if scope != "admin":
                for entry in events:
                    if entry["run_id"] and entry["stage"] in ("assigned", "closed") and entry["actor"] != "系统自动复测":
                        if not readable_brief(conn, row, entry["run_id"], scope, actor["id"]):
                            result = conn.execute("SELECT result FROM evaluation_results WHERE sample_id=? AND run_id=?",
                                                  (sample, entry["run_id"])).fetchone()
                            if result:
                                summary = result_brief(json.loads(result["result"]))
                                entry["note"] = (f'预期{summary["expected_action"]}，实际{summary["action"]}。'
                                                 f'指定证据召回 {summary["retrieved"]}，引用 {summary["cited"]}。')
                            else:
                                entry["note"] = "请联系派工管理员核对处理要求。"
            return events

    @api.post("/{sample}/{action}")
    def change(sample: str, action: str, body: Change, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = fresh_role(conn, actor)
            row = task(conn, sample)
            if scope != "admin" and (action != "submit" or not row or row["owner_id"] != actor["id"]):
                raise HTTPException(403, "没有此操作权限")
            stages = {"assign": ("dispatch","assigned","submitted"), "submit": ("assigned",),
                      "retire": ("dispatch","assigned","submitted","review","paused"),
                      "retest": ("submitted",), "accept": ("review",), "return": ("review","submitted")}
            if action not in stages:
                raise HTTPException(404, "操作不存在")
            check(row, body.revision, stages[action])
            note = body.note.strip()
            if action != "retest" and not note:
                raise HTTPException(422, "请填写处理说明")
            name = actor["username"]
            if action == "assign":
                person = conn.execute(f"SELECT username,{access.ACCOUNT_ROLE_SQL} AS role,department FROM users WHERE id=? AND active=1",
                                      (body.owner_id,)).fetchone()
                if not person:
                    raise HTTPException(422, "请选择有效账号")
                require_kb(conn, row["kb_id"], access.Scope(person["role"],person["department"]))
                move(conn, row, "assigned", name, f"指派给 {person['username']}。{note}", owner=body.owner_id,
                     event_run=row["source_run"] if body.uses_brief else None)
            elif action == "submit":
                if row["owner_id"] != actor["id"]:
                    raise HTTPException(403, "仅当前负责人可以提交整改")
                require_kb(conn, row["kb_id"], scope)
                move(conn, row, "submitted", name, note, owner=actor["id"], sender=actor["id"])
            elif action == "retire":
                try:
                    data, original_user, _ = feedback.sample_for_run(conn, sample)
                    require_kb(conn, data["kb_id"], original_user)
                except HTTPException as error:
                    if error.status_code not in (404, 409):
                        raise
                else:
                    raise HTTPException(409, "样本仍可复测，无需失效归档")
                move(conn, row, "retired", name, note, owner=row["owner_id"], run=row["test_run"])
            elif action == "return":
                if row["stage"] == "review" and row["submitted_by"] == actor["id"]:
                    raise HTTPException(403, "请另一位管理员独立复核")
                move(conn, row, "assigned", name, note, owner=row["owner_id"], run=row["test_run"])
            elif action in ("retest","accept"):
                if row["submitted_by"] == actor["id"]:
                    raise HTTPException(403, "请另一位管理员独立复核")
                if action == "accept":
                    data, original_user, _ = feedback.sample_for_run(conn, sample)
                    require_kb(conn, data["kb_id"], original_user)
                    move(conn, row, "closed", name, note, owner=row["owner_id"], sender=row["submitted_by"], run=row["test_run"])
        if action == "retest":
            return execute([sample], actor, single=True, remediation_revision=body.revision)
        return {"ok": True}
    return api

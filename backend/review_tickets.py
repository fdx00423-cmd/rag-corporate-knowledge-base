"""Assignment and lifecycle of employee support tickets."""

import hashlib
import json
import re
from uuid import uuid4

from fastapi import HTTPException

import access
import citations
import confidence
import closure
import closure_knowledge
import db
import gaps
import ontology
import rag


DEPARTMENT_SIGNALS = {
    "财务部": r"财务|报销|发票|对账|预算|付款|结账|税务|备用金|差旅|票据",
    "人力资源部": r"人力资源|工资|薪酬|社保|公积金|考勤|请假|招聘|入职|离职|员工证明",
    "行政部": r"行政办公|门禁|办公用品|会议室|访客|印章|用印|固定资产|设备领取",
    "研发部": r"软件研发|研发交付|代码评审|需求评审|接口联调|提测",
    "运维部": r"运维|服务器|vpn|备份|网络故障|告警|账号解锁|权限工单",
    "销售部": r"销售(?:业务|流程|合同|订单|目标|报价)|客户报价|商机|渠道合作|投标",
    "采购部": r"采购|请购|比价|供应商",
    "客户服务部": r"客服|客户服务|客户支持|投诉|客户工单|客户回访",
}

STATUS = "CASE WHEN t.closed_at IS NOT NULL THEN 'closed' ELSE t.status END"
HOME_QUEUE = "owner.role='user' AND owner.department_admin=0 AND owner.department=t.department"
LIVE_ASSIGNEE = f"""assigned.active=1 AND ((assigned.role='admin' AND t.department_key IS NULL AND (t.department IS NULL OR
    NOT EXISTS (SELECT 1 FROM users owner WHERE owner.id=t.owner_id AND {HOME_QUEUE}))) OR
    (assigned.role='user' AND assigned.department_admin=1 AND assigned.department=t.department))"""
FIELDS = f"""t.id, {STATUS} AS status, t.department, (t.department_key IS NOT NULL) AS department_only,
    CASE WHEN {LIVE_ASSIGNEE} THEN assigned.username END AS assignee,
    handler.username AS handler, t.accepted_at, t.resolved_at, t.closed_at,
    t.result, t.return_note, t.updated_at, t.revision, knowledge.stage AS knowledge_stage,
    CASE WHEN t.retest_version<0 THEN 1 ELSE 0 END AS retest_failed"""
TABLES = f"""FROM review_tickets t LEFT JOIN users assigned ON assigned.id=t.assignee_id
    LEFT JOIN users handler ON handler.id=t.handler_id
    LEFT JOIN ({closure.TICKET_KNOWLEDGE}) knowledge ON knowledge.id=t.id"""


def route_department(connection, question):
    text = confidence.normalize(question)
    matches = [department for department, pattern in DEPARTMENT_SIGNALS.items() if re.search(pattern, text)]
    if matches:
        if len(matches) == 2 and set(matches) == {"人力资源部", "行政部"} and re.search(r"入职.*(?:设备|领取)", text):
            return "行政部"
        return matches[0] if len(matches) == 1 else None
    key, _, _, _ = gaps.classify(gaps.redact(question, limit=2000))
    department = gaps.OWNER_BY_TOPIC.get(key) or gaps.OWNER_BY_DOMAIN.get(key.split(":", 1)[0])
    if department:
        return department
    names = [name for name in access.departments(connection) if name != gaps.UNKNOWN_DEPARTMENT and name in question]
    return names[0] if len(names) == 1 else None


def department_assignee(connection, department):
    if department is not None:
        return connection.execute("""
            SELECT id FROM users WHERE role='user' AND department_admin=1 AND active=1 AND department=?
            ORDER BY id LIMIT 1
        """, (department,)).fetchone()
    return connection.execute("""
        SELECT id FROM users WHERE role='admin' AND active=1 ORDER BY CASE WHEN username='admin' THEN 0 ELSE 1 END,id LIMIT 1
    """).fetchone()


def default_assignee(connection, department, *, department_first=False):
    assignee = department_assignee(connection, department)
    if assignee is None and department is not None and not department_first:
        assignee = department_assignee(connection, None)
    return assignee["id"] if assignee else None


def department_can_access(connection, conversation_id, department):
    permitted, params = access.knowledge_predicate(access.Scope(access.DEPARTMENT_ADMIN, department))
    return connection.execute(f"""
        SELECT 1 FROM conversations c JOIN knowledge_bases k ON k.id=c.kb_id
        WHERE c.id=? AND k.deleting=0 AND {permitted}
    """, (conversation_id, *params)).fetchone() is not None


def employee_department(connection, owner_id):
    row = connection.execute("""
        SELECT department FROM users WHERE id=? AND role='user' AND department_admin=0
    """, (owner_id,)).fetchone()
    department = access.normalize_department(row["department"]) if row else None
    return None if department == gaps.UNKNOWN_DEPARTMENT else department


def route(connection, conversation_id, question, owner_id, department=None):
    home = employee_department(connection, owner_id)
    if home:
        if department_can_access(connection, conversation_id, home):
            return home, default_assignee(connection, home, department_first=True)
        return home, None
    department = department or route_department(connection, question)
    if department and not department_can_access(connection, conversation_id, department):
        department = None
    return department, default_assignee(connection, department)


def department_route(connection, conversation_id, owner_id, question, previous=None):
    row = connection.execute("SELECT department FROM users WHERE id=?", (owner_id,)).fetchone()
    home = access.normalize_department(row["department"]) if row else None
    department = (home if home and home != gaps.UNKNOWN_DEPARTMENT else previous or route_department(connection, question))
    if not department or not department_can_access(connection, conversation_id, department):
        return department, None
    return department, default_assignee(connection, department, department_first=True)


def reassign_unavailable(connection, *, account_id=None, ticket_id=None, kb_id=None):
    visible = access.employee_knowledge_sql("k", "t.department")
    tickets = connection.execute(f"""
        SELECT t.id,t.department,t.department_key,t.question,t.conversation_id,t.owner_id,t.assignee_id,t.status,{visible} AS department_visible,
            CASE WHEN {HOME_QUEUE} THEN 1 ELSE 0 END AS department_first
        FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id
        JOIN users owner ON owner.id=t.owner_id
        LEFT JOIN users assigned ON assigned.id=t.assignee_id
        WHERE t.status IN ('pending','in_progress') AND k.deleting=0
          AND (COALESCE(({LIVE_ASSIGNEE}),0)=0 OR (assigned.role<>'admin' AND NOT {visible}))
          AND (? IS NULL OR c.kb_id=?)
          AND (? IS NULL OR t.assignee_id=? OR t.assignee_id IS NULL) AND (? IS NULL OR t.id=?)
        ORDER BY t.id
    """, (kb_id, kb_id, account_id, account_id, ticket_id, ticket_id)).fetchall()
    if not tickets:
        return
    now = gaps.timestamp()
    replacements = {}
    for ticket in tickets:
        department_first = bool(ticket["department_first"])
        if ticket["department_key"]:
            department, assignee_id = department_route(connection, ticket["conversation_id"], ticket["owner_id"],
                                                      ticket["question"], ticket["department"])
        else:
            department = ticket["department"] if department_first or ticket["department_visible"] else None
            key = (department, department_first)
            if key not in replacements:
                replacements[key] = default_assignee(connection, department, department_first=department_first)
            assignee_id = None if department_first and not ticket["department_visible"] else replacements[key]
        if (assignee_id is None and ticket["assignee_id"] is None and ticket["status"] == "pending"
                and department == ticket["department"]):
            continue
        connection.execute("""
            UPDATE review_tickets SET department=?,assignee_id=?,handler_id=NULL,accepted_at=NULL,status='pending',
                updated_at=?,revision=revision+1 WHERE id=?
        """, (department, assignee_id, now, ticket["id"]))
        db.audit(connection, "系统", "重新分派人工工单", ticket["id"])


def question_key(question):
    return hashlib.sha256(question.strip().encode("utf-8")).hexdigest()


def repeat_ticket(connection, conversation_id, owner_id, department, key):
    existing = connection.execute("""
        SELECT t.id FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
        JOIN conversations current_room ON current_room.kb_id=c.kb_id
        WHERE current_room.id=? AND t.owner_id=? AND t.department_key=? AND t.closed_at IS NULL
          AND (t.department=? OR (t.department IS NULL AND ? IS NULL))
        ORDER BY t.created_at,t.id LIMIT 1
    """, (conversation_id, owner_id, key, department, department)).fetchone()
    if existing or department is not None:
        return existing
    # A requester who chose a queue for an unclassified question should keep
    # following that ticket. Do not reuse another space's or a former home queue's ticket.
    return connection.execute("""
        SELECT t.id FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
        JOIN conversations current_room ON current_room.kb_id=c.kb_id
        JOIN knowledge_bases k ON k.id=c.kb_id AND k.visibility='public' AND k.deleting=0
        JOIN users u ON u.id=t.owner_id AND u.active=1 AND u.role='user' AND u.department_admin=0
        WHERE current_room.id=? AND current_room.user_id=? AND t.owner_id=? AND t.department_key=?
          AND (u.department IS NULL OR TRIM(u.department)='' OR u.department=?)
          AND t.department IS NOT NULL AND t.closed_at IS NULL
          AND EXISTS (SELECT 1 FROM audit_events a WHERE a.target=t.id AND a.reason_code='ticket_owner_route')
        ORDER BY t.created_at,t.id LIMIT 1
    """, (conversation_id, owner_id, owner_id, key, gaps.UNKNOWN_DEPARTMENT)).fetchone()


def routing_options(connection, ticket, scope):
    """Only the original asker can choose a destination for an unrouted public-space question."""
    if scope != "user" or scope.department not in (None, gaps.UNKNOWN_DEPARTMENT):
        raise HTTPException(403, "已有归属部门的工单由本部门受理")
    if (not ticket["department_key"] or ticket["status"] != "pending" or ticket["closed_at"]
            or ticket["department"] is not None or ticket["assignee_id"] is not None):
        raise HTTPException(409, "这张工单已有受理安排，请刷新查看")
    room = connection.execute("""SELECT 1 FROM conversations c JOIN knowledge_bases k ON k.id=c.kb_id
        WHERE c.id=? AND c.user_id=? AND k.visibility='public' AND k.deleting=0""",
        (ticket["conversation_id"], ticket["owner_id"])).fetchone()
    if not room:
        raise HTTPException(403, "仅可为全员空间中未归属部门的问题选择受理部门")
    rows = connection.execute("""SELECT DISTINCT department FROM users
        WHERE role='user' AND department_admin=1 AND active=1 AND department IS NOT NULL
        AND TRIM(department)<>'' AND department<>? ORDER BY department""", (gaps.UNKNOWN_DEPARTMENT,))
    return [row[0] for row in rows]


def route_by_owner(connection, ticket, scope, actor, payload):
    check_revision(ticket, payload.revision)
    department = payload.department.strip()
    if (department not in routing_options(connection, ticket, scope)
            or not department_can_access(connection, ticket["conversation_id"], department)):
        raise HTTPException(422, "该部门当前无法受理，请重新选择")
    assignee = department_assignee(connection, department)
    if not assignee:
        raise HTTPException(409, "该部门暂无在职管理员，请刷新后重试")
    if repeat_ticket(connection, ticket["conversation_id"], actor["id"], department, ticket["department_key"]):
        raise HTTPException(409, "该部门已有同题未结工单，请先查看原工单")
    changed = connection.execute("""UPDATE review_tickets SET department=?,assignee_id=?,updated_at=?,
        revision=revision+1 WHERE id=? AND revision=? AND owner_id=? AND department IS NULL
        AND assignee_id IS NULL AND status='pending' AND closed_at IS NULL""",
        (department, assignee["id"], gaps.timestamp(), ticket["id"], payload.revision, actor["id"]))
    if changed.rowcount != 1:
        raise HTTPException(409, "工单已更新，请刷新后重试")
    db.audit(connection, actor["username"], "提问人选择受理部门 · " + department,
             ticket["id"], reason_code="ticket_owner_route")
    return own_ticket(connection, ticket["id"], actor["id"])


def create(connection, conversation_id, answer_id, owner_id, question, event_id, *, department_only=False,
           context_question=None):
    key = question_key(context_question or question) if department_only else None
    if key:
        department, assignee_id = department_route(connection, conversation_id, owner_id, question)
    else:
        department, assignee_id = route(connection, conversation_id, question, owner_id)
    # Never override home queues, competing domain signals, or a contextual follow-up.
    gap, original_department = None, department
    if (not department and (not context_question or context_question == question)
            and not any(re.search(pattern, confidence.normalize(question)) for pattern in DEPARTMENT_SIGNALS.values())):
        gap = ontology.fallback_assignment(connection, conversation_id, owner_id, question)
        if gap:
            department, assignee_id = gap["owner_department"], gap["lead_id"]
    if key:
        # Keep an open ticket even if a gap was assigned after it was created.
        for queue in dict.fromkeys((original_department, department)):
            previous = repeat_ticket(connection, conversation_id, owner_id, queue, key)
            if previous:
                connection.execute("INSERT INTO review_ticket_answers(answer_id,ticket_id) VALUES(?,?)",
                                   (answer_id, previous["id"]))
                return own_ticket(connection, previous["id"], owner_id)
    ticket_id = uuid4().hex
    connection.execute("""
        INSERT INTO review_tickets(id,event_id,conversation_id,owner_id,question,answer_message_id,department,assignee_id,department_key)
        VALUES(?,?,?,?,?,?,?,?,?)
    """, (ticket_id, event_id, conversation_id, owner_id, gaps.redact(context_question or question, limit=2000),
          answer_id, department, assignee_id, key))
    if gap:
        db.audit(connection, "system", "本体派单 · " + department, ticket_id,
                 reason_code="ontology_gap_assignment")
    return own_ticket(connection, ticket_id, owner_id)


def backfill(connection):
    connection.execute("""
        UPDATE review_tickets SET answer_message_id=(SELECT message_id FROM confidence_events WHERE id=review_tickets.event_id)
        WHERE answer_message_id IS NULL AND event_id IS NOT NULL
    """)
    connection.execute("""
        UPDATE review_tickets SET closed_at=updated_at WHERE status='resolved' AND result IS NULL AND closed_at IS NULL
    """)
    # Previously escalated unanswered turns must also respect the new department ceiling.
    for old in connection.execute("""
        SELECT t.id,t.question,q.content,t.owner_id,t.conversation_id,t.department,t.status FROM review_tickets t
        LEFT JOIN confidence_events e ON e.id=t.event_id
        JOIN messages a ON a.id=t.answer_message_id AND a.conversation_id=t.conversation_id
        LEFT JOIN messages q ON q.id=COALESCE(e.question_message_id,(SELECT MAX(p.id) FROM messages p
            WHERE p.conversation_id=t.conversation_id AND p.id<a.id AND p.role='user'))
        WHERE t.closed_at IS NULL AND t.department_key IS NULL AND
            (a.citation_status IN ('withheld','no_evidence','unverified') OR e.disposition IN ('handoff','refuse')
             OR (a.citation_status IS NULL AND a.content IN (?,?)))
    """, (rag.NO_EVIDENCE, confidence.REFUSAL)).fetchall():
        if old["status"] == "resolved":
            # Keep the submitted reply and its historical handler while restoring the confirmation queue.
            department, assignee = department_route(connection, old["conversation_id"], old["owner_id"],
                                                    old["question"], old["department"])
            connection.execute("UPDATE review_tickets SET department=?,assignee_id=?,revision=revision+1 WHERE id=?",
                               (department, assignee, old["id"]))
        connection.execute("UPDATE review_tickets SET department_key=? WHERE id=?",
                           (question_key(old["content"] or old["question"]), old["id"]))
    for row in connection.execute("""
        SELECT t.id,t.conversation_id,t.question,t.owner_id,t.department,t.assignee_id
        FROM review_tickets t JOIN users owner ON owner.id=t.owner_id
        WHERE t.status='pending' AND t.closed_at IS NULL AND t.department_key IS NULL AND t.revision=0
          AND (t.assignee_id IS NULL OR (owner.role='user' AND owner.department_admin=0
            AND owner.department IS NOT NULL AND owner.department<>'' AND owner.department<>?
            AND (t.department IS NULL OR t.department<>owner.department OR EXISTS (
                SELECT 1 FROM users a WHERE a.id=t.assignee_id AND a.role='admin'))))
    """, (gaps.UNKNOWN_DEPARTMENT,)).fetchall():
        department, assignee_id = route(connection, row["conversation_id"], row["question"], row["owner_id"], row["department"])
        if department == row["department"] and assignee_id == row["assignee_id"]:
            continue
        connection.execute("""
            UPDATE review_tickets SET department=?,assignee_id=?,updated_at=?,revision=revision+1 WHERE id=?
        """, (department, assignee_id, gaps.timestamp(), row["id"]))
        db.audit(connection, "系统", "重新分派人工工单", row["id"])
    reassign_unavailable(connection)


def disposition(ticket):
    return {"ticket_id": ticket["id"], "ticket_status": ticket["status"], "ticket": ticket}


def history(connection, conversation_id):
    rows = connection.execute(f"""
        SELECT {FIELDS},COALESCE(t.answer_message_id,e.message_id) AS answer_message_id
        {TABLES} LEFT JOIN confidence_events e ON e.id=t.event_id WHERE t.conversation_id=?
    """, (conversation_id,))
    tickets = {}
    for row in rows:
        ticket = dict(row)
        tickets[ticket.pop("answer_message_id")] = ticket
    for row in connection.execute(f"""
        SELECT {FIELDS},l.answer_id {TABLES} JOIN review_ticket_answers l ON l.ticket_id=t.id
        JOIN messages m ON m.id=l.answer_id WHERE m.conversation_id=?
    """, (conversation_id,)):
        ticket = dict(row)
        tickets[ticket.pop("answer_id")] = ticket
    return tickets


def existing(connection, conversation_id, answer_id, event_id):
    row = connection.execute("""
        SELECT id FROM review_tickets WHERE conversation_id=? AND (answer_message_id=? OR event_id=?)
        UNION ALL SELECT l.ticket_id FROM review_ticket_answers l JOIN messages m ON m.id=l.answer_id
        WHERE m.conversation_id=? AND m.id=?
    """, (conversation_id, answer_id, event_id, conversation_id, answer_id)).fetchone()
    return row["id"] if row else None


def own_ticket(connection, ticket_id, user_id):
    row = connection.execute(f"SELECT {FIELDS} {TABLES} WHERE t.id=? AND t.owner_id=?", (ticket_id, user_id)).fetchone()
    if row is None:
        raise HTTPException(404, "工单不存在")
    return dict(row)


GRAPH_PENDING = """EXISTS (SELECT 1 FROM messages graph_answer
    WHERE graph_answer.id=t.answer_message_id AND graph_answer.conversation_id=t.conversation_id
    AND graph_answer.graph_thread_id IS NOT NULL AND graph_answer.status!='done')"""


def needs_graph_resume(connection, ticket_id):
    return bool(connection.execute(f"SELECT {GRAPH_PENDING} FROM review_tickets t WHERE t.id=?",
                                   (ticket_id,)).fetchone()[0])


def gap_answer_progress(connection, kb_id, requester, question):
    doc = citations.gap_answer_document(connection, kb_id, requester, question)
    if doc is None:
        return None
    if doc["status"] == "failed":
        return "index_failed"
    if doc["status"] == "ready" and doc["source_indexed"]:
        return "supplemented"
    return "indexing"


def queue(connection, scope, user_id, status, department, limit, offset, ticket_id=None):
    is_admin = scope == "admin"
    department = department if is_admin else scope.department
    permitted, params = access.knowledge_predicate(scope)
    if not is_admin and not scope.department:
        return {"items": [], "has_more": False, "departments": []}
    assignment_scope = "t.department_key IS NULL" if is_admin else "t.department=?"
    assignment_params = () if is_admin else (scope.department,)
    filter_after_progress = status in {"pending", "in_progress", "supplemented"}
    status_filter, status_params = f"(? IS NULL OR {STATUS}=?)", (status, status)
    if status == "supplement":
        status_filter, status_params = "knowledge.stage='supplement'", ()
    elif status == "supplemented":
        status_filter, status_params = "t.closed_at IS NULL AND t.status IN ('pending','in_progress')", ()
    query = f"""
        SELECT {FIELDS},t.question,t.created_at,owner.username,e.reason_codes,{GRAPH_PENDING} AS graph_pending,
            c.kb_id,owner.role AS requester_role,owner.department AS requester_department,
            CASE WHEN owner.active=1 THEN q.content END AS original_question,
            CASE WHEN g.open_stage='in_review' THEN 'in_review'
                 WHEN g.status='resolved' AND o.first_seen<=g.closed_at THEN 'gap_resolved' END AS gap_progress,
            CASE WHEN {LIVE_ASSIGNEE} AND t.assignee_id=? THEN 1 ELSE 0 END AS can_work,
            CASE WHEN {HOME_QUEUE} THEN 1 ELSE 0 END AS department_first
        {TABLES} JOIN users owner ON owner.id=t.owner_id LEFT JOIN confidence_events e ON e.id=t.event_id
        JOIN conversations c ON c.id=t.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id
        LEFT JOIN gap_occurrences o ON o.conversation_id=c.id AND o.answer_message_id=COALESCE(t.answer_message_id,e.message_id)
        LEFT JOIN knowledge_gaps g ON g.id=o.gap_id
        LEFT JOIN messages q ON q.conversation_id=c.id AND q.role='user'
          AND q.id=COALESCE(o.question_message_id,e.question_message_id,(SELECT MAX(p.id) FROM messages p
              WHERE p.conversation_id=c.id AND p.role='user' AND p.id<COALESCE(t.answer_message_id,e.message_id)))
        WHERE k.deleting=0 AND {permitted} AND {assignment_scope} AND {status_filter} AND (? IS NULL OR t.department=?)
          AND (? IS NULL OR t.id=?)
        ORDER BY CASE {STATUS} WHEN 'pending' THEN 0 WHEN 'in_progress' THEN 1 WHEN 'resolved' THEN 2 ELSE 3 END,
                 t.created_at DESC,t.id DESC LIMIT ? OFFSET ?
    """
    args = (user_id, *params, *assignment_params, *status_params, department, department, ticket_id, ticket_id)
    # Progress depends on the original asker's access. Apply offsets to matching rows.
    scan_offset = 0 if filter_after_progress else offset
    skip = offset if filter_after_progress else 0
    batch_size = max(64, limit + 1) if filter_after_progress else limit + 1
    answers = {}
    items = []
    while len(items) <= limit:
        records = db.rows(connection.execute(query, (*args, batch_size, scan_offset)))
        for row in records:
            kb_id, question = row.pop("kb_id"), row.pop("original_question")
            role, requester_department = row.pop("requester_role"), row.pop("requester_department")
            if question:
                key = (kb_id, role, requester_department, question)
                if key not in answers:
                    answers[key] = gap_answer_progress(connection, kb_id, access.Scope(role, requester_department), question)
                row["gap_progress"] = answers[key] or row["gap_progress"]
            row["queue_status"] = row["status"]
            if row["status"] in {"pending", "in_progress"} and row["gap_progress"] in {"supplemented", "gap_resolved"}:
                row["queue_status"] = "supplemented"
            if filter_after_progress and row["queue_status"] != status:
                continue
            if skip:
                skip -= 1
                continue
            row["reasons"] = [confidence.REASONS.get(code, code) for code in json.loads(row.pop("reason_codes") or "[]")]
            if not is_admin and not row["department_only"] and row["knowledge_stage"] == "supplement":
                row["supplement_draft"] = closure_knowledge.reusable_draft(
                    row["result"], row["username"], row["assignee"], row["handler"])
            items.append(row)
            if len(items) > limit:
                break
        if len(records) < batch_size:
            break
        scan_offset += batch_size
    return {"items": items[:limit], "has_more": len(items) > limit,
            "departments": access.departments(connection) if is_admin else []}


def require_ticket(connection, ticket_id, scope, owner_id=None):
    row = connection.execute("SELECT * FROM review_tickets WHERE id=?", (ticket_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "工单不存在")
    if owner_id is not None:
        allowed = row["owner_id"] == owner_id
    else:
        allowed = ((scope == "admin" and not row["department_key"]) or
                   (scope == access.DEPARTMENT_ADMIN and scope.department and row["department"] == scope.department))
    if not allowed:
        raise HTTPException(404, "工单不存在")
    return row


def check_revision(ticket, revision):
    if ticket["revision"] != revision:
        raise HTTPException(409, "工单已更新，请刷新后重试")


def update(connection, ticket, scope, user_id, payload):
    check_revision(ticket, payload.revision)
    action, ticket_id = payload.action, ticket["id"]
    if ticket["closed_at"] or ticket["status"] == "resolved":
        raise HTTPException(409, "工单已处理，请等待员工确认或退回")
    if ticket["department_key"] and (action in {"assign", "escalate"} or scope != access.DEPARTMENT_ADMIN):
        raise HTTPException(403, "未答问题由责任部门管理员处理")
    now = gaps.timestamp()
    if action == "assign":
        if scope != "admin":
            raise HTTPException(403, "只有总管理员可分派工单")
        department = access.normalize_department(payload.department)
        if ticket["department"] and ticket["department"] == employee_department(connection, ticket["owner_id"]) and department != ticket["department"]:
            raise HTTPException(409, "请由本部门负责人接单后按需转交总管理员")
        if department and (department == gaps.UNKNOWN_DEPARTMENT or department not in access.departments(connection)):
            raise HTTPException(422, "请选择有效的责任部门")
        if department and not department_can_access(connection, ticket["conversation_id"], department):
            raise HTTPException(422, "该部门无权访问工单所在知识库，请选择其他队列")
        assignee = department_assignee(connection, department)
        if assignee is None:
            raise HTTPException(422, "该队列没有启用的负责人账号")
        if ticket["department"] == department and ticket["assignee_id"] == assignee["id"]:
            return None
        connection.execute("""
            UPDATE review_tickets SET department=?,assignee_id=?,handler_id=NULL,accepted_at=NULL,
                status='pending',updated_at=?,revision=revision+1 WHERE id=?
        """, (department, assignee["id"], now, ticket_id))
        return "分派人工工单"
    if ticket["assignee_id"] != user_id:
        raise HTTPException(403, "工单已分派给其他负责人")
    if action == "accept":
        if ticket["status"] != "pending":
            raise HTTPException(409, "工单已接单")
        connection.execute("""
            UPDATE review_tickets SET status='in_progress',handler_id=?,accepted_at=?,updated_at=?,revision=revision+1 WHERE id=?
        """, (user_id, now, now, ticket_id))
        return "接单处理人工工单"
    direct_reply = bool(ticket["department_key"] and action == "resolve" and ticket["status"] == "pending")
    if not direct_reply and (ticket["status"] != "in_progress" or ticket["handler_id"] != user_id):
        raise HTTPException(409, "请先接单再提交处理结果")
    if action == "escalate":
        if scope != access.DEPARTMENT_ADMIN or scope.department != ticket["department"]:
            raise HTTPException(403, "只有接单的部门管理员可转交总管理员")
        assignee = department_assignee(connection, None)
        if assignee is None:
            raise HTTPException(409, "当前没有启用的总管理员可接收工单")
        connection.execute("""
            UPDATE review_tickets SET department=NULL,assignee_id=?,handler_id=NULL,accepted_at=NULL,
                status='pending',updated_at=?,revision=revision+1 WHERE id=?
        """, (assignee["id"], now, ticket_id))
        return "部门管理员转交总管理员"
    result = payload.result.strip()
    if not result:
        raise HTTPException(422, "请填写处理结果")
    connection.execute("""
        UPDATE review_tickets SET status='resolved',result=?,resolved_at=?,updated_at=?,handler_id=?,
            accepted_at=COALESCE(accepted_at,?),revision=revision+1 WHERE id=?
    """, (result, now, now, user_id, now, ticket_id))
    return "提交人工工单处理结果"


def respond(connection, ticket, payload):
    check_revision(ticket, payload.revision)
    if ticket["closed_at"] or ticket["status"] != "resolved":
        raise HTTPException(409, "工单当前没有待确认的处理结果")
    now = gaps.timestamp()
    if payload.action == "close":
        connection.execute("""
            UPDATE review_tickets SET closed_at=?,updated_at=?,revision=revision+1 WHERE id=?
        """, (now, now, ticket["id"]))
        return "确认关闭人工工单"
    note = payload.note.strip()
    if not note:
        raise HTTPException(422, "请填写退回原因")
    connection.execute("""
        UPDATE review_tickets SET status='in_progress',return_note=?,updated_at=?,revision=revision+1 WHERE id=?
    """, (note, now, ticket["id"]))
    return "退回人工工单继续处理"

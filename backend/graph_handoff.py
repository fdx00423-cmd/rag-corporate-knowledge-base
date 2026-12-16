"""SQL boundaries for graph-only human handoff."""
import json
from types import SimpleNamespace

from fastapi import HTTPException

import citations
import confidence
import confidence_store
import db
import freshness
import gaps
import review_tickets


def prepare(state, user, services):
    with db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        event = connection.execute("""
            SELECT * FROM confidence_events WHERE conversation_id=? AND message_id=?
        """, (state["conversation_id"], state["answer_id"])).fetchone()
        if event is None:
            raise RuntimeError("handoff_event_missing")
        ticket_id = review_tickets.existing(connection, state["conversation_id"], state["answer_id"], event["id"])
        if ticket_id is not None:
            ticket = connection.execute("SELECT owner_id FROM review_tickets WHERE id=?", (ticket_id,)).fetchone()
            if ticket["owner_id"] != user["id"]:
                authorized(connection, ticket_id, user, services)
            else:
                services.check_graph_access(connection, state, user)
        if ticket_id is None:
            services.check_graph_access(connection, state, user)
            context_question = state["query"] if state.get("inherited") else state["question"]
            department, _ = review_tickets.department_route(connection, state["conversation_id"], user["id"], state["question"])
            if review_tickets.repeat_ticket(connection, state["conversation_id"], user["id"], department,
                                           review_tickets.question_key(context_question)):
                # An existing ticket owns its original checkpoint. Finish this turn normally
                # and link it under the publication transaction.
                return {"reuse_on_publish": True}
            # Scoring and ticket creation retain confidence_store.finish's atomic boundary.
            if event["state"] != "pending":
                connection.execute("UPDATE confidence_events SET state='pending' WHERE id=?", (event["id"],))
            _, disposition = confidence_store.finish(
                connection, state["conversation_id"], state["answer_id"], user["id"], state["question"],
                state["assessment"], confidence.Settings(**state["settings"]), context_question=context_question,
            )
            ticket_id = disposition["ticket_id"]
        ticket = connection.execute("SELECT * FROM review_tickets WHERE id=?", (ticket_id,)).fetchone()
        connection.execute("UPDATE messages SET status='interrupted' WHERE id=? AND status='streaming'", (state["answer_id"],))
        return {
            "kind": "handoff", "event_id": event["id"], "ticket_id": ticket_id,
            "assignee_id": ticket["assignee_id"], "department": ticket["department"],
            "question": gaps.redact(state["question"], limit=2000),
            "reason_codes": state["assessment"]["reason_codes"], "reasons": state["assessment"]["reasons"],
            "evidence_numbers": list(state["candidates"]),
        }


def authorized(connection, ticket_id, actor, services):
    scope = services.review_scope(connection, actor)
    ticket = review_tickets.require_ticket(connection, ticket_id, scope)
    services.require_ticket_knowledge(connection, ticket, actor)
    live = connection.execute(f"""
        SELECT t.id FROM review_tickets t JOIN users assigned ON assigned.id=t.assignee_id
        WHERE t.id=? AND t.assignee_id=? AND {review_tickets.LIVE_ASSIGNEE}
    """, (ticket_id, actor["id"])).fetchone()
    if live is None:
        raise HTTPException(403, "工单已分派给其他负责人")
    row = connection.execute("""
        SELECT m.graph_thread_id,m.status AS answer_status,c.kb_id
        FROM messages m JOIN conversations c ON c.id=m.conversation_id
        WHERE m.id=? AND m.conversation_id=? AND m.role='assistant'
    """, (ticket["answer_message_id"], ticket["conversation_id"])).fetchone()
    if row is None or row["graph_thread_id"] is None:
        raise HTTPException(404, "问答轨迹不存在")
    return ticket, row, scope


def publish(state, actor, services):
    reply = state["human_reply"]
    with services.rag.index_lock, db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        ticket, row, scope = authorized(connection, reply["ticket_id"], actor, services)
        if ticket["answer_message_id"] != state["answer_id"] or ticket["conversation_id"] != state["conversation_id"]:
            raise HTTPException(409, "工单与回答不匹配")
        # The employee's current SQL permissions also gate delivery and evidence.
        owner = connection.execute(
            "SELECT id,token_version FROM users WHERE id=? AND active=1", (ticket["owner_id"],)
        ).fetchone()
        if owner is None:
            raise HTTPException(409, "提问账号已不可用")
        owner = dict(owner)
        role = services.fresh_role(connection, owner)
        services.require_conversation(connection, state["conversation_id"], owner["id"])
        if row["answer_status"] == "done":
            if ticket["result"] != reply["result"]:
                raise HTTPException(409, "该回答已发布")
            return services.committed_graph_answer(connection, state, owner)

        saved, reports, checks = [], [], []
        content = reply["result"]
        if reply.get("segments"):
            raw = json.dumps({"segments": reply["segments"]}, ensure_ascii=False)
            content, saved, status, checks, reports = citations.validate(
                connection, state["kb_id"], role, raw, state["candidates"],
                state["settings"].get("temporal_anchor"),
            )
            if status != "verified" or any(not report["valid"] for report in reports):
                raise HTTPException(422, "所选证据未通过引用核验")
        # Free-form human responses have no extractive evidence to validate.
        # Preserve the original scored low-confidence event and handoff reasons.
        # Human responsibility is recorded by the ticket handler and resolution audit.
        payload = SimpleNamespace(action="resolve", revision=reply["revision"], result=reply["result"])
        action = review_tickets.update(connection, ticket, scope, actor["id"], payload)
        db.audit(connection, actor["username"], action, ticket["id"])
        updated = connection.execute("""
            UPDATE messages SET status='done',content=?,citations=?,citation_status='handoff_answered'
            WHERE id=? AND conversation_id=? AND status IN ('interrupted','streaming','failed')
        """, (content, json.dumps(saved, ensure_ascii=False), state["answer_id"], state["conversation_id"]))
        if updated.rowcount != 1:
            raise HTTPException(409, "回答状态已变更")
        citations.record(connection, state["conversation_id"], state["answer_id"], checks)
        if state["trace"] is not None:
            connection.execute("""
                INSERT INTO retrieval_traces(conversation_id,answer_message_id,trace) VALUES(?,?,?)
            """, (state["conversation_id"], state["answer_id"], json.dumps(state["trace"], ensure_ascii=False)))
        # Human free-form text has no generated dependency proof and is not cached.
        connection.execute("""
            INSERT INTO answer_freshness(answer_message_id,tenant_id,status,reason_codes)
            VALUES(?,?,'unknown','["human_handoff"]')
            ON CONFLICT(answer_message_id) DO NOTHING
        """, (state["answer_id"], freshness.TENANT_ID))
        return services.committed_graph_answer(connection, state, owner)

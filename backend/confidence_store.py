import json
from uuid import uuid4

import confidence
import review_tickets


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def start(connection, conversation_id, message_id, question_message_id, settings):
    if settings.enabled:
        connection.execute("""
            INSERT INTO confidence_events(id,conversation_id,message_id,question_message_id,thresholds,rule_version)
            VALUES(?,?,?,?,?,?)
        """, (uuid4().hex, conversation_id, message_id, question_message_id,
              encode(settings.snapshot()), settings.rule_version))


def close(connection, conversation_id, message_id, state, reason):
    connection.execute("""
        UPDATE confidence_events SET state=?, reason_codes=?, disposition=?
        WHERE conversation_id=? AND message_id=? AND state='pending'
    """, (state, encode([reason]), state, conversation_id, message_id))


def interrupt_pending(connection):
    connection.execute("""
        UPDATE confidence_events SET state='interrupted', reason_codes='["service_restart"]',
            disposition='interrupted' WHERE state='pending'
    """)


def finish(connection, conversation_id, message_id, user_id, question, assessment, settings, *, action=None, context_question=None, auto_ticket=False):
    action = action or confidence.action_for(assessment, settings)
    clarification = confidence.clarification(assessment["reason_codes"]) if action == "clarify" else None
    event = connection.execute("""
        UPDATE confidence_events
        SET state='scored', level=?, score=?, raw_score=?, signals=?, reason_codes=?, disposition=?, clarification=?
        WHERE conversation_id=? AND message_id=? AND state='pending' RETURNING id
    """, (assessment["level"], assessment["score"], assessment["raw_score"], encode(assessment["signals"]),
          encode(assessment["reason_codes"]), action, clarification, conversation_id, message_id)).fetchone()
    if event is None:
        raise RuntimeError("Confidence event was not pending")
    disposition = {"type": action}
    if clarification:
        disposition["clarification"] = clarification
    if action == "handoff" or auto_ticket:
        ticket = review_tickets.create(connection, conversation_id, message_id, user_id, question, event["id"],
                                       department_only=True, context_question=context_question)
        disposition.update(review_tickets.disposition(ticket))
    public = {key: assessment[key] for key in ("level", "score", "reasons")}
    return public, disposition


def load_history(connection, conversation_id):
    rows = connection.execute("""
        SELECT message_id,level,score,reason_codes,disposition,clarification
        FROM confidence_events WHERE conversation_id=? AND state='scored'
    """, (conversation_id,))
    history = {}
    for row in rows:
        reasons = [confidence.REASONS.get(code, code) for code in json.loads(row["reason_codes"])]
        decision = {"type": row["disposition"]}
        if row["clarification"] is not None:
            decision["clarification"] = row["clarification"]
        history[row["message_id"]] = {
            "confidence": {"level": row["level"], "score": row["score"], "reasons": reasons},
            "disposition": decision,
        }
    for message_id, ticket in review_tickets.history(connection, conversation_id).items():
        summary = history.setdefault(message_id, {"disposition": {"type": "handoff"}})
        summary["disposition"].update(review_tickets.disposition(ticket))
    return history


def serialize_event(row):
    item = dict(row)
    for key in ("signals", "reason_codes", "thresholds"):
        item[key] = json.loads(item[key]) if item[key] is not None else None
    # The aggregate admin feed exposes scoring results without question text.
    if item["signals"] and "coverage" in item["signals"]:
        coverage = item["signals"]["coverage"]
        coverage.pop("subquestions", None)
        if "subquestion_checks" in coverage:
            coverage["subquestion_checks"] = [
                {"order": number, "covered": check["covered"], "scope_match": check["scope_match"]}
                for number, check in enumerate(coverage["subquestion_checks"], 1)
            ]
    item["reasons"] = [confidence.REASONS.get(code, code) for code in item["reason_codes"]]
    return item

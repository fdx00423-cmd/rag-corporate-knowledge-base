"""Environment alarm dispatch, repair, verification and transition history."""
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

import db
import access
import org_policy
import environment_notices as notices
import environment_temperature_rules as temperature_rules

TABLES = ("environment_alarm_workflows", "environment_alarm_workflow_events", "environment_alarm_review_scopes")
SCHEMA = """
CREATE TABLE IF NOT EXISTS environment_alarm_review_scopes (
    alarm_id VARCHAR(32) NOT NULL PRIMARY KEY,
    kb_id VARCHAR(128),
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS environment_alarm_workflows (
    alarm_id VARCHAR(32) NOT NULL PRIMARY KEY,
    state VARCHAR(24) NOT NULL,
    revision INTEGER NOT NULL,
    updated_at DOUBLE NOT NULL,
    deadline_at DOUBLE,
    submitted_by_id BIGINT,
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS environment_alarm_workflow_events (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    alarm_id VARCHAR(32) NOT NULL,
    revision INTEGER NOT NULL,
    action VARCHAR(20) NOT NULL,
    actor VARCHAR(255) NOT NULL,
    owner VARCHAR(255),
    note VARCHAR(500),
    cause VARCHAR(300),
    measured_value DOUBLE,
    measured_at DOUBLE,
    happened_at DOUBLE NOT NULL,
    UNIQUE (alarm_id, revision),
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
);
"""
State = Literal["pending_dispatch", "assigned", "in_progress", "pending_verification", "closed", "legacy_processed"]
Action = Literal["assign", "accept", "submit", "return", "handoff_department", "verify"]
TERMINAL = ("closed", "legacy_processed")
DEADLINE_SECONDS = {"pending_dispatch": 900, "assigned": 900, "in_progress": 14400, "pending_verification": 3600}
STATE_SQL = """COALESCE(w.state, CASE WHEN a.resolved_at IS NOT NULL THEN 'legacy_processed'
                   WHEN o.owner_id IS NOT NULL THEN 'assigned' ELSE 'pending_dispatch' END)"""
ORDER_JOINS = """
    JOIN environment_devices d ON d.id=a.device_id
    LEFT JOIN environment_alarm_workflows w ON w.alarm_id=a.id
    LEFT JOIN environment_alarm_owners o ON o.alarm_id=a.id
    LEFT JOIN users u ON u.id=o.owner_id
"""
ORDER_COLUMNS = f"""
    a.*, d.mode, {STATE_SQL} AS state, COALESCE(w.revision,0) AS revision,
    COALESCE(w.updated_at,a.opened_at) AS updated_at, w.deadline_at, w.submitted_by_id,
    o.owner_id, u.username AS owner, u.active AS owner_active
"""
NEEDS_OWNER = """(o.owner_id IS NULL OR COALESCE(u.active,0)<>1)"""
TIMED_OUT = f"""(COALESCE(w.deadline_at,
    a.opened_at + CASE WHEN d.mode='demo' THEN 15 ELSE {DEADLINE_SECONDS['assigned']} END)<=?)"""

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Cause = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class Change(BaseModel):
    knowledge: Literal["existing", "publish", "individual", "review"] = "review"
    model_config = ConfigDict(extra="forbid")
    action: Action
    revision: int = Field(ge=0, strict=True)
    owner_id: int | None = Field(None, gt=0, strict=True)
    note: Text | None = None
    cause: Cause | None = None


def deadline(mode, state, now):
    if state not in DEADLINE_SECONDS:
        return None
    return now + (15 if mode == "demo" else DEADLINE_SECONDS[state])


def write_state(connection, alarm_id, state, revision, mode, now, submitted_by_id=None):
    connection.execute("""
        INSERT INTO environment_alarm_workflows(alarm_id,state,revision,updated_at,deadline_at,submitted_by_id)
        VALUES(?,?,?,?,?,?) ON CONFLICT(alarm_id) DO UPDATE SET
            state=excluded.state,revision=excluded.revision,updated_at=excluded.updated_at,
            deadline_at=excluded.deadline_at,submitted_by_id=excluded.submitted_by_id
    """, (alarm_id, state, revision, now, deadline(mode, state, now), submitted_by_id))


def event(connection, alarm_id, revision, action, actor, now, *, owner=None, note=None, cause=None, proof=None):
    connection.execute("""
        INSERT INTO environment_alarm_workflow_events
          (id,alarm_id,revision,action,actor,owner,note,cause,measured_value,measured_at,happened_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
    """, (uuid4().hex, alarm_id, revision, action, actor, owner, note, cause,
          proof["value"] if proof else None, proof["received_at"] if proof else None, now))


def opened(connection, device, alarm_id, now):
    notices.assign(connection, device["id"], alarm_id, now)
    owner = connection.execute("""
        SELECT u.username FROM environment_alarm_owners o JOIN users u ON u.id=o.owner_id WHERE o.alarm_id=?
    """, (alarm_id,)).fetchone()
    state = "assigned" if owner else "pending_dispatch"
    write_state(connection, alarm_id, state, 1, device["mode"], now)
    event(connection, alarm_id, 1, "auto_assign" if owner else "queue", "系统", now,
          owner=owner["username"] if owner else None)


def dispatch_waiting(connection, now, *, device_id=None):
    """Fill vacant orders without overriding explicit dispatches or accepted work."""
    rows = connection.execute(f"""
        SELECT a.id,a.device_id,d.mode,COALESCE(w.revision,0) AS revision,s.owner_id,o.owner_id AS previous_owner
        FROM environment_alarms a {ORDER_JOINS}
        JOIN environment_notice_settings s ON s.device_id=a.device_id
        JOIN users configured_owner ON configured_owner.id=s.owner_id AND configured_owner.active=1
        WHERE (({STATE_SQL}='pending_dispatch' AND o.owner_id IS NULL)
          OR (w.state='assigned' AND u.active=0 AND configured_owner.department=u.department
              AND u.department<>? AND u.department<>'' AND EXISTS (
                SELECT 1 FROM environment_alarm_workflow_events e
                WHERE e.alarm_id=a.id AND e.revision=w.revision AND e.action='auto_assign')))
          AND (? IS NULL OR a.device_id=?)
        ORDER BY a.opened_at,a.id LIMIT 100
    """, (notices.UNKNOWN_DEPARTMENT, device_id, device_id)).fetchall()
    for row in rows:
        owner = notices.dispatch(connection, row["device_id"], row["id"], row["owner_id"], now)
        revision = row["revision"] + 1
        write_state(connection, row["id"], "assigned", revision, row["mode"], now)
        event(connection, row["id"], revision, "auto_assign", "系统", now, owner=owner,
              note="原负责人已停用，转派给同部门的点位负责人" if row["previous_owner"] is not None else None)


def public_summary(row, now):
    fields = ("id", "device_id", "device_name", "location", "mode", "metric", "reading", "threshold_value",
              "opened_at", "recovered_at", "resolved_at", "resolved_by", "resolution",
              "state", "revision", "updated_at", "owner_id", "owner")
    data = {field: row[field] for field in fields}
    due = row["deadline_at"] if row["deadline_at"] is not None else deadline(row["mode"], row["state"], row["opened_at"])
    active = row["state"] not in TERMINAL
    data.update(deadline_at=due, overdue=active and due is not None and now >= due,
                owner_unavailable=active and row["owner_id"] is not None and not row["owner_active"])
    return data


def order_row(connection, alarm_id):
    return connection.execute(
        f"""SELECT {ORDER_COLUMNS},u.department AS owner_department,e.action AS current_action
            FROM environment_alarms a {ORDER_JOINS}
            LEFT JOIN environment_alarm_workflow_events e ON e.alarm_id=w.alarm_id AND e.revision=w.revision
            WHERE a.id=?""", (alarm_id,),
    ).fetchone()


def queue(connection, mode, state, attention, offset, now):
    filters = ["d.mode=?"]
    params = [mode]
    needs_follow_up = f"({STATE_SQL} IN ('pending_dispatch','pending_verification') OR {NEEDS_OWNER} OR {TIMED_OUT})"
    if state:
        filters.append(f"{STATE_SQL}=?")
        params.append(state)
    elif attention:
        filters.append(f"{STATE_SQL} NOT IN ('closed','legacy_processed')")
    if attention:
        filters.append(needs_follow_up)
        params.append(now)
    rows = connection.execute(f"""
        SELECT {ORDER_COLUMNS} FROM environment_alarms a {ORDER_JOINS}
        WHERE {" AND ".join(filters)}
        ORDER BY CASE WHEN {STATE_SQL} IN ('closed','legacy_processed') THEN 1 ELSE 0 END,
                 CASE WHEN {needs_follow_up} THEN 0 ELSE 1 END,
                 a.opened_at DESC,a.id DESC LIMIT 26 OFFSET ?
    """, (*params, now, offset)).fetchall()
    return {"items": [public_summary(row, now) for row in rows[:25]], "has_more": len(rows) > 25}


def verification(connection, row, now):
    if row["recovered_at"] is None:
        return None, "等待传感器上报恢复读数"
    sample = connection.execute("""
        SELECT received_at,temperature,humidity FROM environment_readings
        WHERE device_id=? ORDER BY received_at DESC LIMIT 1
    """, (row["device_id"],)).fetchone()
    if sample is None or sample["received_at"] < row["recovered_at"]:
        return None, "需要一条有效的恢复读数"
    if row["mode"] == "live" and now - sample["received_at"] > 15:
        return None, "设备近期无采样，请恢复上报后验收"
    device = connection.execute("SELECT kb_id,mode,temperature_limit,humidity_limit FROM environment_devices WHERE id=?",
                                (row["device_id"],)).fetchone()
    rule = temperature_rules.configured(connection, row["device_id"]) if row["metric"] == "temperature" else None
    rule, _ = temperature_rules.effective_rule(connection, device, rule)
    current_limit = rule["threshold"] if rule else device[row["metric"] + "_limit"]
    if sample[row["metric"]] > min(row["threshold_value"], current_limit):
        return None, "最新读数仍高于报警上限"
    current = connection.execute("""
        SELECT 1 FROM environment_alarms WHERE device_id=? AND metric=? AND recovered_at IS NULL
    """, (row["device_id"], row["metric"])).fetchone()
    if current:
        return None, "同一监测指标存在活动报警"
    return {"value": sample[row["metric"]], "received_at": sample["received_at"]}, None


def allowed_actions(row, actor, is_admin):
    state = row["state"]
    if state in TERMINAL:
        return []
    actions = []
    if is_admin:
        actions.append("assign")
        if state == "pending_verification":
            if row["owner_active"]:
                actions.append("return")
            if row["submitted_by_id"] != actor["id"]:
                actions.append("verify")
    if row["owner_id"] == actor["id"]:
        if state == "assigned":
            actions.extend(("submit", "accept"))
        if state == "in_progress":
            actions.append("submit")
            if row["current_action"] == "return":
                actions.append("handoff_department")
    return actions


def department_managers(connection, row):
    if not row["owner_department"] or row["owner_department"] == notices.UNKNOWN_DEPARTMENT:
        return []
    return db.rows(connection.execute("""SELECT id,username,department FROM users
        WHERE department=? AND active=1 AND role='user' AND department_admin=1 AND id<>?
        ORDER BY username,id""", (row["owner_department"], row["owner_id"])))


def actions_for(connection, row, actor, is_admin):
    actions = allowed_actions(row, actor, is_admin)
    if not is_admin and row["state"] not in TERMINAL:
        scope = access.Scope(actor.get("role"), actor.get("department"))
        if org_policy.device_access(connection, scope, row["device_id"]):
            actions.append("assign")
            if row["state"] == "pending_verification" and org_policy.holds(connection, scope, actor["id"], "repair"):
                if row["owner_active"]:
                    actions.append("return")
                if row["submitted_by_id"] != actor["id"]:
                    actions.append("verify")
    return actions


def detail(connection, row, actor, is_admin, now):
    order = public_summary(row, now)
    order["actions"] = actions_for(connection, row, actor, is_admin)
    if "handoff_department" in order["actions"]:
        order["department_managers"] = department_managers(connection, row)
    if row["state"] == "pending_verification":
        order["proof"], order["verification_block"] = verification(connection, row, now)
        if is_admin and row["submitted_by_id"] == actor["id"]:
            order["verification_block"] = "请由另一名总管理员验收"
    order["events"] = db.rows(connection.execute("""
        SELECT revision,action,actor,owner,note,cause,measured_value,measured_at,happened_at
        FROM environment_alarm_workflow_events WHERE alarm_id=? ORDER BY revision
    """, (row["id"],)))
    return order


def change(connection, row, actor, is_admin, payload, now):
    action = payload.action
    alarm_id = row["id"]
    permitted = actions_for(connection, row, actor, is_admin)
    if action in ("assign", "return", "verify") and not is_admin and action not in permitted:
        raise HTTPException(403, "需要点位派工或独立验收权限")
    if action in ("accept", "submit", "handoff_department") and row["owner_id"] != actor["id"]:
        raise HTTPException(403, "只有当前维修负责人可以操作")
    if payload.revision != row["revision"]:
        raise HTTPException(409, "工单已发生变化，请重新查看")
    if action == "verify" and row["submitted_by_id"] == actor["id"]:
        raise HTTPException(403, "请由另一名总管理员验收")
    if action not in permitted:
        raise HTTPException(409, "当前工单状态不允许此操作")
    if action not in ("accept", "handoff_department", "verify") and payload.note is None:
        raise HTTPException(422, "请填写操作说明")
    if action == "submit" and payload.cause is None:
        raise HTTPException(422, "请填写故障原因")

    owner, proof, submitter = row["owner"], None, None
    revision = row["revision"]
    if action in ("assign", "handoff_department"):
        if action == "handoff_department" and not any(
            person["id"] == payload.owner_id for person in department_managers(connection, row)
        ):
            raise HTTPException(422, "请选择当前部门已启用的管理员")
        if payload.owner_id is None:
            raise HTTPException(422, "请选择维修负责人")
        if payload.owner_id == row["owner_id"]:
            raise HTTPException(409, "该账号已经是当前负责人")
        dept = org_policy.device_department(connection, row["device_id"])
        if dept and not org_policy.member(connection, payload.owner_id, dept):
            raise HTTPException(422, "维修负责人必须属于点位责任部门")
        owner = notices.dispatch(connection, row["device_id"], alarm_id, payload.owner_id, now)
        state = "assigned"
    elif action == "accept":
        state = "in_progress"
    elif action == "submit":
        if row["state"] == "assigned":
            revision += 1
            event(connection, alarm_id, revision, "accept", actor["username"], now, owner=owner,
                  note="提交维修结果时接单")
        state, submitter = "pending_verification", actor["id"]
        connection.execute("""
            UPDATE environment_alarms SET resolved_at=?,resolved_by=?,resolution=? WHERE id=?
        """, (now, actor["username"], payload.note, alarm_id))
    elif action == "return":
        state = "in_progress"
        notices.dispatch(connection, row["device_id"], alarm_id, row["owner_id"], now, by_email=False)
    else:
        proof, reason = verification(connection, row, now)
        if reason:
            raise HTTPException(409, reason)
        from closure import queue_review
        connection.execute("""INSERT INTO environment_alarm_review_scopes(alarm_id,kb_id)
            SELECT ?,kb_id FROM environment_devices WHERE id=?""", (alarm_id, row["device_id"]))
        queue_review(connection,"alarm",alarm_id,payload.knowledge,actor["username"])
        state = "closed"

    if action in ("assign", "return"):
        connection.execute("""
            UPDATE environment_alarms SET resolved_at=NULL,resolved_by=NULL,resolution=NULL WHERE id=?
        """, (alarm_id,))
    elif action in ("accept", "submit"):
        notices.mark_read(connection, alarm_id, now)
    revision += 1
    write_state(connection, alarm_id, state, revision, row["mode"], now, submitter)
    event(connection, alarm_id, revision, action, actor["username"], now, owner=owner,
          note=payload.note, cause=payload.cause, proof=proof)
    db.audit(connection, actor["username"], f"environment_work_order_{action}", alarm_id)
    return detail(connection, order_row(connection, alarm_id), actor, is_admin, now)

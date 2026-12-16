"""Operational ownership, duty fallback and idempotent escalation notices."""
import time

import access
import db
import environment_notices as notices
import environment_work_orders as orders
import gaps
from org_policy import HEAD, OPERATOR, device_department, member, require


def revoke_for(conn, uid):
    conn.execute("DELETE FROM org_grants WHERE issuer=? OR delegate_id=?", (uid, uid))
    conn.execute("""UPDATE org_devices SET backup_id=NULL WHERE backup_id=?
        AND NOT EXISTS (SELECT 1 FROM users u WHERE u.id=? AND u.active=1 AND u.role='user'
        AND u.department_admin IN (0,1) AND u.department=org_devices.department)""", (uid, uid))
    conn.execute("""DELETE FROM environment_notice_settings WHERE owner_id=?
        AND device_id IN (SELECT b.device_id FROM org_devices b WHERE NOT EXISTS
            (SELECT 1 FROM users u WHERE u.id=? AND u.active=1 AND u.role='user'
             AND u.department_admin IN (0,1) AND u.department=b.department))""", (uid, uid))
    # Remove transferred users from explicitly department-bound work, preserving repair history.
    for row in conn.execute(f"""SELECT {orders.ORDER_COLUMNS} FROM environment_alarms a {orders.ORDER_JOINS}
            JOIN org_devices b ON b.device_id=a.device_id WHERE o.owner_id=?
            AND (u.active<>1 OR u.role<>'user' OR u.department_admin=2 OR u.department IS NULL
                 OR u.department<>b.department)""", (uid,)).fetchall():
        conn.execute("DELETE FROM environment_alarm_owners WHERE alarm_id=?", (row["id"],))
        if row["state"] in ("assigned", "in_progress"):
            rev, now = row["revision"] + 1, time.time()
            orders.write_state(conn, row["id"], "pending_dispatch", rev, row["mode"], now)
            orders.event(conn, row["id"], rev, "queue", "系统", now, note="原执行人调岗或停用，等待重新派工")


def devices(conn, scope):
    if scope != "admin" and scope not in access.DEPARTMENT_ROLES:
        return [], []
    where = "1=1" if scope == "admin" else "b.department=?"
    params = () if scope == "admin" else (scope.department,)
    rows = db.rows(conn.execute(f"""SELECT d.id,d.name,d.location,d.mode,d.enabled,d.last_seen,
        b.department,b.backup_id,s.owner_id AS primary_id,r.temperature,r.humidity
        FROM environment_devices d LEFT JOIN org_devices b ON b.device_id=d.id
        LEFT JOIN environment_notice_settings s ON s.device_id=d.id
        LEFT JOIN environment_readings r ON r.device_id=d.id AND r.received_at=(
            SELECT MAX(v.received_at) FROM environment_readings v WHERE v.device_id=d.id)
        WHERE {where} ORDER BY d.name""", params))
    alarms = db.rows(conn.execute(f"""SELECT a.id,a.device_id,a.device_name,a.metric,a.reading,a.opened_at,
        {orders.STATE_SQL} AS state,w.deadline_at,u.username AS owner
        FROM environment_alarms a {orders.ORDER_JOINS} LEFT JOIN org_devices b ON b.device_id=d.id
        WHERE {where} AND {orders.STATE_SQL} NOT IN ('closed','legacy_processed') ORDER BY a.opened_at""", params))
    return rows, alarms


def bind(conn, scope, actor, key, payload):
    dept = payload.department
    require(scope == "admin" or (scope == HEAD and scope.department == dept and device_department(conn, key) == dept))
    require(conn.execute("SELECT 1 FROM environment_devices WHERE id=?", (key,)).fetchone(), "设备不存在", 404)
    require(dept in access.departments(conn), "部门不存在", 422)
    if device_department(conn, key) != dept:
        require(not conn.execute(f"""SELECT 1 FROM environment_alarms a {orders.ORDER_JOINS}
                WHERE a.device_id=? AND {orders.STATE_SQL} NOT IN ('closed','legacy_processed')
                AND (o.owner_id IS NOT NULL AND (u.department IS NULL OR u.department<>?) OR
                     EXISTS (SELECT 1 FROM org_devices b WHERE b.device_id=a.device_id))""",
                (key, dept)).fetchone(), "请先处理未结的原部门工单", 409)
    for uid in (payload.primary_id, payload.backup_id):
        if uid is not None:
            require(member(conn, uid, dept), "值班人员须为本部门员工或管理员", 422)
    require(not payload.backup_id or (payload.primary_id and payload.primary_id != payload.backup_id),
            "需要先选主值，主备不能相同", 422)
    conn.execute("""INSERT INTO org_devices(device_id,department,backup_id) VALUES(?,?,?)
        ON CONFLICT(device_id) DO UPDATE SET department=excluded.department,backup_id=excluded.backup_id""",
        (key, dept, payload.backup_id))
    if not payload.primary_id:
        conn.execute("DELETE FROM environment_notice_settings WHERE device_id=?", (key,))
    elif notices.policy(conn, key)["owner_id"] != payload.primary_id:
        # Never transfer the previous person's mail address to the new duty officer.
        conn.execute("""INSERT INTO environment_notice_settings(device_id,owner_id,reminder_seconds) VALUES(?,?,900)
            ON CONFLICT(device_id) DO UPDATE SET owner_id=excluded.owner_id,recipient_email=NULL""",
            (key, payload.primary_id))
    orders.dispatch_waiting(conn, time.time(), device_id=key)
    db.audit(conn, actor["username"], "设置点位部门和主备值班", f"{key} {dept} {payload.primary_id}/{payload.backup_id}")


def transfer_ticket(conn, scope, actor, key, payload):
    require(scope == HEAD and scope.department)
    visible, args = access.knowledge_predicate(scope)
    row = conn.execute(f"""SELECT t.* FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id WHERE t.id=? AND t.department=? AND k.deleting=0
        AND {visible}""", (key, scope.department, *args)).fetchone()
    require(row, "工单不存在", 404)
    require(row["status"] in ("pending", "in_progress") and not row["closed_at"]
            and row["revision"] == payload.revision, "工单已更新", 409)
    require(row["owner_id"] != payload.uid and member(conn, payload.uid, scope.department, (OPERATOR,)),
            "请指定另一位本部门管理员", 422)
    require(row["assignee_id"] != payload.uid, "该账号已负责此工单", 409)
    conn.execute("""UPDATE review_tickets SET assignee_id=?,handler_id=NULL,accepted_at=NULL,status='pending',
        updated_at=?,revision=revision+1 WHERE id=?""", (payload.uid, gaps.timestamp(), key))
    db.audit(conn, actor["username"], "部门转派工单", f"{key} → {payload.uid}")


def operational_rows(conn, now):
    from closure import epoch
    for t in conn.execute("""SELECT t.id,t.department,t.status,t.updated_at,t.revision,u.active
            FROM review_tickets t LEFT JOIN users u ON u.id=t.assignee_id
            WHERE t.department IS NOT NULL AND t.closed_at IS NULL AND t.status IN ('pending','in_progress')"""):
        due = epoch(t["updated_at"]) + (4 if t["status"] == "pending" else 24) * 3600
        yield "人工工单", t, due, not t["active"]
    for t in conn.execute("""SELECT id,department,revision,updated_at FROM ontology_tasks
            WHERE state IN ('assigned','returned','submitted')"""):
        yield "本体任务", t, epoch(t["updated_at"]) + 86400, False
    for t in conn.execute(f"""SELECT {orders.ORDER_COLUMNS},b.department,b.backup_id
            FROM environment_alarms a {orders.ORDER_JOINS} JOIN org_devices b ON b.device_id=a.device_id
            WHERE {orders.STATE_SQL} NOT IN ('closed','legacy_processed')""").fetchall():
        due = orders.public_summary(t, now)["deadline_at"]
        vacant = t["state"] in ("pending_dispatch", "assigned") and not t["owner_active"]
        yield "设备报警", t, due, vacant


def scan(conn, now):
    orders.dispatch_waiting(conn, now)
    heads = {r[0] for r in conn.execute("""SELECT DISTINCT department FROM users WHERE role='user'
             AND active=1 AND department_admin=2""")}
    for kind, row, due, vacant in operational_rows(conn, now):
        if not vacant and now < due:
            continue
        dept = row["department"]
        if (kind == "设备报警" and row["state"] in ("pending_dispatch", "assigned")
                and row["backup_id"] and row["backup_id"] != row["owner_id"]
                and member(conn, row["backup_id"], dept)):
            name = notices.dispatch(conn, row["device_id"], row["id"], row["backup_id"], now, by_email=False)
            rev = row["revision"] + 1
            orders.write_state(conn, row["id"], "assigned", rev, row["mode"], now)
            orders.event(conn, row["id"], rev, "auto_assign", "系统", now, owner=name, note="主值缺席或接单超时，转备值")
            db.audit(conn, "系统", "自动转备值", row["id"])
            continue
        tier = 2 if dept not in heads or now >= due + 86400 else 1
        changed = conn.execute("""INSERT INTO org_alerts(kind,item_id,revision,department,tier,created_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(kind,item_id,revision,tier) DO NOTHING""",
            (kind, row["id"], row["revision"], dept, tier, now))
        if changed.rowcount:
            db.audit(conn, "系统", kind + ("升级至平台" if tier == 2 else "升级至部门负责人"), row["id"])


def alerts(conn, scope):
    if scope not in ("admin", HEAD):
        return []
    # Only project the current open revision. Alerts confer no permission to read the source.
    return db.rows(conn.execute("""SELECT a.* FROM org_alerts a WHERE
        ((?='admin' AND a.tier=2) OR (a.department=? AND ?='department_manager')) AND
        NOT EXISTS (SELECT 1 FROM org_alerts h WHERE h.kind=a.kind AND h.item_id=a.item_id
            AND h.revision=a.revision AND h.tier>a.tier) AND (
        (a.kind='人工工单' AND EXISTS (SELECT 1 FROM review_tickets t WHERE t.id=a.item_id
            AND t.revision=a.revision AND t.department=a.department AND t.closed_at IS NULL
            AND t.status IN ('pending','in_progress')))
        OR (a.kind='本体任务' AND EXISTS (SELECT 1 FROM ontology_tasks t WHERE t.id=a.item_id
            AND t.revision=a.revision AND t.state IN ('assigned','returned','submitted')))
        OR (a.kind='设备报警' AND EXISTS (SELECT 1 FROM environment_alarm_workflows w
            WHERE w.alarm_id=a.item_id AND w.revision=a.revision AND w.state NOT IN ('closed','legacy_processed'))))
        ORDER BY a.created_at DESC""", (str(scope), scope.department, str(scope))))

"""Live authority checks. Organization ancestry is never a read grant."""
import time

from fastapi import HTTPException

import access
import db

HEAD = access.DEPARTMENT_MANAGER
OPERATOR = access.DEPARTMENT_ADMIN
DUTIES = {"business": "业务审批代理", "policy": "制度审核代理", "model": "模型审核代理",
          "dispatch": "本体任务派发", "repair": "维修验收代理"}


def require(condition, message="无权执行此操作", status=403):
    if not condition:
        raise HTTPException(status, message)


def account(conn, uid):
    return conn.execute(f"""SELECT id,username,{access.ACCOUNT_ROLE_SQL} AS role,department,active,token_version
        FROM users WHERE id=?""", (uid,)).fetchone()


def member(conn, uid, department, roles=("user", OPERATOR)):
    row = account(conn, uid)
    return bool(department and row and row["active"] and row["department"] == department and row["role"] in roles)


# Lists, individual writes and the deadline scanner must agree on both ends of a grant.
LIVE_GRANTS = """FROM org_grants g JOIN users d ON d.id=g.delegate_id JOIN users i ON i.id=g.issuer
    WHERE g.expires>? AND d.active=1 AND d.role='user' AND d.department_admin=1
      AND d.department=g.department AND i.active=1 AND (i.role='admin' OR
          (i.role='user' AND i.department_admin=2 AND i.department=g.department))"""


def grants(conn, now, *, department=None):
    where = "" if department is None else " AND g.department=?"
    args = (now,) if department is None else (now, department)
    return db.rows(conn.execute(f"""SELECT g.*,d.username,i.username AS granted_by
        {LIVE_GRANTS}{where} ORDER BY g.expires""", args))


def duties_for(conn, scope, uid, now):
    """Only for a scope freshly read in this transaction. Never cache across requests."""
    if not scope.department:
        return frozenset()
    if scope == HEAD:
        return frozenset(DUTIES)
    if scope != OPERATOR:
        return frozenset()
    return frozenset(row[0] for row in conn.execute(
        f"SELECT g.duty {LIVE_GRANTS} AND g.department=? AND g.delegate_id=?",
        (now, scope.department, uid)))


def holds(conn, scope, uid, duty):
    return duty in duties_for(conn, scope, uid, time.time())


def has_head(conn, department):
    return bool(department and conn.execute("""SELECT 1 FROM users WHERE active=1 AND role='user'
        AND department_admin=2 AND department=? LIMIT 1""", (department,)).fetchone())


def model_scope(conn, kb, scope):
    if scope == "admin":
        return
    require(scope in access.DEPARTMENT_ROLES and scope.department, "需要部门建模权限")
    require(conn.execute("""SELECT 1 FROM knowledge_bases WHERE id=? AND visibility='department'
        AND department=? AND deleting=0""", (kb, scope.department)).fetchone(), "只能在本部门专属空间建模")
    # Model definitions, historical evidence and generated drafts are space-wide.
    # Do not expose the editor in a mixed-sensitivity space.
    visible, params = access.predicate(scope)
    require(not conn.execute(f"""SELECT 1 FROM documents d WHERE d.kb_id=? AND NOT {visible}
        LIMIT 1""", (kb, *params)).fetchone(), "该空间含受限资料，请使用独立部门空间")
    require(not conn.execute("SELECT 1 FROM ontology_tasks WHERE kb_id=? AND department<>? LIMIT 1",
                             (kb, scope.department)).fetchone(), "该空间含其他部门任务")


def device_department(conn, device_id):
    row = conn.execute("SELECT department FROM org_devices WHERE device_id=?", (device_id,)).fetchone()
    return row[0] if row else None


def device_access(conn, scope, device_id):
    return bool(scope in access.DEPARTMENT_ROLES and scope.department
                and device_department(conn, device_id) == scope.department)

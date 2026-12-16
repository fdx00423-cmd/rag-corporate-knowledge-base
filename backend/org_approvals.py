"""Department approval state machine. Every transition runs under BEGIN IMMEDIATE."""
from collections import defaultdict
import json
import time
from uuid import uuid4

import access
import db
from org_policy import HEAD, OPERATOR, LIVE_GRANTS, account, duties_for, has_head, member, model_scope, require

NAMES = {"business": "业务申请", "policy": "部门资料", "model": "部门模型"}
STAGES = {"intake": "待受理", "review": "部门审批", "peer": "跨部门会签", "execute": "待执行",
          "verify": "待验收", "done": "已办结", "rejected": "已驳回", "withdrawn": "已撤回"}
ACTIONS = {"accept": "受理", "approve": "通过", "reject": "驳回", "withdraw": "撤回",
           "submit": "提交结果", "escalate": "上报异常", "assign": "转派执行"}
COLUMNS = """r.id,r.kind,r.title,r.department,r.author,r.details,r.peer,r.handoff,r.executor,
    r.kb_id,r.stage,r.revision,r.history,r.updated_at,r.due,r.escalated,u.username AS applicant,
    e.username AS handler"""
JOINS = """FROM org_requests r JOIN users u ON u.id=r.author LEFT JOIN users e ON e.id=r.executor"""
SYSTEM = {"id": 0, "username": "系统"}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def event(actor, action, note, now):
    return dict(uid=actor["id"], actor=actor["username"], action=action, note=note, at=now)


def target(row):
    return row["peer"] if row["stage"] == "peer" else row["department"]


def deadline(conn, dept, now):
    row = conn.execute("SELECT hours FROM org_departments WHERE name=?", (dept,)).fetchone()
    return now + (row[0] if row else 24) * 3600


def sole_operator(conn, department):
    """Only an unambiguous department roster can replace manual intake."""
    rows = conn.execute("""SELECT id,username FROM users WHERE active=1 AND role='user'
        AND department_admin=1 AND department=? LIMIT 2""", (department,)).fetchall()
    return rows[0] if len(rows) == 1 and has_head(conn, department) else None


def create(conn, actor, scope, kind, title, details, *, peer=None, handoff=None, kb_id=None,
           proposal=None, attachment=None, critical=False, request_key=None):
    require(scope.department and scope != "admin", "请使用已分配部门的业务账号")
    key, now = request_key or uuid4().hex, time.time()
    stage = "intake" if kind == "business" else "review"
    history = [event(actor, "重大事项上报" if critical else "提交", "", now)]
    executor = None
    if kind == "business" and scope == "user" and not critical and not peer:
        operator = sole_operator(conn, scope.department)
        if operator and operator["id"] != actor["id"]:
            executor, stage = operator["id"], "review"
            history.append(dict(event(SYSTEM, "自动分派", "本部门唯一在职管理员 · 执行人 " +
                                      operator["username"] + " · 待负责人审批", now), auto_executor=executor))
    conn.execute("""INSERT INTO org_requests(id,kind,department,author,title,details,peer,handoff,kb_id,
        proposal,attachment,executor,stage,revision,history,updated_at,due,escalated)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)""",
        (key, kind, scope.department, actor["id"], title, details, peer, handoff, kb_id,
         proposal, attachment, executor, stage, encode(history), now, deadline(conn, scope.department, now), 2 if critical else 0))
    db.audit(conn, actor["username"], "提交" + NAMES[kind], key)
    if executor is not None:
        db.audit(conn, SYSTEM["username"], "自动分派业务申请", key)
    return {"id": key, "stage": stage, "revision": 1}


def excluded(row, history):
    # A change of position must not let an author, handler or executor review their own work.
    blocked = {row["author"], row["executor"]}
    for entry in history:
        if "previous_executor" in entry:
            blocked.add(entry["previous_executor"])
        if entry["action"] in ("受理", "提交结果") or (row["stage"] == "peer" and entry["action"] == "通过"):
            blocked.add(entry["uid"])
    return blocked


def awaiting_auto_review(row, history):
    return (row["stage"] == "review" and row["executor"] is not None
            and any(e.get("auto_executor") == row["executor"] for e in history)
            and not any(e["action"] == "受理" for e in history))


def scan(conn, now):
    # One transaction-local roster for all pending stages. Never load the proposal,
    # attachment or free-text business details when checking deadlines.
    rows = conn.execute("""SELECT r.id,r.kind,r.department,r.peer,r.stage,r.author,r.executor,
            r.revision,r.history,r.due,r.escalated,COALESCE(t.hours,24) AS hours,
            (e.active=1 AND e.role='user' AND e.department_admin IN (0,1)
             AND e.department=r.department) AS executor_active
        FROM org_requests r LEFT JOIN users e ON e.id=r.executor
        LEFT JOIN org_departments t ON t.name=CASE WHEN r.stage='peer' THEN r.peer ELSE r.department END
        WHERE r.due IS NOT NULL AND (r.escalated<2 OR
            (r.stage='review' AND r.kind='business' AND r.executor IS NOT NULL
             AND COALESCE(e.active=1 AND e.role='user' AND e.department_admin=1 AND e.department=r.department,0)=0))
        """).fetchall()
    if not rows:
        return
    heads, operators, delegates = defaultdict(set), defaultdict(set), defaultdict(set)
    for uid, dept, role in conn.execute(f"""SELECT id,department,{access.ACCOUNT_ROLE_SQL} FROM users
            WHERE active=1 AND role='user' AND department_admin IN (1,2) AND department IS NOT NULL"""):
        (heads if role == HEAD else operators)[dept].add(uid)
    for dept, duty, uid in conn.execute(f"SELECT g.department,g.duty,g.delegate_id {LIVE_GRANTS}", (now,)):
        delegates[dept, duty].add(uid)
    for row in rows:
        stage, level = row["stage"], row["escalated"]
        dept = target(row)
        first = stage in ("intake", "execute") and not level
        if first:
            available = (row["executor_active"] if stage == "execute" else
                         any(uid != row["author"] for uid in operators[dept]))
            if available and row["due"] > now:
                continue
        history = json.loads(row["history"])
        if row["executor"] not in operators[dept] and awaiting_auto_review(row, history):
            # Keep the original deadline, escalation level and recusal even if the account later returns.
            history.append(dict(event(SYSTEM, "退回受理", "自动分派的管理员已调岗或停用", now),
                                previous_executor=row["executor"]))
            changed = conn.execute("""UPDATE org_requests SET stage='intake',executor=NULL,
                    revision=revision+1,updated_at=?,history=? WHERE id=? AND revision=?""",
                    (now, encode(history), row["id"], row["revision"]))
            if changed.rowcount:
                db.audit(conn, "系统", "自动分派失效，退回受理", row["id"])
            continue
        if level == 2:
            continue
        blocked = excluded(row, history)
        independent = any(uid not in blocked for group in (heads[dept], delegates[dept, row["kind"]])
                          for uid in group)
        if not first:
            available = independent
        if available and row["due"] > now:
            continue
        level = 1 if first and independent else 2
        reason = ("处理超时" if available else "缺少可办理人员") + ("，转部门负责人" if level == 1 else "，转平台")
        history.append(event(SYSTEM, "自动升级", reason, now))
        changed = conn.execute("""UPDATE org_requests SET escalated=?,due=?,revision=revision+1,updated_at=?,history=?
            WHERE id=? AND revision=?""", (level, now + row["hours"] * 3600, now,
                                           encode(history), row["id"], row["revision"]))
        if changed.rowcount:
            db.audit(conn, "系统", reason, row["id"])


def visible(row, actor, scope, duties, now):
    uid, stage = actor["id"], row["stage"]
    local = bool(scope.department and row["department"] == scope.department)
    own = local and uid == row["author"]
    handler = local and uid == row["executor"]
    platform = scope == "admin" and row["escalated"] == 2
    history = json.loads(row["history"])
    reviewer = (stage in ("review", "peer", "verify") and uid not in excluded(row, history)
                and (platform or (target(row) == scope.department and row["kind"] in duties)))
    peer = stage == "peer" and not local and not platform and reviewer
    if not (platform or own or handler or peer or (local and scope in access.DEPARTMENT_ROLES)):
        return None
    # Cross-department reviewers see only the explicit handoff, never the internal notes or title.
    if peer:
        item = {k: row[k] for k in ("id", "department", "kind", "stage", "revision", "due", "handoff", "updated_at")}
        item.update(title="协作复核", details=row["handoff"], history=[], peer_view=True)
    else:
        item = dict(row)
        item["history"] = history
    actions = []
    if row["due"] is not None:
        if own and stage in ("intake", "review"):
            actions.append("withdraw")
        if stage == "intake" and not own and ((local and scope == OPERATOR)
                or (row["escalated"] and local and scope == HEAD) or platform):
            actions += ["accept", "reject"]
        if reviewer:
            actions += ["approve", "reject"]
        if stage == "execute":
            if handler and scope in ("user", OPERATOR):
                actions.append("submit")
            if (local and scope in access.DEPARTMENT_ROLES) or platform:
                actions.append("assign")
        if local and scope in access.DEPARTMENT_ROLES and row["escalated"] < 2:
            actions.append("escalate")
    item.update(actions=actions, label=NAMES[row["kind"]], status=STAGES[stage], overdue=bool(row["due"] and row["due"] <= now))
    return item


def get(conn, key, actor, scope):
    row = conn.execute(f"SELECT {COLUMNS} {JOINS} WHERE r.id=?", (key,)).fetchone()
    now = time.time()
    item = visible(row, actor, scope, duties_for(conn, scope, actor["id"], now), now) if row else None
    require(item, "事项不可用", 404)
    return row, item


def listing(conn, actor, scope, now, *, archived=False):
    condition = "IS NULL" if archived else "IS NOT NULL"
    duties = duties_for(conn, scope, actor["id"], now)
    clauses, args = [], []
    if scope == "admin":
        clauses.append("r.escalated=2")
    if scope.department:
        if scope in access.DEPARTMENT_ROLES:
            clauses.append("r.department=?")
            args.append(scope.department)
        else:
            clauses.append("(r.department=? AND (r.author=? OR r.executor=?))")
            args.extend((scope.department, actor["id"], actor["id"]))
        if "business" in duties and not archived:
            clauses.append("(r.stage='peer' AND r.peer=?)")
            args.append(scope.department)
    if not clauses:
        return []
    rows = conn.execute(f"""SELECT {COLUMNS} {JOINS} WHERE r.due {condition} AND ({" OR ".join(clauses)})
        ORDER BY r.escalated DESC,r.due,r.updated_at DESC,r.id""" + (" LIMIT 100" if archived else ""), args)
    items = [item for row in rows if (item := visible(row, actor, scope, duties, now))]
    bound = [item for item in items if item["kind"] == "business" and item.get("kb_id")]
    if bound:
        import ontology_processes
        ontology_processes.protect_history(conn, scope, bound)
    return items


def check_space(conn, row, require_kb):
    author = account(conn, row["author"])
    require(author and author["active"] and author["department"] == row["department"]
            and author["role"] in access.DEPARTMENT_ROLES, "提交人已调岗或停用，请重新提交", 409)
    scope = access.Scope(author["role"], row["department"])
    require_kb(conn, row["kb_id"], scope)
    if row["kind"] == "model":
        model_scope(conn, row["kb_id"], scope)
    return scope


def publish_model(conn, actor, scope, payload, validate):
    import ontology_domains as domains
    import ontology_drafts as drafts
    candidate = domains.parse(payload.definition)
    require(all(table.department == scope.department for table in candidate.decisions.values()),
            "部门模型只能配置本部门为责任部门")
    publish = drafts.approve if payload.draft_id or payload.draft_ids else domains.publish
    report = publish(conn, actor, scope, payload, validate)
    require(not report["analysis"]["conflicts"], "存在规则冲突，无法提交", 409)
    return report


def publish(conn, actor, row, require_kb, upload):
    local = check_space(conn, row, require_kb)
    data = conn.execute("SELECT proposal,attachment FROM org_requests WHERE id=?", (row["id"],)).fetchone()
    if row["kind"] == "policy":
        result = upload(conn, kb_id=row["kb_id"], filename=row["title"], content=data["attachment"],
                        classification="shared", department=row["department"], source_url=None, origin="library")
        return "资料编号 " + result["id"]
    from ontology_domains import Publication
    payload = Publication.model_validate_json(data["proposal"])
    report = publish_model(conn, actor, local, payload, False)
    return "模型 v" + str(report["revision"])


def change(conn, key, actor, scope, payload, require_kb, upload):
    row, item = get(conn, key, actor, scope)
    require(row["revision"] == payload.revision, "事项已更新，请刷新", 409)
    action, stage, executor = payload.action, row["stage"], row["executor"]
    require(action in item["actions"], "当前账号无法办理此步骤")
    if action == "approve" and awaiting_auto_review(row, item["history"]):
        require(member(conn, executor, row["department"], (OPERATOR,)),
                "自动分派的管理员已调岗或停用，系统将退回受理，请稍后刷新", 409)
    if row["kind"] == "business" and row["kb_id"] and action not in ("reject", "withdraw", "escalate"):
        import ontology_processes
        ontology_processes.verify_request(conn, row, scope)
    now, note = time.time(), payload.note
    level = 0
    if action in ("withdraw", "reject"):
        stage = "withdrawn" if action == "withdraw" else "rejected"
    elif action == "escalate":
        level = 2
    elif action in ("accept", "assign"):
        executor = payload.executor
        require(member(conn, executor, row["department"]), "请选择本部门在职执行人", 422)
        require(action != "assign" or executor != row["executor"], "请选择其他执行人", 409)
        stage = "review" if action == "accept" else "execute"
        if action == "accept" and row["escalated"] == 2:
            level = 2
        note += " · 执行人 " + account(conn, executor)["username"]
    elif action == "submit":
        stage = "verify"
    elif row["kind"] != "business":
        note += " · " + publish(conn, actor, row, require_kb, upload)
        stage = "done"
    elif stage == "verify":
        stage = "done"
    else:
        stage = "peer" if stage == "review" and row["peer"] else "execute"
    entry = event(actor, ACTIONS[action], note, now)
    if action == "assign":
        # Preserve recusal even after the previous executor is reassigned or promoted.
        entry["previous_executor"] = row["executor"]
    history = json.loads(row["history"]) + [entry]
    due = None if stage in ("done", "rejected", "withdrawn") else deadline(
        conn, row["peer"] if stage == "peer" else row["department"], now)
    changed = conn.execute("""UPDATE org_requests SET stage=?,executor=?,history=?,revision=revision+1,
        updated_at=?,due=?,escalated=?,attachment=CASE WHEN ? IS NULL THEN NULL ELSE attachment END
        WHERE id=? AND revision=?""", (stage, executor, encode(history), now, due, level, due, key, payload.revision))
    require(changed.rowcount == 1, "事项已变更", 409)
    db.audit(conn, actor["username"], ACTIONS[action] + NAMES[row["kind"]], key)
    return {"id": key, "stage": stage, "revision": payload.revision + 1}

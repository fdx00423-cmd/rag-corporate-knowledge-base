"""Four-level organization, scoped delegation and department workbench."""
from contextlib import contextmanager
import json
import logging
import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field

import access
import db
import gaps
import org_approvals as approvals
import org_operations as operations
from org_operations import revoke_for
from org_policy import DUTIES, HEAD, OPERATOR, account, grants, member, require
import rag
import review_tickets
import sources


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Space(Input):
    name: str = Field(min_length=1, max_length=80)


class Department(Space):
    parent_id: str | None = None
    hours: int = Field(24, ge=1, le=168)


class Appointment(Input):
    role: Literal["department_manager", "department_admin", "user"]
    previous: Literal["department_manager", "department_admin", "user"]
    department: str = Field(min_length=1, max_length=80)


class Grant(Input):
    uid: int = Field(gt=0)
    duty: str
    hours: int = Field(ge=1, le=720)


class Request(Input):
    title: str = Field(min_length=1, max_length=120)
    details: str = Field(min_length=1, max_length=3000)
    peer: str | None = Field(None, max_length=80)
    handoff: str | None = Field(None, max_length=500)
    critical: bool = False


class Decision(Input):
    action: Literal["approve", "reject", "accept", "assign", "submit", "withdraw", "escalate"]
    revision: int = Field(ge=1)
    note: str = Field(min_length=1, max_length=500)
    executor: int | None = Field(None, gt=0)


class Ticket(Input):
    uid: int = Field(gt=0)
    revision: int = Field(ge=0)


class Device(Input):
    department: str = Field(min_length=1, max_length=80)
    primary_id: int | None = None
    backup_id: int | None = None


def scan(now=None):
    """Commit each queue independently. Surface errors after both have had a turn."""
    failures = []
    for process in (approvals.scan, operations.scan):
        try:
            with db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                process(conn, time.time() if now is None else now)
        except Exception as exc:
            failures.append(exc)
    if failures:
        raise ExceptionGroup("组织督办扫描失败", failures)


def worker(stop):
    while not stop.is_set():
        started = time.monotonic()
        try:
            scan()
        except Exception:
            logging.getLogger(__name__).exception("组织督办部分队列失败，下轮重试")
        stop.wait(max(1, 60 - (time.monotonic() - started)))


def set_department(conn, actor, payload):
    require(payload.name != gaps.UNKNOWN_DEPARTMENT, "请选择有效部门名称", 422)
    tree = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM org_departments")}
    key = next((k for k, v in tree.items() if v["name"] == payload.name), uuid4().hex)
    parent = payload.parent_id
    visited = {key}
    while parent:
        require(parent in tree and parent not in visited, "上级部门不存在或形成循环", 422)
        visited.add(parent)
        parent = tree[parent]["parent_id"]
    conn.execute("""INSERT INTO org_departments(id,name,parent_id,hours) VALUES(?,?,?,?)
        ON CONFLICT(name) DO UPDATE SET parent_id=excluded.parent_id,hours=excluded.hours""",
        (key, payload.name, payload.parent_id or None, payload.hours))
    db.audit(conn, actor["username"], "维护组织架构", f"{payload.name} {payload.parent_id or '企业'} {payload.hours}h")
    return {"id": key}


def panel(conn, actor, scope, archived):
    now = time.time()
    privileged = scope == "admin" or scope in access.DEPARTMENT_ROLES
    people, tickets, duties = [], [], []
    names = access.departments(conn) if privileged or scope.department else []
    departments = db.rows(conn.execute("SELECT * FROM org_departments ORDER BY name")) if scope in ("admin", HEAD) else []
    if privileged:
        people = db.rows(conn.execute(f"""SELECT id,username,{access.ACCOUNT_ROLE_SQL} AS role,active,department
            FROM users WHERE ?='admin' OR (role='user' AND department=?) ORDER BY department,id""",
            (str(scope), scope.department)))
        duties = grants(conn, now, department=None if scope == "admin" else scope.department)
    if scope in access.DEPARTMENT_ROLES:
        visible, params = access.knowledge_predicate(scope)
        tickets = db.rows(conn.execute(f"""SELECT t.id,t.question,t.revision,t.assignee_id,t.status,t.updated_at,
            u.username AS assignee FROM review_tickets t JOIN conversations c ON c.id=t.conversation_id
            JOIN knowledge_bases k ON k.id=c.kb_id LEFT JOIN users u ON u.id=t.assignee_id
            WHERE k.deleting=0 AND {visible} AND t.department=? AND t.closed_at IS NULL
            AND t.status IN ('pending','in_progress') ORDER BY t.updated_at""", (*params, scope.department)))
    reviews = []
    if scope == HEAD and gaps.enabled():
        for gap in gaps.grouped(conn, status="in_review", viewer_department=scope.department):
            if gap["department_only"] and gap["submitted_by"] != actor["username"] and not gap["auto_review"]:
                docs = gaps.supporting_documents(conn, gap["id"], scope.department,
                    [r["id"] for r in gap["document_refs"]], viewer=scope)["documents"]
                filenames = {(d["id"], d["version"]): d["filename"] for d in docs}
                reviews.append({k: gap[k] for k in ("id", "topic", "revision", "submission_note", "submitted_by",
                                                   "revalidation_reason")})
                reviews[-1]["document_refs"] = [dict(ref, filename=filenames.get((ref["id"], ref["version"])))
                                                for ref in gap["document_refs"]]
    devices, alarms = operations.devices(conn, scope)
    return dict(names=names, departments=departments, people=people, grants=duties, duties=DUTIES,
                items=approvals.listing(conn, actor, scope, now, archived=archived),
                actions=approvals.ACTIONS, tickets=tickets, devices=devices, alarms=alarms,
                alerts=operations.alerts(conn, scope), gap_reviews=reviews)


def router(current_user, fresh_role, require_kb, read_file, enqueue_upload):
    api = APIRouter(prefix="/api/organization")

    @contextmanager
    def session(actor, write=True):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            scope = fresh_role(conn, actor)
            require(scope not in access.DEPARTMENT_ROLES or scope.department, "缺少部门归属")
            yield conn, scope

    @api.get("/desk")
    def desk(response: Response, archived: bool = False, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with session(actor, False) as (conn, scope):
            return panel(conn, actor, scope, archived)

    @api.put("/departments")
    def department(payload: Department, actor=Depends(current_user)):
        with session(actor) as (conn, scope):
            require(scope == "admin")
            return set_department(conn, actor, payload)

    @api.patch("/members/{uid}", status_code=204)
    def appoint(uid: int, payload: Appointment, actor=Depends(current_user)):
        with session(actor) as (conn, scope):
            row = account(conn, uid)
            require(row and row["active"] and row["role"] != "admin" and uid != actor["id"] and row["department"])
            require(scope == "admin" or (scope == HEAD and scope.department == row["department"]
                    and HEAD not in (row["role"], payload.role)), "只能调整本部门管理员和员工")
            require(row["role"] == payload.previous and row["department"] == payload.department,
                    "岗位或部门已变动，请刷新", 409)
            if row["role"] == payload.role:
                return
            conn.execute("UPDATE users SET department_admin=?,token_version=token_version+1 WHERE id=?",
                         (access.stored_role(payload.role)[1], uid))
            revoke_for(conn, uid)
            review_tickets.reassign_unavailable(conn, account_id=uid)
            db.audit(conn, actor["username"], "任命" + access.ACCOUNT_ROLES[payload.role], row["username"])

    @api.post("/grants", status_code=201)
    def grant(payload: Grant, actor=Depends(current_user)):
        with session(actor) as (conn, scope):
            row = account(conn, payload.uid)
            require(row and (scope == "admin" or (scope == HEAD and scope.department == row["department"])))
            require(payload.duty in DUTIES and member(conn, payload.uid, row["department"], (OPERATOR,)),
                    "请指定在职部门管理员和有效岗位", 422)
            key, expires = uuid4().hex, time.time() + payload.hours * 3600
            conn.execute("""INSERT INTO org_grants(id,department,issuer,delegate_id,duty,expires)
                VALUES(?,?,?,?,?,?) ON CONFLICT(department,delegate_id,duty) DO UPDATE SET
                id=excluded.id,issuer=excluded.issuer,expires=excluded.expires""",
                (key, row["department"], actor["id"], payload.uid, payload.duty, expires))
            db.audit(conn, actor["username"], "授权" + DUTIES[payload.duty], f"{row['username']} {payload.hours}h {key}")
            return {"id": key}

    @api.delete("/grants/{key}", status_code=204)
    def revoke(key: str, actor=Depends(current_user)):
        with session(actor) as (conn, scope):
            require(scope in ("admin", HEAD))
            changed = conn.execute("DELETE FROM org_grants WHERE id=? AND (?='admin' OR department=?)",
                                   (key, str(scope), scope.department))
            require(changed.rowcount, "授权不可用", 404)
            db.audit(conn, actor["username"], "收回岗位授权", key)

    @api.post("/requests", status_code=201)
    def submit(payload: Request, actor=Depends(current_user)):
        with session(actor) as (conn, scope):
            if payload.peer:
                require(payload.peer != scope.department and payload.peer in access.departments(conn) and payload.handoff,
                        "请指定其他部门并填写可共享的交接摘要", 422)
            return approvals.create(conn, actor, scope, "business", payload.title, payload.details,
                                    peer=payload.peer, handoff=payload.handoff, critical=payload.critical)

    @api.post("/spaces", status_code=201)
    def space(payload: Space, actor=Depends(current_user)):
        with session(actor) as (conn, scope):
            require(scope == HEAD)
            key = uuid4().hex
            conn.execute("""INSERT INTO knowledge_bases(id,name,description,visibility,department)
                VALUES(?,?,'','department',?)""", (key, payload.name, scope.department))
            db.audit(conn, actor["username"], "创建部门专属空间", key)
            return {"id": key}

    @api.post("/policies", status_code=201)
    def policy(file: UploadFile, kb_id: str = Form(max_length=128), actor=Depends(current_user)):
        with session(actor, False) as (conn, scope):
            require(scope in access.DEPARTMENT_ROLES)
            require_kb(conn, kb_id, scope)
        name, content = read_file(file)
        require(len(name) <= 180, "文件名最多 180 字", 422)
        try:
            parts = rag.document_parts(dict(id="proposal", filename=name, content=content, version=1))
        except (ValueError, sources.DocumentContentError) as exc:
            raise HTTPException(422, "无法解析资料，请核对内容") from exc
        require(parts, "未找到可审核的正文", 422)
        with session(actor) as (conn, scope):
            require(scope in access.DEPARTMENT_ROLES)
            kb = require_kb(conn, kb_id, scope)
            return approvals.create(conn, actor, scope, "policy", name, f"{kb['name']} · 仅{scope.department} · {len(parts)} 个片段",
                                    kb_id=kb_id, proposal="\n\n".join(p[2] for p in parts), attachment=content)

    @api.get("/requests/{key}/preview")
    def preview(key: str, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with session(actor, False) as (conn, scope):
            row, item = approvals.get(conn, key, actor, scope)
            require(row["kind"] in ("model", "policy") and row["due"] and not item.get("peer_view"))
            local = approvals.check_space(conn, row, require_kb)
            data = conn.execute("SELECT proposal FROM org_requests WHERE id=?", (key,)).fetchone()[0]
            if row["kind"] == "model":
                from ontology_domains import Publication
                report = approvals.publish_model(conn, actor, local, Publication.model_validate_json(data), True)
                return {"content": json.dumps({"提交模型": json.loads(data), "原文绑定": report["bindings"]},
                                              ensure_ascii=False, indent=2)}
            return {"content": data}

    @api.patch("/requests/{key}")
    def decide(key: str, payload: Decision, actor=Depends(current_user)):
        # A policy approval only enqueues SQL work in this transaction. The
        # document worker owns vector I/O and its lock, never the approver.
        with session(actor) as (conn, scope):
            return approvals.change(conn, key, actor, scope, payload, require_kb, enqueue_upload)

    @api.patch("/tickets/{key}", status_code=204)
    def ticket(key: str, payload: Ticket, actor=Depends(current_user)):
        with session(actor) as (conn, scope):
            operations.transfer_ticket(conn, scope, actor, key, payload)

    @api.put("/devices/{key}", status_code=204)
    def device(key: str, payload: Device, actor=Depends(current_user)):
        with session(actor) as (conn, scope):
            operations.bind(conn, scope, actor, key, payload)

    return api

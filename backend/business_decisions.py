"""Server-side policy checks and human-confirmed, department-scoped work items."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import os
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

import access
import org_policy
import business_facts
import citations
import db
import decision_engine as engine
import gaps
import ontology
import ontology_domains as domains
import ontology_versions as versions
import ontology_store
import sources
import temporal_applicability

MAX_RULE_ROWS = 500
PAGE = 30
NAMES = {"assigned":"已派发", "submitted":"待验收", "returned":"已退回", "closed":"已完成", "cancelled":"已撤销"}


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kb_id: str = Field(min_length=1, max_length=128)
    rule_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    case_ref: str = Field(pattern=r"^[\w.\-]{1,60}$")
    actual: str | None = Field(None, pattern=r"^(?:0|[1-9][0-9]{0,10})(?:\.[0-9]{1,4})?$")
    inputs: dict[str, str | StrictBool] | None = Field(None, strict=True, max_length=24)


class Dispatch(Decision):
    confirmation: str = Field(pattern=r"^[a-f0-9]{64}$")


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=1)
    action: Literal["submit","accept","return","cancel"]
    note: str = Field(min_length=1, max_length=800)


def encode(item):
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",",":"))


def signature(actor, plan):
    body = encode([actor["id"], actor["token_version"], plan]).encode()
    return hmac.new(os.environ["JWT_SECRET"].encode(), b"ontology-dispatch-v2\0"+body, hashlib.sha256).hexdigest()


def available_lead(conn, kb_id, doc_id, department):
    scope = access.Scope(access.DEPARTMENT_ADMIN, department)
    permitted, params = access.predicate(scope)
    visible, args = access.knowledge_predicate(scope)
    return conn.execute(f"""SELECT 1 FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
        WHERE k.id=? AND k.deleting=0 AND d.id=? AND {visible} AND {permitted}
          AND EXISTS (SELECT 1 FROM users u WHERE u.active=1 AND u.role='user'
            AND u.department_admin=1 AND u.department=?)""",
        (kb_id, doc_id, *args, *params, department)).fetchone() is not None


def catalog(conn, kb_id, scope, domain=None, *, impacts=None):
    """Separate from paged graph. Resolve every potentially competing rule before deciding."""
    allowed, args = access.predicate(scope)
    rows = list(conn.execute(f"""SELECT d.id AS doc_id,d.filename,d.version,c.chunk_id,c.digest,c.excerpt,c.locator,
            {citations.PUBLICATION_FIELDS}
        FROM document_chunks c JOIN documents d ON d.id=c.document_id AND c.version=d.version
        {citations.PUBLICATION_JOINS}
        WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND {allowed}
            AND c.excerpt LIKE '%由%部%'
            AND (EXISTS (SELECT 1 FROM ontology_links l WHERE l.chunk_id=c.chunk_id
                         AND l.origin='document' AND l.predicate IN ('上限','下限'))
                 OR NOT EXISTS (SELECT 1 FROM ontology_passages p WHERE p.chunk_id=c.chunk_id
                                AND p.digest=c.digest AND p.extractor=?))
        ORDER BY d.id,c.chunk_id LIMIT ?""", (kb_id,*args,ontology_store.EXTRACTOR,MAX_RULE_ROWS+1)))
    if len(rows)>MAX_RULE_ROWS:
        raise HTTPException(409, "候选片段超过 500 条，无法完整排查冲突。请先拆分知识库。")
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    dates, groups = {}, defaultdict(list)
    for row in rows:
        fact = ontology_store.rule_for(conn, row)
        if not fact:
            continue
        doc_id = row["doc_id"]
        if doc_id not in dates:
            try:
                dates[doc_id] = temporal_applicability.publication_proof(
                    conn, doc_id, today, scope=(kb_id, scope))
            except (ValueError, OSError, KeyError):
                dates[doc_id] = {"blocked":True, "reason":"unreadable"}
        validity = dates[doc_id]
        if validity["blocked"] and validity["reason"] in {
                "expired_source","not_yet_effective_source","superseded_source"}:
            continue
        location = ontology.verified_location(conn, doc_id, row, whole_section=True)
        failed = ""
        if not location or sources.digest(row["excerpt"]) != row["digest"] or citations.publication_reason(row):
            failed = "原文或索引未通过核验"
        elif validity["blocked"] or validity.get("expense_basis"):
            failed = "适用时间需人工确认"
        elif not available_lead(conn, kb_id, doc_id, fact.department):
            failed = "责任部门没有可读取依据的在职管理员"
        rule = ontology.resource("BusinessFact", *ontology.fact_key(row, fact))
        path = ontology.proof(ontology.KB.taskDepartment, [
            (ontology.resource("BusinessTask","preview"), ontology.KB.taskPolicy, rule),
            (rule, ontology.KB.factOwner, ontology.resource("Department", fact.department))])
        if not path:
            failed = "本体关系链不可用"
        record = dict(rule_id=sources.digest(str(rule)), subject=fact.subject, department=fact.department,
                      bound=fact.bound, number=fact.number, unit=fact.unit, quote=fact.quote if location else "",
                      document_id=doc_id, version=row["version"], filename=row["filename"], location=location,
                      chunk_id=row["chunk_id"], digest=row["digest"], steps=path, blocked=failed)
        groups[business_facts.canonical(fact.subject)].append(record)

    result = []
    for records in groups.values():
        # Opposite limits may describe a valid interval. All limits must use the same unit.
        units = {r["unit"] for r in records}
        bounds = {k: {(r["number"],r["department"]) for r in records if r["bound"]==k}
                  for k in ("上限","下限")}
        conflict = len(units)>1 or any(len(v)>1 for v in bounds.values())
        if not conflict and all(bounds.values()):
            conflict = Decimal(next(iter(bounds["下限"]))[0]) > Decimal(next(iter(bounds["上限"]))[0])
        invalid = any(r["blocked"] for r in records)
        for record in records:
            if conflict:
                record["blocked"] = "同一事项存在矛盾的限值、单位或责任部门"
            elif invalid and not record["blocked"]:
                record["blocked"] = "同一事项存在未通过核验的规则"
            result.append(record)
    domain = domain or domains.load(conn, kb_id)[1]
    if impacts is None and (scope == "admin" or scope in access.DEPARTMENT_ROLES) and domain.decisions and domain.objects:
        revision = conn.execute("SELECT revision FROM ontology_models WHERE kb_id=?", (kb_id,)).fetchone()
        if revision:
            impacts = versions.impacts(conn, kb_id, revision[0], domain, verify=True)
    affected = {name for change in impacts or () for name in change["rules"]}
    for name, table in domain.decisions.items():
        record = table_record(conn, kb_id, scope, name, table)
        if name in affected:
            record["blocked"] = "关联对象来源已变化，请在本体治理中核对并重新审核"
        for other in result:
            if business_facts.canonical(name) == business_facts.canonical(other["subject"]):
                record["blocked"] = other["blocked"] = "同一事项同时存在限值和决策表，请先消除歧义"
        result.append(record)
    return sorted(result,key=lambda r:(r["department"],r["subject"],r.get("bound",""),r["rule_id"]))


def table_record(conn, kb_id, scope, name, table):
    definition = table.model_dump(exclude_defaults=True)
    rule_id = sources.digest(encode(["table", kb_id, name, definition]))
    record = dict(rule_id=rule_id, subject=name, department=table.department, kind="table",
                  fields=definition["inputs"], rules=definition["rules"], blocked="")
    rows = domains.evidence(conn, kb_id, scope, source=table.source)["items"]
    if not rows:
        return dict(record, filename="原制度", location="", quote="", version=table.source.version,
                    steps=[], blocked="原文已变更、失效或不可读取")
    record.update(rows[0])
    if not available_lead(conn, kb_id, table.source.document_id, table.department):
        record["blocked"] = "责任部门没有可读取依据的在职管理员"
    fact = business_facts.table_fact(record)
    policy = ontology.resource("BusinessFact", *ontology.fact_key({"doc_id": record["document_id"], **record}, fact))
    record["steps"] = ontology.proof(ontology.KB.taskDepartment, [
        (ontology.resource("BusinessTask", "preview"), ontology.KB.taskPolicy, policy),
        (policy, ontology.KB.factOwner, ontology.resource("Department", table.department))])
    if not record["steps"]:
        record["blocked"] = "本体关系链不可用"
    return record


def evaluate(conn, payload, scope):
    domain = domains.load(conn, payload.kb_id)[1]
    return assess(domain, catalog(conn, payload.kb_id, scope, domain), payload)


def assess(domain, rules, payload):
    """Evaluate against a catalogue verified inside the caller's current transaction."""
    choice = next((r for r in rules if r["rule_id"] == payload.rule_id), None)
    if not choice or choice["blocked"]:
        raise HTTPException(409, choice["blocked"] if choice else "制度已变更或撤下，请刷新后重新判断")
    if choice.get("kind") == "table":
        if payload.actual is not None or payload.inputs is None:
            raise HTTPException(422, "决策表须使用 inputs 提交各项业务数据")
        table = domain.decisions[choice["subject"]]
        try:
            result = engine.decide(domain, table.inputs, table.rules, payload.inputs, applies=table.applies)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    else:
        if payload.actual is None or payload.inputs is not None:
            raise HTTPException(422, "限值判断须提供单个实际值")
        result = compare(choice, payload.actual)
    return {**choice, "kb_id":payload.kb_id, "case_ref":payload.case_ref, **result}


def compare(choice, value):
    """One numeric evaluator for informational checks and confirmed dispatch."""
    try:
        return engine.limit_check(choice, value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def event(actor, state, note):
    return {"actor":actor["username"],"at":gaps.timestamp(),"state":state,"note":note}


def dispatch(conn, actor, payload, scope):
    task_id = sources.digest(encode([payload.kb_id, business_facts.canonical(payload.case_ref)]))
    plan = evaluate(conn, payload, scope)
    if scope != "admin" and plan["department"] != scope.department:
        raise HTTPException(403, "只能派发本部门任务")
    if not plan["breach"] or not hmac.compare_digest(signature(actor, plan), payload.confirmation):
        raise HTTPException(409, "判断结果已变化或无需处置，请重新预览")
    old = conn.execute("SELECT snapshot,state FROM ontology_tasks WHERE id=?", (task_id,)).fetchone()
    if old:
        if json.loads(old["snapshot"]) != plan:
            raise HTTPException(409, "该业务单号已使用，请核对已有任务")
        return {"id":task_id,"state":old["state"],"reused":True}
    entry = event(actor,"assigned",plan["outcome"]+"，请核实实际情况并提交处理结果。")
    conn.execute("""INSERT INTO ontology_tasks
        (id,kb_id,document_id,version,department,state,revision,snapshot,history,updated_at)
        VALUES(?,?,?,?,?,'assigned',1,?,?,?)""",
        (task_id,payload.kb_id,plan["document_id"],plan["version"],plan["department"],
         encode(plan),encode([entry]),entry["at"]))
    db.audit(conn,actor["username"],"派发业务执行任务",task_id,reason_code="ontology_dispatch")
    return {"id":task_id,"state":"assigned","reused":False}


def tasks(conn, kb_id, scope, *, task_id=None, offset=0):
    # Admin retains audit history after withdrawal. Department reads require a live source.
    params = [kb_id]
    where = "b.kb_id=?"
    if scope!="admin":
        permitted,args = access.predicate(scope)
        where += f""" AND b.department=? AND d.id IS NOT NULL AND d.status='ready'
            AND d.source_indexed=1 AND d.version=b.version AND {permitted}"""
        params.extend([scope.department,*args])
    if task_id:
        where += " AND b.id=?"
        params.append(task_id)
    rows = list(conn.execute(f"""SELECT b.* FROM ontology_tasks b
        LEFT JOIN documents d ON d.id=b.document_id AND d.kb_id=b.kb_id
        WHERE {where} ORDER BY CASE WHEN b.state IN ('closed','cancelled') THEN 1 ELSE 0 END,
        b.updated_at DESC,b.id LIMIT ? OFFSET ?""", (*params,PAGE+1,offset)))
    return [dict(id=r["id"],revision=r["revision"],state=r["state"],
                 plan=json.loads(r["snapshot"]),history=json.loads(r["history"])) for r in rows[:PAGE]], len(rows)>PAGE


def change(conn, kb_id, task_id, actor, scope, payload):
    rows,_ = tasks(conn,kb_id,scope,task_id=task_id)
    if not rows:
        raise HTTPException(404,"任务不可用")
    task = rows[0]
    if task["revision"]!=payload.revision:
        raise HTTPException(409,"任务已更新，请刷新")
    if payload.action == "accept" and any(e["actor"] == actor["username"] and e["state"] == "submitted"
                                           for e in task["history"]):
        raise HTTPException(403, "提交人不能验收自己的结果")
    if (payload.action=="submit") != (scope==access.DEPARTMENT_ADMIN):
        raise HTTPException(403,"当前角色不能执行此操作")
    allowed, state = {
        "submit":({"assigned","returned"},"submitted"),
        "accept":({"submitted"},"closed"),
        "return":({"submitted"},"returned"),
        "cancel":({"submitted","assigned","returned"},"cancelled")
    }[payload.action]
    if task["state"] not in allowed:
        raise HTTPException(409,"当前状态不支持此操作")
    if state!="cancelled":
        plan = task["plan"]
        original = Decision(**{key:plan[key] for key in Decision.model_fields if key in plan})
        # Submission sees only department evidence. Acceptance rechecks the full administrator scope.
        try:
            fresh = evaluate(conn,original,scope)
        except HTTPException:
            raise HTTPException(409,"规则或处理权限已变动，请由总管理员核查") from None
        if fresh!=plan:
            raise HTTPException(409,"规则已变化，请由总管理员核查")
    entry = event(actor,state,payload.note)
    if state == "closed":
        # The live re-evaluation above is part of acceptance, not an independent correctness label.
        entry["verification"] = {"outcome": fresh["outcome"], "version": fresh["version"],
                                 "rules": fresh.get("matched", [])}
    updated = conn.execute("""UPDATE ontology_tasks SET state=?,revision=revision+1,history=?,updated_at=?
            WHERE id=? AND revision=?""",
            (state,encode([*task["history"],entry]),entry["at"],task_id,payload.revision))
    if updated.rowcount!=1:
        raise HTTPException(409,"任务已更新，请刷新")
    db.audit(conn,actor["username"],"业务执行任务 · "+NAMES[state],task_id,reason_code="ontology_"+state)
    return {"id":task_id,"state":state,"revision":payload.revision+1}


def router(current_user, review_scope, require_kb):
    api = APIRouter(prefix="/api/ontology")
    def authorize(conn, actor, kb_id, admin_only=False):
        scope = review_scope(conn, actor)
        if admin_only and scope != "admin" and not org_policy.holds(conn, scope, actor["id"], "dispatch"):
            raise HTTPException(403,"需要部门负责人或派发岗位授权")
        require_kb(conn,kb_id,scope)
        return scope

    @api.get("/work")
    def work(kb_id: str, response: Response, offset: int=Query(0,ge=0),
             task_id: str | None=Query(None,pattern=r"^[a-f0-9]{64}$"), actor=Depends(current_user)):
        response.headers["Cache-Control"]="private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope=authorize(conn,actor,kb_id)
            items,more=tasks(conn,kb_id,scope,task_id=task_id,offset=offset)
            rules,warning=[],None
            dispatchable = scope == "admin" or org_policy.holds(conn, scope, actor["id"], "dispatch")
            if dispatchable:
                try:
                    domain = domains.load(conn, kb_id)[1]
                    rules=catalog(conn,kb_id,scope,domain)
                    if scope != "admin":
                        rules = [r for r in rules if r["department"] == scope.department and r.get("document_id")]
                    for rule in rules:
                        for spec in rule.get("fields", {}).values():
                            if spec["kind"] == "ref":
                                spec["choices"] = sorted(k for k, obj in domain.objects.items()
                                                         if obj.type == spec["to"])
                except HTTPException as error:
                    warning=error.detail
            return {"items":items,"more":more,"limit":PAGE,"rules":rules,"warning":warning,
                    "dispatchable": dispatchable, "model_revision": domains.load(conn, kb_id)[0] if dispatchable else None}

    @api.post("/preview")
    def preview(payload:Decision, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope=authorize(conn,actor,payload.kb_id,True)
            plan=evaluate(conn,payload,scope)
            if scope != "admin" and plan["department"] != scope.department:
                raise HTTPException(403,"只能派发本部门任务")
            return {"plan":plan,"confirmation":signature(actor,plan) if plan["breach"] else None}

    @api.post("/dispatch")
    def execute(payload:Dispatch, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope=authorize(conn,actor,payload.kb_id,True)
            return dispatch(conn,actor,payload,scope)

    @api.patch("/tasks/{task_id}")
    def update(task_id:str, kb_id:str, payload:Change, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope=authorize(conn,actor,kb_id)
            return change(conn,kb_id,task_id,actor,scope,payload)

    return api

"""Object-centered application API. Curated relationships inherit the base's SQL visibility."""
from datetime import datetime, timezone
import json
import re
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from rdflib import Graph, Literal, RDF, RDFS

import access
import org_policy
import org_approvals
import business_decisions
import business_facts as bf
import db
import ontology as model
import ontology_agent as agent
import ontology_domains as domains
import ontology_drafts as drafts
import ontology_evaluation as evaluation
import ontology_governance as governance
import ontology_versions as versions
import ontology_processes as processes
import ontology_rechecks as rechecks
import ontology_store as store
import ontology_retrieval as retrieval
import ontology_search as search
import sources

PAGE = 80
MAX_MANUAL = 300


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kb_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=120)


class Link(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kb_id: str = Field(min_length=1, max_length=128)
    subject: str = Field(min_length=1, max_length=80)
    predicate: str = Field(min_length=1, max_length=32)
    target: str = Field(min_length=1, max_length=80)


def entity_id(kb_id, name):
    return str(model.resource("BusinessEntity", kb_id, bf.canonical(name)))


def authored(kb_id, records, *, validate=False):
    graph = Graph()
    nodes = {}

    def entity(name):
        key = bf.canonical(name)
        if key not in nodes:
            uri = nodes[key] = model.resource("BusinessEntity", kb_id, key)
            graph.add((uri, RDF.type, model.KB.BusinessEntity))
            graph.add((uri, RDFS.label, Literal(name)))
        return nodes[key]

    model.add_manual(graph, entity, records)
    if validate and not model.inspect_graph(graph)["valid"]:
        raise HTTPException(422, "关系未通过本体约束校验")
    edges = []
    for row in records:
        edges.append(dict(id=row["id"], subject=row["subject"], predicate=row["predicate"],
                          target=row["target"], origin="manual", created=json.loads(row["details"])["created"]))
    schema, chains = model._rules(model.MODEL.read_text(encoding="utf-8"))
    labels = lambda x: str(schema.value(x, RDFS.label))
    name = lambda x: str(graph.value(x, RDFS.label))
    for prop, steps in chains.items():
        if schema.value(prop, RDFS.domain) != model.KB.BusinessEntity:
            continue
        for path in model.paths(graph, steps):
            proof = [dict(subject=name(s), predicate=labels(p), target=name(t))
                     for s, p, t in zip(path, steps, path[1:])]
            edges.append(dict(id=sources.digest(store.encode([str(prop), *map(str, path)])),
                              subject=name(path[0]), predicate=labels(prop), target=name(path[-1]),
                              origin="inferred", proof=proof))
    return edges


def workspace(conn, kb_id, scope, query, offset, *, domain=None, process_matches=None):
    hits = process_matches or processes.lookup(conn, kb_id, scope, query)
    if hits:
        for edge in hits:
            edge.update(subject_id=entity_id(kb_id, edge["subject"]), target_id=entity_id(kb_id, edge["target"]))
        return dict(links=hits[offset:offset+PAGE], more=len(hits)>offset+PAGE, skipped=0, limit=PAGE,
                    question=[hits[0]["subject"], hits[0]["predicate"]], warning="演示流程，正式使用前须审核。",
                    predicates=sorted(model.editable_relations()))
    domain = domain or domains.load(conn, kb_id)[1]
    structured = domains.question(domain, query)
    question = structured or bf.question(query)
    goal = None if question else search.goal(query)
    warning = ""
    if goal:
        try:
            edge = search.model_path(kb_id, domain, *goal)
            if edge:
                matches = [edge]
            else:
                result = retrieval.discover(conn, kb_id, scope, *goal)
                if result.status != "matched":
                    raise search.Stopped(result.status)
                matches = result.edges()
        except search.Stopped as exc:
            matches = []
            warning = {
                "ambiguous": "存在多条同样短的关联路径，请指定中间关系。",
                "overflow": "超出自动追溯范围，请指定中间关系。",
                "conflict": "可见资料存在冲突，请先核对原文。",
                "unverified": "有原文无法核验，已停止追溯。",
            }.get(str(exc), "")
    else:
        manual = [] if structured else authored(kb_id, model.manual_links(conn, kb_id))
        manual.extend(domains.edges(kb_id, domain))
    subject, field = question or ("", "")
    term = "" if question or goal else bf.canonical(query)
    if term:
        term = next((bf.canonical(name) for name, obj in domain.objects.items()
                     if any(bf.canonical(alias) == term for alias in obj.aliases)), term)
    if not goal:
        matches = [e for e in manual if any(term in bf.canonical(e[k]) for k in ("subject", "predicate", "target"))]
        if term and not question:
            matches.extend(processes.edges(conn, kb_id, scope, term))
    if question:
        matches = [e for e in matches if bf.canonical(e["subject"]) == bf.canonical(subject)
                   and e["predicate"] == field]
    derived = not structured and retrieval.is_chain(field)
    if derived:
        matches.extend(retrieval.plan(conn, kb_id, scope, subject, field).edges())
    links = matches[offset:offset + PAGE]
    space = PAGE - len(links)
    rows = [] if derived or structured or goal else store.candidates(conn, kb_id, scope, term=term, exact=subject, predicate=field,
                                               limit=space + 1, offset=max(0, offset - len(matches)))
    skipped = 0
    for row in rows[:space]:
        verified = store.verified_fact(conn, row)
        if not verified:
            skipped += 1
            continue
        fact, _ = verified
        edge = dict(id=row["link_id"], origin=row["origin"], subject=fact.subject, predicate=fact.predicate,
                    target=fact.target, quote=fact.quote, citation=sources.public_citation(row, 1))
        if fact.bound and fact == bf.policy(row["excerpt"]):
            rule = model.resource("BusinessFact", *model.fact_key(row, fact))
            edge["policy_key"] = sources.digest(str(rule))
        links.append(edge)
    # Use the execution service's live queue scope. Employees cannot see case numbers.
    tasks = {}
    if scope == "admin" or (scope in access.DEPARTMENT_ROLES and scope.department):
        queue, _ = business_decisions.tasks(conn, kb_id, scope)
        for item in queue:
            plan = item["plan"]
            tasks.setdefault(plan["rule_id"], []).append({
                "id": item["id"], "case_ref": plan["case_ref"], "state": business_decisions.NAMES[item["state"]]})
    for edge in links:
        if "policy_key" in edge:
            key = edge.pop("policy_key")
            if key in tasks:
                edge["tasks"] = tasks[key]
            if scope == "admin":
                edge["rule_id"] = key
        target = (str(model.resource("Value", kb_id, edge["id"])) if edge.get("scalar")
                  else entity_id(kb_id, edge["target"]))
        edge.update(subject_id=entity_id(kb_id, edge["subject"]), target_id=target)
    return dict(links=links, more=offset + PAGE < len(matches) or len(rows) > space, skipped=skipped,
                limit=PAGE, question=question or goal, warning=warning, predicates=sorted(model.editable_relations()))


def compare_amount(conn, kb_id, scope, measurement):
    subject, actual, unit, requested = measurement
    warning = "可见制度中没有唯一且适用的同单位限值，请核对事项、单位与适用条件。"
    choices = []
    for bound in ("上限", "下限"):
        result = retrieval.plan(conn, kb_id, scope, subject, bound)
        if result.status in {"absent", "inactive"}:
            continue
        if result.status != "matched":
            return {"links": [], "warning": warning}
        row, = result.rows
        fact = store.rule_for(conn, row)
        if (not fact or fact.unit != unit or fact.bound != bound
                or not model.verified_location(conn, row["doc_id"], row, whole_section=True)):
            return {"links": [], "warning": warning}
        choices.append((row, fact))
    if len(choices) == 2:
        from decimal import Decimal
        if Decimal(choices[0][1].number) < Decimal(choices[1][1].number):
            return {"links": [], "warning": warning}
    outputs = []
    for row, fact in choices:
        if requested and fact.bound != requested:
            continue
        try:
            result = business_decisions.compare(dict(unit=unit, number=fact.number, bound=fact.bound), actual)
        except HTTPException as exc:
            return {"links": [], "warning": exc.detail}
        edge = dict(id=row["link_id"], subject=fact.subject, predicate=fact.bound, target=fact.target,
                    origin="document", citation=sources.public_citation(row,1),
                    comparison=dict(**result, unit=unit, department=fact.department))
        if scope == "admin":
            rule = model.resource("BusinessFact", *model.fact_key(row, fact))
            edge["rule_id"] = sources.digest(str(rule))
        outputs.append(edge)
    return {"links": outputs} if outputs else {"links": [], "warning": warning}


def router(current_user, fresh_role, require_kb):
    api = APIRouter(prefix="/api/ontology")

    def authorize(conn, actor, kb_id, write=False, *, platform=False):
        scope = fresh_role(conn, actor)
        if platform and scope != "admin":
            raise HTTPException(403, "此操作需要总管理员权限")
        if write:
            org_policy.model_scope(conn, kb_id, scope)
        require_kb(conn, kb_id, scope)
        return scope

    def session(conn, kb, scope):
        return agent.Session(conn, kb, scope, lambda: authored(kb, model.manual_links(conn, kb)), compare_amount)

    @api.get("/processes")
    def process_list(kb_id: str, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            return processes.listing(conn, kb_id, authorize(conn, actor, kb_id))

    @api.get("/processes/detail")
    def process_detail(kb_id: str, document_id: str, stamp: str, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            return processes.detail(conn, kb_id, authorize(conn, actor, kb_id), document_id, stamp, actor)

    @api.post("/processes/trial")
    def process_trial(payload: processes.Trial, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            return processes.trial(conn, authorize(conn, actor, payload.kb_id), payload)

    @api.post("/processes/requests", status_code=201)
    def process_submit(payload: processes.Filing, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return processes.file_request(conn, actor, authorize(conn, actor, payload.kb_id), payload)

    @api.post("/rechecks")
    def recheck(kb_id: str, response: Response, force: bool = True, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        return rechecks.refresh(kb_id, authorize=lambda conn: authorize(conn, actor, kb_id, platform=True), force=force)

    @api.get("/domain/versions")
    def history_versions(kb_id: str, response: Response, offset: int = Query(0, ge=0), actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            authorize(conn, actor, kb_id, platform=True)
            return versions.listing(conn, kb_id, offset)

    @api.post("/domain/restore")
    def restore_version(payload: versions.Restore, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE" if payload.confirm else "BEGIN")
            scope = authorize(conn, actor, payload.kb_id, platform=True)
            return versions.restore(conn, actor, scope, payload)

    @api.post("/agent")
    def reason(payload: agent.Request, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, payload.kb_id)
            live = session(conn, payload.kb_id, scope)
            return dict(revision=live.revision, **live.run(payload))

    @api.get("/governance")
    def scan(kb_id: str, response: Response, page: int = Query(1, ge=1, le=100000), actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, kb_id, True)
            return governance.scan(conn, kb_id, scope, page)

    @api.post("/agent/compare")
    def compare_goals(payload: agent.Comparison, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, payload.kb_id, True)
            return session(conn, payload.kb_id, scope).compare(payload.goals)

    @api.post("/evaluations")
    def evaluate(payload: evaluation.Suite, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        kb = payload.kb_id
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, kb, True)
            if payload.view == "employee":
                if payload.department and payload.department not in access.departments(conn):
                    raise HTTPException(422, "未登记的部门")
                scope = access.Scope("user", payload.department)
                require_kb(conn, kb, scope)
            live = session(conn, kb, scope)
            results = evaluation.replay(live, payload)
        # Avoid holding the application writer lock while traversing sources.
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            authorize(conn, actor, kb, True)
            require_kb(conn, kb, scope)
            return evaluation.save(conn, actor, payload, live.revision, results)

    @api.get("/evaluations/samples")
    def samples(kb_id: str, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            authorize(conn, actor, kb_id, True)
            return evaluation.samples(conn, kb_id)

    @api.get("/evaluations")
    def history(kb_id: str, response: Response, offset: int = Query(0, ge=0), actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, kb_id, True)
            return evaluation.history(conn, kb_id, offset, None if scope == "admin" else scope.department)

    @api.get("/evaluations/{key}")
    def report(kb_id: str, key: str, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, kb_id, True)
            return evaluation.detail(conn, kb_id, key, None if scope == "admin" else scope.department)

    @api.get("/domain")
    def domain(kb_id: str, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            authorize(conn, actor, kb_id, True)
            revision, definition = domains.load(conn, kb_id)
            return dict(revision=revision, definition=definition.model_dump(exclude_defaults=True))

    @api.get("/domain/sources")
    def sources_for_rules(kb_id: str, response: Response, q: str = Query("", max_length=120),
                          offset: int = Query(0, ge=0), actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, kb_id, True)
            return domains.evidence(conn, kb_id, scope, query=q, offset=offset)

    @api.put("/domain")
    def publish(payload: domains.Publication, validate_only: bool = False, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN" if validate_only else "BEGIN IMMEDIATE")
            scope = authorize(conn, actor, payload.kb_id, True)
            if scope != "admin" and not validate_only:
                report = org_approvals.publish_model(conn, actor, scope, payload, True)
                name = require_kb(conn, payload.kb_id, scope)["name"]
                pending = org_approvals.create(conn, actor, scope, "model", name + " · 模型变更",
                    f"基于 v{payload.revision} · {report['objects']} 个对象 · {report['decisions']} 张决策表",
                    kb_id=payload.kb_id, proposal=payload.model_dump_json(exclude_unset=True))
                return dict(report, pending=pending["id"])
            if payload.draft_id or payload.draft_ids:
                return drafts.approve(conn, actor, scope, payload, validate_only)
            return domains.publish(conn, actor, scope, payload, validate_only)

    @api.post("/domain/fusion")
    def fusion(payload: domains.Fusion, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            authorize(conn, actor, payload.kb_id, True)
            return drafts.fusion(conn, payload.kb_id, payload.draft_ids)

    @api.post("/domain/drafts")
    def extract(payload: drafts.Request, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = authorize(conn, actor, payload.kb_id, True)
            return drafts.enqueue(conn, payload.kb_id, payload.document_id, actor, version=payload.version, scope=scope)

    @api.get("/domain/drafts")
    def pending(kb_id: str, response: Response, offset: int = Query(0, ge=0), actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, kb_id, True)
            return drafts.listing(conn, kb_id, scope, offset)

    @api.get("/domain/drafts/{key}")
    def inspect_draft(key: str, kb_id: str, response: Response, actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            authorize(conn, actor, kb_id, True)
            return drafts.detail(conn, kb_id, key)

    @api.delete("/domain/drafts/{key}")
    def discard_draft(key: str, kb_id: str, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            authorize(conn, actor, kb_id, True)
            return drafts.discard(conn, actor, kb_id, key)

    @api.get("/objects")
    def objects(response: Response, kb_id: str = Query(min_length=1, max_length=128),
                q: str = Query("", max_length=120), offset: int = Query(0, ge=0), actor=Depends(current_user)):
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, kb_id)
            return workspace(conn, kb_id, scope, q, offset)

    @api.post("/resolve")
    def resolve(payload: Question, response: Response, actor=Depends(current_user)):
        """Return a live relation lookup, never a synthetic citation or a stored chat turn."""
        response.headers["Cache-Control"] = "private, no-store"
        with db.connect() as conn:
            conn.execute("BEGIN")
            scope = authorize(conn, actor, payload.kb_id)
            hits = processes.lookup(conn, payload.kb_id, scope, payload.text)
            if hits:
                return workspace(conn, payload.kb_id, scope, payload.text, 0, process_matches=hits)
            measurement = bf.measurement(payload.text)
            if measurement:
                return compare_amount(conn, payload.kb_id, scope, measurement)
            domain = domains.load(conn, payload.kb_id)[1]
            structured = domains.question(domain, payload.text)
            if not structured and not bf.question(payload.text) and not search.goal(payload.text):
                return {"links": []}
            question = None if structured else retrieval.intent(payload.text)
            direct = question and not retrieval.is_chain(question[1])
            if direct:
                result = retrieval.plan(conn, payload.kb_id, scope, *question)
                if result.status not in {"matched", "absent"}:
                    return {"links": [], "warning": "关系存在冲突或依据不完整，请在业务对象页核对可见来源。"}
            report = workspace(conn, payload.kb_id, scope, payload.text, 0, domain=domain)
            if report["warning"]:
                return {"links": [], "warning": report["warning"]}
            if direct:
                allowed = {row["link_id"] for row in result.rows}
                report["links"] = [e for e in report["links"] if e["origin"] == "manual" or
                                   "object_type" in e or e["id"] in allowed]
            if report["more"] or report["skipped"]:
                return {"links": []}
            return {"links": report["links"],
                    "multiple": len({edge["target_id"] for edge in report["links"]}) > 1}

    @api.post("/links")
    def create(payload: Link, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            kb = payload.kb_id
            authorize(conn, actor, kb, platform=True)
            s, p, t = payload.subject, payload.predicate, payload.target
            if p not in model.editable_relations() or bf.canonical(s) == bf.canonical(t):
                raise HTTPException(422, "请选择模型允许的直接关系，并填写两个不同对象")
            if any(re.search(r"[\x00-\x1f\x7f]", value) for value in (s, t)):
                raise HTTPException(422, "对象名包含控制字符")
            records = model.manual_links(conn, kb)
            for row in records:
                if (bf.canonical(row["subject"]), row["predicate"], bf.canonical(row["target"])) == (
                        bf.canonical(s), p, bf.canonical(t)):
                    return {"id": row["id"], "reused": True}
            if len(records) >= MAX_MANUAL:
                raise HTTPException(409, "本空间已达到 300 条手工关系上限")
            key = uuid4().hex
            details = {"created": datetime.now(timezone.utc).isoformat()}
            conn.execute(store.INSERT, store.statement(key, kb, None, s, p, t, details, "manual"))
            authored(kb, model.manual_links(conn, kb), validate=True)
            db.audit(conn, actor["username"], "发布本体关系", key, reason_code="ontology_assert")
            return {"id": key, "reused": False}

    @api.delete("/links/{key}")
    def retract(key: str, kb_id: str, actor=Depends(current_user)):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            authorize(conn, actor, kb_id, platform=True)
            changed = conn.execute("""DELETE FROM ontology_links WHERE id=? AND kb_id=? AND origin='manual'""",
                                   (key, kb_id))
            if not changed.rowcount:
                raise HTTPException(404, "关系不存在或已撤回")
            db.audit(conn, actor["username"], "撤回本体关系", key, reason_code="ontology_retract")
            return {"id": key}

    return api

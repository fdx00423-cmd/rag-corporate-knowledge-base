"""Version-pinned business processes. A shared space never implies access to a process."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re

from fastapi import HTTPException
from pydantic import Field

import access
from business_facts import canonical
import citations
import decision_engine as engine
import document_digest
import ontology
from ontology_store import encode
from org_policy import require
import sources
import temporal_applicability


class Step(engine.Strict):
    name: str = Field(min_length=1, max_length=80)
    topic: engine.Name
    check: engine.Name
    inputs: dict[engine.Name, engine.Property] = Field(min_length=1, max_length=24)
    rules: list[engine.Rule] = Field(min_length=1, max_length=32)
    source: engine.Source


class Process(engine.Strict):
    name: str = Field(min_length=1, max_length=100)
    filename: str
    digest: str
    department: str | None
    steps: list[Step] = Field(min_length=1, max_length=100)
    # Include the title and scope declarations, even though they are not work steps.
    passages: dict[str, str]


class Trial(engine.Strict):
    kb_id: str = Field(min_length=1, max_length=128)
    document_id: str = Field(min_length=1, max_length=128)
    stamp: str = Field(pattern="^[a-f0-9]{64}$")
    step: int = Field(ge=1, le=100)
    inputs: dict[engine.Name, engine.Value] = Field(default_factory=dict, max_length=24)


class Filing(Trial):
    note: str = Field(default="", max_length=800)
    confirm: bool
    request_id: str = Field(pattern="^[a-f0-9]{32}$")


def version(kb, doc, rev, model):
    return sources.digest(encode([kb, doc, rev, model.model_dump(exclude_defaults=True)]))


def _valid(conn, row, model, chunks, scope, today):
    if (row["status"] != "ready" or not row["source_indexed"] or citations.publication_reason(row)
            or row["version"] != row["pinned"] or row["department"] != model.department
            or row["classification"] != "shared" or row["filename"] != model.filename
            or row["content_digest"] != model.digest or document_digest.sha256(row["content"]) != model.digest
            or version(row["kb_id"], row["doc_id"], row["version"], model) != row["stamp"]
            or len(chunks) != row["chunk_count"] or len(chunks) != len(model.passages)):
        return False
    for key, chunk in chunks.items():
        if (model.passages.get(key) != chunk["digest"] or sources.digest(chunk["excerpt"]) != chunk["digest"]
                or not ontology.verified_location(conn, row["doc_id"], chunk, whole_section=True)):
            return False
    for step in model.steps:
        src = step.source
        if (src.document_id != row["doc_id"] or src.version != row["version"]
                or model.passages.get(src.chunk_id) != src.digest):
            return False
    policy = temporal_applicability.publication_proof(conn, row["doc_id"], today, scope=(row["kb_id"], scope))
    return not policy["blocked"] and not policy.get("expense_basis")


def load(conn, kb, scope, *, doc=None, page=None):
    """Read only authorized originals and their matching, indexed sections in one SQL snapshot."""
    acl, params = access.predicate(scope)
    visible, space_args = access.knowledge_predicate(scope)
    filt = " AND d.id=?" if doc else ""
    args = (kb, *space_args, *params, *((doc,) if doc else ()))
    join = f"""FROM ontology_processes p JOIN documents d ON d.id=p.document_id AND d.kb_id=p.kb_id
               JOIN knowledge_bases k ON k.id=d.kb_id {citations.PUBLICATION_JOINS}"""
    where = f"WHERE p.kb_id=? AND k.deleting=0 AND {visible} AND {acl}{filt}"
    page_sql = ""
    if page is not None:
        page_sql = " LIMIT ? OFFSET ?"
        args += (ontology.PAGE_SIZE + 1, (page - 1) * ontology.PAGE_SIZE)
    records = list(conn.execute(f"""SELECT d.id AS doc_id,d.version,d.kb_id,d.department,d.filename,d.content,
        d.content_digest,d.status,d.source_indexed,d.classification,d.chunk_count,p.version AS pinned,
        p.stamp,p.definition,{citations.PUBLICATION_FIELDS} {join} {where}
        ORDER BY d.department,d.filename,d.id{page_sql}""", args))
    more = page is not None and len(records) > ontology.PAGE_SIZE
    if more:
        records.pop()
    chunks = defaultdict(dict)
    for start in range(0, len(records), 100):
        ids = [r["doc_id"] for r in records[start:start+100]]
        for chunk in conn.execute(f"""SELECT c.document_id,d.id AS doc_id,c.chunk_id,c.digest,c.locator,c.excerpt,
             d.kb_id,d.department,d.department AS doc_department,d.version,d.classification,d.filename,d.source_url
             FROM document_chunks c JOIN documents d ON c.document_id=d.id AND c.version=d.version
             JOIN ontology_passages op ON op.chunk_id=c.chunk_id AND op.digest=c.digest
             WHERE d.kb_id=? AND {acl} AND d.id IN ({','.join('?' for _ in ids)})""", (kb, *params, *ids)):
            chunks[chunk["document_id"]][chunk["chunk_id"]] = chunk
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    valid, stale = [], []
    for row in records:
        key = row["doc_id"]
        try:
            model = Process.model_validate_json(row["definition"])
            if _valid(conn, row, model, chunks[key], scope, today):
                valid.append((row, model, chunks[key]))
                continue
        except (ValueError, OSError, KeyError):
            pass
        stale.append(row["filename"])
    return valid, stale, more


def listing(conn, kb, scope):
    processes, stale, _ = load(conn, kb, scope)
    items = []
    for row, model, chunks in processes:
        items.append(dict(document_id=row["doc_id"], name=model.name, filename=model.filename,
                          version=row["version"], department=model.department, stamp=row["stamp"],
                          steps=[dict(name=s.name, topic=s.topic, check=s.check) for s in model.steps],
                          passages=len(chunks), rules=sum(len(s.rules) for s in model.steps)))
    return dict(items=items, stale=stale if scope == "admin" else [], department=getattr(scope, "department", None))


def current(conn, kb, scope, doc, stamp):
    records, _, _ = load(conn, kb, scope, doc=doc)
    require(len(records) == 1 and records[0][0]["stamp"] == stamp, "业务依据不可用或已更新，请刷新目录", 409)
    return records[0]


def follow_ups(step):
    """Only hide the optional answer of a single, unambiguous Boolean implication."""
    if len(step.rules) != 2 or step.rules[0].when != {"field": step.check, "op": "eq", "value": False}:
        return {}
    match step.rules[1].when:
        case {"all": [{"field": trigger, "op": "eq", "value": True},
                      {"field": answer, "op": "eq", "value": False}]}:
            if (answer in step.inputs and trigger in step.inputs and answer != step.check
                    and step.inputs[trigger].required and not step.inputs[answer].required
                    and step.inputs[trigger].kind == step.inputs[answer].kind == "boolean"):
                return {answer: trigger}
    return {}


def detail(conn, kb, scope, doc, stamp, actor):
    import org_approvals
    row, model, chunks = current(conn, kb, scope, doc, stamp)
    # No cross-department handoffs, case text or names in the process catalogue.
    cases = []
    if getattr(scope, "department", None) and scope != "admin":
        for r in conn.execute("""SELECT id,proposal,stage FROM org_requests
                WHERE kb_id=? AND department=? AND kind='business' AND proposal IS NOT NULL
                AND (author=? OR executor=? OR ?=1) ORDER BY updated_at DESC,id LIMIT 100""",
                (kb, scope.department, actor["id"], actor["id"], int(scope in access.DEPARTMENT_ROLES))):
            link = json.loads(r["proposal"])
            if link.get("stamp") == stamp and link.get("process") == doc:
                cases.append(dict(id=r["id"], section=model.steps[link["step"]-1].name,
                                  status=org_approvals.STAGES[r["stage"]]))
    return dict(name=model.name, cases=cases, steps=[dict(name=s.name, topic=s.topic, check=s.check,
                inputs=s.inputs, follow_ups=follow_ups(s), rules=s.rules,
                citation=sources.public_citation(chunks[s.source.chunk_id], i))
                for i, s in enumerate(model.steps, 1)])


def evaluate(step, supplied):
    try:
        result = engine.decide(engine.Domain(), step.inputs, step.rules, supplied)
        for key, value in result["inputs"].items():
            spec = step.inputs[key]
            if spec.kind in engine.NUMERIC and (value.startswith("-") or
                    (spec.unit in ("分", "%") and float(value) > 100)):
                raise ValueError(f"{key} 超出有效范围")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if result["status"] == "unknown" and not result["missing"]:
        result["missing"] = [key for key in step.inputs if key not in supplied]
    if result["status"] == "unmatched":
        result["outcome"] = "本项未发现偏差，仍需按原文办理"
    return result


def trial(conn, scope, data):
    row, model, chunks = current(conn, data.kb_id, scope, data.document_id, data.stamp)
    require(data.step <= len(model.steps), "请选择有效环节", 422)
    step = model.steps[data.step-1]
    result = evaluate(step, data.inputs)
    suggested_note = ""
    if result["status"] in ("review", "unmatched"):
        reasons = ["未满足「" + step.check + "」" if name == "核对项未满足" else name
                   for name in result["matched"]]
        suggested_note = f"申请办理《{model.name}》的「{step.name}」。"
        if reasons:
            suggested_note += "请复核以下事项：" + "、".join(reasons) + "。"
    return dict(name=model.name, section=step.name, department=model.department,
                suggested_note=suggested_note if len(suggested_note) <= 800 else f"请按所附核对结果办理「{step.name}」。",
                citation=sources.public_citation(chunks[step.source.chunk_id], 1),
                display={key:engine.display(value,step.inputs[key]) for key,value in result["inputs"].items()},
                **result)


def file_request(conn, actor, scope, data):
    import org_approvals
    require(data.confirm and scope != "admin" and getattr(scope, "department", None), "请使用部门账号确认提交")
    report = trial(conn, scope, data)
    require(report["department"] in (None, scope.department), "只能发起本部门或全员业务")
    require(report["status"] in ("review", "unmatched"), "请补全本项信息后再发起申请", 422)
    binding = dict(process=data.document_id, stamp=data.stamp, step=data.step, request_id=data.request_id,
                   inputs=report["inputs"], status=report["status"])
    key = sources.digest(encode([actor["id"], data.request_id]))[:32]
    require(not conn.execute("SELECT 1 FROM org_requests WHERE id=?", (key,)).fetchone(), "该申请已提交", 409)
    details = [data.note.strip() or report["suggested_note"], "演示制度自查 · " + report["outcome"],
               "、".join(report["matched"])]
    details += [f"{k} · {v}" for k, v in report["display"].items()]
    ref = report["citation"]
    details.append(f"{ref['filename']} v{ref['version']} · {ref['location']}")
    return org_approvals.create(conn, actor, scope, "business", report["name"] + " · " + report["section"],
                                "\n".join(filter(None, details)), kb_id=data.kb_id,
                                proposal=encode(binding), request_key=key)


def protect_history(conn, scope, items):
    """Hide titles, review notes and inputs when their source is no longer readable."""
    by_id = {item["id"]:item for item in items}
    stamps = {}
    keys = list(by_id)
    for start in range(0, len(keys), 100):
        batch = keys[start:start+100]
        for key, raw in conn.execute(f"""SELECT id,proposal FROM org_requests WHERE proposal IS NOT NULL
                AND id IN ({','.join('?' for _ in batch)})""", batch):
            item = by_id[key]
            kb = item["kb_id"]
            if kb not in stamps:
                stamps[kb] = {r["stamp"] for r,_,_ in load(conn,kb,scope)[0]}
            if json.loads(raw).get("stamp") not in stamps[kb]:
                item.update(title="流程依据已失效", details="需重新核实当前资料与阅读范围。", history=[],
                            actions=[a for a in item["actions"] if a in ("withdraw","reject","escalate")])


def verify_request(conn, row, scope):
    data = conn.execute("SELECT proposal FROM org_requests WHERE id=?", (row["id"],)).fetchone()[0]
    if not data:
        return
    link = json.loads(data)
    report = trial(conn, scope, Trial(kb_id=row["kb_id"], document_id=link["process"], stamp=link["stamp"],
                                       step=link["step"], inputs=link["inputs"]))
    require(report["department"] in (None, row["department"]) and report["status"] == link["status"],
            "业务依据已变化，请退回后重提", 409)


def edges(conn, kb, scope, term):
    """Names of sections are local to their process. Topics deliberately span processes."""
    for row, model, chunks in load(conn, kb, scope)[0]:
        for step in model.steps:
            label = model.name + " · " + step.name
            source = chunks[step.source.chunk_id]
            for s,p,t in ((model.name, "业务环节", label), (label, "关联主题", step.topic),
                          (label, "核对事项", step.check)):
                if term and all(term not in canonical(v) for v in (s,p,t)):
                    continue
                yield dict(id=sources.digest(encode([row["stamp"],s,p,t])), origin="process",
                           subject=s, predicate=p, target=t, scalar=p=="核对事项",
                           citation=sources.public_citation(source,1), quote=source["excerpt"])


def lookup(conn, kb, scope, text):
    """Constrained process queries. Never infer an approver from a topic or document owner."""
    q = re.sub(r"^(请问|查询|帮我查一下)", "", text.strip()).rstrip("？?。 ")
    field = next((s for s in ("有哪些业务", "有哪些环节", "有哪些流程", "所属部门", "适用范围", "核对事项", "业务环节")
                  if q.endswith(s)), None)
    if not field:
        return None
    subject = q[:-len(field)].rstrip(" 的→")
    if not subject:
        return None
    records, _, _ = load(conn, kb, scope)
    hits = []
    for row, model, chunks in records:
        if field in ("有哪些业务", "有哪些流程"):
            if subject != (model.department or "全员"):
                continue
            values = [("业务流程", model.name, None)]
        elif subject == model.name:
            if field in ("所属部门", "适用范围"):
                values = [("适用范围", model.department or "全员", None)]
            elif field == "核对事项":
                values = [(s.name, s.check, s) for s in model.steps]
            else:
                values = [("业务环节", s.name, s) for s in model.steps]
        else:
            continue
        for label, target, step in values:
            source = chunks[step.source.chunk_id] if step else next(
                (c for c in chunks.values() if c["excerpt"].startswith("适用范围：")),
                min(chunks.values(), key=lambda c: json.loads(c["locator"]).get("paragraph_no", 0)))
            hits.append(dict(subject=subject, predicate=label, target=target, origin="process",
                             citation=sources.public_citation(source, len(hits)+1), quote=source["excerpt"],
                             id=sources.digest(encode([row["stamp"], subject, label, target]))))
    return hits or None

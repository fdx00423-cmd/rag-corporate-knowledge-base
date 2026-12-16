"""Per-space authored models. Only the object graph is public to readers of the space."""
from datetime import datetime, timedelta, timezone
import re
from typing import Annotated

from fastapi import HTTPException
from pydantic import Field, ValidationError, model_validator

import access
from business_facts import canonical
import citations
import db
from decision_engine import Domain, Strict, display
import ontology
import ontology_versions
from ontology_conflicts import analyze
from ontology_store import encode
import sources
import temporal_applicability


DraftKey = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class Fusion(Strict):
    kb_id: str = Field(min_length=1, max_length=128)
    draft_ids: list[DraftKey] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique_keys(self):
        if len(set(self.draft_ids)) != len(self.draft_ids):
            raise ValueError("草稿不能重复选择")
        return self


class Publication(Fusion):
    draft_ids: list[DraftKey] = Field(default_factory=list, min_length=1, max_length=8)
    revision: int = Field(ge=0)
    definition: dict
    draft_id: DraftKey | None = None

    @model_validator(mode="after")
    def single_or_batch(self):
        if self.draft_id and self.draft_ids:
            raise ValueError("单份审核和融合审核不能同时提交")
        return self


def load(conn, kb_id):
    row = conn.execute("SELECT revision,definition FROM ontology_models WHERE kb_id=?", (kb_id,)).fetchone()
    if not row:
        return 0, Domain()
    return row["revision"], Domain.model_validate_json(row["definition"])


def evidence(conn, kb_id, scope, *, source=None, query="", offset=0, document_id=None):
    """A binding pins the exact complete passage, never the first document with a matching name."""
    allowed, args = access.predicate(scope)
    if source:
        where = "c.chunk_id=? AND d.id=? AND d.version=? AND c.digest=?"
        params = (source.chunk_id, source.document_id, source.version, source.digest)
    elif document_id is not None:
        where, params = "d.id=?", (document_id,)
    else:
        pattern = "%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        where = "(d.filename LIKE ? ESCAPE '!' OR c.excerpt LIKE ? ESCAPE '!')"
        params = (pattern, pattern)
    rows = list(conn.execute(f"""SELECT d.id AS doc_id,d.filename,d.version,c.chunk_id,c.digest,c.excerpt,c.locator,
                {citations.PUBLICATION_FIELDS}
            FROM document_chunks c JOIN documents d ON d.id=c.document_id AND c.version=d.version
            {citations.PUBLICATION_JOINS}
            WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND {allowed} AND {where}
            ORDER BY d.id,c.rowid LIMIT 31 OFFSET ?""", (kb_id, *args, *params, offset)))
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    dates, items = {}, []
    for row in rows[:30]:
        doc = row["doc_id"]
        if (citations.publication_reason(row) or sources.digest(row["excerpt"]) != row["digest"]
                or not row["excerpt"].strip()):
            continue
        location = ontology.verified_location(conn, doc, row, whole_section=True)
        if not location:
            continue
        if doc not in dates:
            try:
                dates[doc] = temporal_applicability.publication_proof(conn, doc, today, scope=(kb_id, scope))
            except (OSError, ValueError, KeyError):
                dates[doc] = {"blocked": True}
        if dates[doc]["blocked"] or dates[doc].get("expense_basis"):
            continue
        items.append(dict(document_id=doc, version=row["version"], chunk_id=row["chunk_id"], digest=row["digest"],
                          quote=row["excerpt"], location=location, filename=row["filename"]))
    return dict(items=items, more=len(rows) > 30)


def parse(definition):
    try:
        if len(encode(definition).encode()) > 131072:
            raise ValueError("模型超过 128 KiB")
        return Domain.model_validate(definition).check()
    except ValidationError as exc:
        problem = exc.errors()[0]
        path = ".".join(map(str, problem["loc"]))
        raise HTTPException(422, f"{path} 格式无效 · {problem['msg']}") from None
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, str(exc)) from None


def publish(conn, actor, scope, payload, validate_only, *, drafts=(), candidate=None, restored=None, audit_source="http"):
    kb = payload.kb_id
    revision, current = load(conn, kb)
    if revision != payload.revision:
        raise HTTPException(409, "模型已由其他人更新，请重新加载最新版本")
    model = parse(payload.definition)
    bindings = []
    for name, table in model.decisions.items():
        rows = evidence(conn, kb, scope, source=table.source)["items"]
        if not rows:
            raise HTTPException(422, f"{name} 未绑定当前可核验的完整制度段落")
        bindings.append(dict(subject=name, **rows[0]))
    analysis = analyze(model)
    if not validate_only and analysis["conflicts"]:
        raise HTTPException(409, "模型中存在可复现的同级规则冲突，请先校验并修正条件或优先级")
    definition = model.model_dump(exclude_defaults=True)
    if not validate_only:
        prior = ontology_versions.origins_for(conn, kb, revision)
        origins = (ontology_versions.origins_for(conn, kb, restored) if restored is not None else
                   ontology_versions.lineage(current, model, prior, drafts, candidate))
    if not validate_only and (model != current or prior != origins):
        if revision:
            updated = conn.execute("""UPDATE ontology_models SET definition=?,revision=revision+1
                                      WHERE kb_id=? AND revision=?""", (encode(definition), kb, revision))
            if updated.rowcount != 1:
                raise HTTPException(409, "模型版本已变更")
        else:
            conn.execute("INSERT INTO ontology_models(kb_id,revision,definition) VALUES(?,1,?)",
                         (kb, encode(definition)))
        revision += 1
        ontology_versions.record(conn, kb, revision, current, model, actor["username"], origins, restored)
        action = f"恢复业务模型 v{restored}" if restored is not None else "发布业务模型"
        db.audit(conn, actor["username"], action, f"{kb}@{revision}", reason_code="ontology_model", source=audit_source)
    return dict(revision=revision, bindings=bindings, objects=len(model.objects), paths=len(model.paths),
                decisions=len(model.decisions), analysis=analysis)


def edges(kb, model):
    def edge(subject, predicate, target, *, proof=None, scalar=False):
        row = dict(subject=subject, predicate=predicate, target=target, object_type=model.objects[subject].type,
                   origin="inferred" if proof else "model", scalar=scalar,
                   id=sources.digest(encode([kb, "model", subject, predicate, target])))
        if proof:
            row["proof"] = proof
        return row

    for name, obj in model.objects.items():
        yield edge(name, "类型", obj.type, scalar=True)
        for field, value in obj.values.items():
            spec = model.types[obj.type][field]
            yield edge(name, field, display(value, spec), scalar=spec.kind != "ref")
        for label, chain in model.paths.items():
            if chain.start != obj.type:
                continue
            current, proof = name, []
            for step in chain.steps:
                target = model.objects[current].values.get(step)
                if target is None:
                    break
                proof.append(dict(subject=current, predicate=step, target=target))
                current = target
            else:
                yield edge(name, label, current, proof=proof)


def question(model, text):
    """Resolve a unique object and field in either order, consuming only neutral question words."""
    if not model.objects or not text:
        return None
    query = canonical(text).replace("->", "→")
    matches = set()
    for name, obj in model.objects.items():
        tokens = [canonical(n) for n in (name, *obj.aliases)]
        if not any(token in query for token in tokens):
            continue
        fields = {"类型": []}
        fields.update({k: v.aliases for k, v in model.types[obj.type].items()})
        fields.update({k: v.aliases for k, v in model.paths.items() if v.start == obj.type})
        for key, aliases in fields.items():
            for token in tokens:
                for label in (key, *aliases):
                    label = canonical(label)
                    for a, b in ((token, label), (label, token)):
                        left, found, tail = query.partition(a)
                        if not found or b not in tail:
                            continue
                        middle, _, right = tail.partition(b)
                        if all(not re.sub(r"请问|麻烦|帮我|查一下|查查|查询|看看|了解|想知道|告诉我|"
                                          r"是什么|多少|哪个|哪里|什么|哪家|哪些|是谁|一下|的|是|为|谁|呢|吗|[ ,。?：:→]",
                                          "", part) for part in (left, middle, right)):
                            matches.add((name, key))
    return next(iter(matches)) if len(matches) == 1 else None

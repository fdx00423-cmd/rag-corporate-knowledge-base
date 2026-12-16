"""Immutable, space-scoped model editions. Rollbacks go through the normal publication transaction."""
import json

from fastapi import HTTPException
from pydantic import Field

import access
from business_facts import canonical
from decision_engine import Strict
from gaps import timestamp
from ontology_store import encode


class Restore(Strict):
    kb_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1)
    target: int = Field(ge=1)
    confirm: bool = False


def _insert(conn, kb, revision, model, origins, actor, restored=None):
    conn.execute("""INSERT INTO ontology_versions
        (kb_id,revision,definition,origins,actor,created_at,restored_from) VALUES(?,?,?,?,?,?,?)""",
        (kb, revision, encode(model.model_dump(exclude_defaults=True)), encode(origins),
         actor, timestamp(), restored))


def origins_for(conn, kb, revision):
    row = conn.execute("SELECT origins FROM ontology_versions WHERE kb_id=? AND revision=?", (kb, revision)).fetchone()
    return json.loads(row["origins"]) if row else []


def lineage(previous, model, prior, drafts, candidate):
    """Refresh only identities and fields retained in the reviewed proposal."""
    lookup = {canonical(label): name for name, obj in model.objects.items() for label in [name, *obj.aliases]}

    def resolve(name, aliases):
        matches = {lookup[canonical(label)] for label in [name, *aliases] if canonical(label) in lookup}
        return next(iter(matches)) if len(matches) == 1 else None

    accepted = {resolve(name, obj.aliases): obj for name, obj in candidate.objects.items()} if candidate else {}
    updates = {}
    for draft in drafts:
        if draft["narrow"]:
            continue
        source = draft["sources"][0]
        objects = {}
        for name, raw in draft["definition"].get("objects", {}).items():
            key = resolve(name, raw.get("aliases", []))
            if key and key in accepted and accepted[key].type == raw["type"]:
                objects[key] = sorted(raw.get("values", {}).keys() & accepted[key].values.keys())
        if objects:
            updates[source["document_id"]] = dict(document_id=source["document_id"], version=source["version"],
                                                  filename=source["filename"], stamp=draft["stamp"], objects=objects)
    origins = []
    for origin in prior:
        update = updates.get(origin["document_id"])
        kept = {}
        for name, fields in origin["objects"].items():
            old, new = previous.objects.get(name), model.objects.get(name)
            if not old or not new or old.type != new.type:
                continue
            remaining = [k for k in fields if k in new.values and old.values.get(k) == new.values[k]]
            if update and name in update["objects"]:
                remaining = sorted(set(remaining) - set(update["objects"][name]))
                if not remaining:
                    continue
            if update and update["stamp"] == origin["stamp"]:
                update["objects"][name] = sorted(set(remaining) | set(update["objects"].get(name, [])))
            else:
                kept[name] = remaining
        if kept:
            origins.append(dict(origin, objects=kept))
    return sorted([*origins, *updates.values()], key=lambda item: (item["document_id"], item["stamp"]))


def record(conn, kb, revision, previous, model, username, origins, restored):
    prior = revision - 1
    if prior and not conn.execute("SELECT 1 FROM ontology_versions WHERE kb_id=? AND revision=?",
                                  (kb, prior)).fetchone():
        # Pre-upgrade models have no reconstructible document lineage.
        _insert(conn, kb, prior, previous, [], "升级前快照")
    _insert(conn, kb, revision, model, origins, username, restored)


def impacts(conn, kb, revision, domain, *, verify=False):
    """Document-level provenance is conservative. Include downstream objects, paths and candidate rules."""
    import ontology_drafts
    results = []
    for origin in origins_for(conn, kb, revision):
        allowed, args = access.predicate("admin")
        row = conn.execute(f"""SELECT d.version,d.status,d.source_indexed,d.classification,d.department,
                    k.visibility,k.department AS space_dept FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
                    WHERE d.id=? AND d.kb_id=? AND {allowed}""", (origin["document_id"], kb, *args)).fetchone()
        valid = bool(row and row["version"] == origin["version"] and row["status"] == "ready"
                     and row["source_indexed"] and (row["visibility"] == "admin" or
                     (row["classification"] == "shared" and (not row["department"] or
                      (row["visibility"] == "department" and row["department"] == row["space_dept"])))))
        if valid and verify:
            try:
                current = ontology_drafts.snapshot(conn, dict(origin, kb_id=kb))
                valid = current["stamp"] == origin["stamp"] and not current["narrow"]
            except ontology_drafts.ExtractionError:
                valid = False
        if valid:
            continue
        affected = set(origin["objects"])
        links = {name + "." + field for name, fields in origin["objects"].items() for field in fields}
        for _ in range(6):
            before = len(affected)
            for name, obj in domain.objects.items():
                for key, value in obj.values.items():
                    if domain.types[obj.type][key].kind == "ref" and value in affected:
                        affected.add(name)
                        links.add(name + "." + key)
            if before == len(affected):
                break
        types = {domain.objects[n].type for n in affected}
        rules = [name for name, table in domain.decisions.items()
                 if any(p.kind == "ref" and p.to in types for p in table.inputs.values())]
        paths = [name for name, path in domain.paths.items() if path.start in types]
        results.append(dict(filename=origin["filename"], version=origin["version"],
                            objects=sorted(affected), links=sorted(links), paths=sorted(paths), rules=sorted(rules)))
    return results


def listing(conn, kb, offset):
    rows = list(conn.execute("""SELECT revision,created_at,actor,restored_from FROM ontology_versions
                                WHERE kb_id=? ORDER BY revision DESC LIMIT 11 OFFSET ?""", (kb, offset)))
    return dict(items=[dict(r) for r in rows[:10]], more=len(rows) > 10)


def restore(conn, actor, scope, payload):
    import ontology_domains as domains
    kb = payload.kb_id
    revision, current = domains.load(conn, kb)
    if revision != payload.revision or payload.target >= revision:
        raise HTTPException(409, "版本已变化或未选择更早版本，请重新扫描")
    row = conn.execute("SELECT definition FROM ontology_versions WHERE kb_id=? AND revision=?",
                       (kb, payload.target)).fetchone()
    if not row:
        raise HTTPException(404, "此空间没有指定的历史版本")
    definition = json.loads(row["definition"])
    target = domains.parse(definition)
    if impacts(conn, kb, payload.target, target, verify=True):
        raise HTTPException(409, "历史对象的来源或权限已变化，请重新审核文档，不能直接恢复")
    if current == target:
        raise HTTPException(409, "当前模型与该版本内容相同")
    changes = {}
    for section in ("types", "objects", "paths", "decisions"):
        old, new = getattr(current, section), getattr(target, section)
        changes[section] = dict(added=sorted(new.keys()-old.keys()), removed=sorted(old.keys()-new.keys()),
                                changed=sorted(k for k in old.keys() & new.keys() if old[k] != new[k]))
    request = domains.Publication(kb_id=kb, revision=revision, definition=definition)
    result = domains.publish(conn, actor, scope, request, not payload.confirm, restored=payload.target)
    return dict(**result, changes=changes, target=payload.target)

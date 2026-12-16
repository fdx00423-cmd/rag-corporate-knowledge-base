"""Local rechecks of accepted work and live source dependencies. No LLM, task writes or vector access."""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os

from fastapi import HTTPException

import access
import business_decisions as decisions
import citations
import db
from gaps import timestamp
import ontology_domains as domains
from ontology_store import encode
import ontology_versions as versions
import sources

log = logging.getLogger(__name__)
LIMIT = 100


def fingerprint(conn, kb):
    scope = access.Scope("admin")
    visible, params = access.knowledge_predicate(scope)
    space = conn.execute(f"""SELECT k.visibility,k.department FROM knowledge_bases k
        WHERE k.id=? AND k.deleting=0 AND {visible}""", (kb, *params)).fetchone()
    if not space:
        raise HTTPException(404, "知识库不可用")
    allowed, args = access.predicate(scope)
    docs = conn.execute(f"""SELECT d.id,d.filename,d.version,d.content_digest,d.status,d.source_indexed,d.classification,
        d.department,d.chunk_count,d.policy_publication,{citations.PUBLICATION_FIELDS}
        FROM documents d {citations.PUBLICATION_JOINS} WHERE d.kb_id=? AND {allowed}
        ORDER BY d.id""", (kb, *args))
    tasks = conn.execute("""SELECT id,revision,state FROM ontology_tasks WHERE kb_id=?
                          ORDER BY updated_at DESC,id""", (kb,))
    leads = conn.execute("""SELECT DISTINCT department FROM users WHERE active=1 AND role='user'
                            AND department_admin=1 ORDER BY department""")
    model = conn.execute("SELECT revision FROM ontology_models WHERE kb_id=?", (kb,)).fetchone()
    day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    return sources.digest(encode([day, kb, list(space), model[0] if model else 0,
                                  [list(d) for d in docs], [list(t) for t in tasks], [l[0] for l in leads]]))


def _token(kb, task_id):
    return hmac.new(os.environ["JWT_SECRET"].encode(), encode(["replay", kb, task_id]).encode(),
                    hashlib.sha256).hexdigest()[:16]


def _replay(domain, rules, old, affected):
    is_table = old.get("kind") == "table"
    if rules is None or old["subject"] in affected:
        return "blocked", "规则目录或关联对象来源需要复核"
    matches = [r for r in rules if r["subject"] == old["subject"] and
               (r.get("kind") == "table" if is_table else r.get("bound") == old["bound"])]
    if len(matches) != 1 or matches[0]["blocked"]:
        return "blocked", "规则已撤下、存在歧义或执行依据失效"
    rule = matches[0]
    if is_table:
        for key in old["inputs"]:
            if key not in rule["fields"] or any(
                    rule["fields"][key].get(k) != old["fields"][key].get(k) for k in ("kind", "to", "unit")):
                return "blocked", "原输入字段、类型或单位发生变化"
        data = dict(inputs=old["inputs"])
    else:
        if old["unit"] != rule["unit"]:
            return "blocked", "限值单位已变化"
        data = dict(actual=old["actual"])
    request = decisions.Decision(kb_id=old["kb_id"], rule_id=rule["rule_id"], case_ref=old["case_ref"], **data)
    try:
        now = decisions.assess(domain, rules, request)
    except HTTPException:
        return "blocked", "原业务输入已不适用于当前规则"
    if now == old:
        return "same", now["outcome"]
    if now.get("status") in {"unknown", "conflict"}:
        return "blocked", now["outcome"]
    if now["breach"] != old["breach"] or now["department"] != old["department"]:
        return "changed", now["outcome"] + " · " + now["department"]
    return "basis", now["outcome"]


def _masked(plan):
    if plan.get("kind") != "table":
        return {"实际值": plan["actual"] + plan["unit"]}
    masked = {}
    for name, value in plan["inputs"].items():
        field = plan["fields"][name]
        if field["kind"] == "boolean":
            masked[name] = "是" if value else "否"
        elif field["kind"] in {"number", "integer"}:
            masked[name] = value + field.get("unit", "")
        else:
            masked[name] = "已隐藏"
    return masked


def inspect(conn, kb):
    revision, domain = domains.load(conn, kb)
    changes = versions.impacts(conn, kb, revision, domain, verify=True)
    affected = {name for item in changes for name in item["rules"]}
    invalid = [name for name, table in domain.decisions.items()
               if not domains.evidence(conn, kb, "admin", source=table.source)["items"]]
    affected.update(invalid)
    records = list(conn.execute("""SELECT id,snapshot,updated_at FROM ontology_tasks WHERE kb_id=? AND state='closed'
        ORDER BY updated_at DESC,id LIMIT ?""", (kb, LIMIT + 1)))
    items, counts = [], dict(same=0, changed=0, blocked=0, basis=0)
    try:
        rules = decisions.catalog(conn, kb, "admin", domain, impacts=changes) if records else []
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        rules = None
    for row in records[:LIMIT]:
        old = json.loads(row["snapshot"])
        state, outcome = _replay(domain, rules, old, affected)
        counts[state] += 1
        items.append(dict(key=_token(kb, row["id"]), subject=old["subject"], state=state, inputs=_masked(old),
                          original=old["outcome"], current=outcome, source_version=old["version"],
                          closed=row["updated_at"][:10]))
    open_count = 0
    if affected:
        for row in conn.execute("""SELECT snapshot FROM ontology_tasks WHERE kb_id=?
                                 AND state IN ('assigned','submitted','returned')""", (kb,)):
            if json.loads(row["snapshot"])["subject"] in affected:
                open_count += 1
    # Object names, relationships and filenames belong in the separately authorized governance view.
    return dict(revision=revision, counts=counts, items=items, more=len(records)>LIMIT, impacted_sources=len(changes),
                invalid=invalid, open_affected=open_count, checked_at=timestamp())


def refresh(kb, *, authorize=None, force=False):
    """Keep the write transaction short. Discard a replay if the source snapshot changed."""
    with db.connect() as conn:
        conn.execute("BEGIN")
        if authorize:
            authorize(conn)
        stamp = fingerprint(conn, kb)
        row = conn.execute("SELECT report FROM ontology_rechecks WHERE kb_id=? AND fingerprint=?",
                           (kb, stamp)).fetchone()
        if row and not force:
            return json.loads(row["report"])
        report = inspect(conn, kb)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if authorize:
            authorize(conn)
        if fingerprint(conn, kb) != stamp:
            raise HTTPException(409, "模型、资料或任务刚刚变化，请重新回放。")
        conn.execute("""INSERT INTO ontology_rechecks(kb_id,fingerprint,checked_at,report) VALUES(?,?,?,?)
                        ON CONFLICT(kb_id) DO UPDATE SET fingerprint=excluded.fingerprint,
                        checked_at=excluded.checked_at,report=excluded.report""",
                     (kb, stamp, report["checked_at"], encode(report)))
    return report


def worker(stop):
    while not stop.wait(30):
        try:
            with db.connect() as conn:
                spaces = [r[0] for r in conn.execute("""SELECT k.id FROM knowledge_bases k WHERE k.deleting=0 AND
                    (EXISTS (SELECT 1 FROM ontology_models m WHERE m.kb_id=k.id) OR
                     EXISTS (SELECT 1 FROM ontology_tasks t WHERE t.kb_id=k.id AND t.state='closed'))""")]
            for kb in spaces:
                if stop.is_set():
                    return
                try:
                    refresh(kb)
                except Exception as exc:
                    log.warning("Ontology recheck deferred (%s)", type(exc).__name__)
        except Exception as exc:
            log.warning("Cannot list ontology spaces (%s)", type(exc).__name__)

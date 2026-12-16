"""Persistent authorized extraction requests. Publication is a separate, explicit transaction."""
import json
import logging
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field

import access
import org_policy
import db
from decision_engine import Strict
from gaps import timestamp
import ontology_domains as domains
from ontology_extraction import ExtractionError, binding, generate, merge
from ontology_fusion import combine
from ontology_store import encode
import sources

log = logging.getLogger(__name__)


class Request(Strict):
    kb_id: str = Field(min_length=1, max_length=128)
    document_id: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1)


def enqueue(conn, kb, document_id, actor, *, version=None, scope="admin"):
    allowed, args = access.predicate(scope)
    doc = conn.execute(f"""SELECT d.version,d.status FROM documents d WHERE d.kb_id=? AND d.id=?
                        AND d.status<>'deleting' AND {allowed}""", (kb, document_id, *args)).fetchone()
    if not doc or (version is not None and doc["version"] != version):
        raise HTTPException(409, "文档已变更，请刷新后重试")
    old = conn.execute("SELECT id,state FROM ontology_drafts WHERE document_id=? AND version=?",
                       (document_id, doc["version"])).fetchone()
    if old and (version is None or old["state"] in {"queued", "running", "ready"}):
        return dict(old)
    if old:
        conn.execute("DELETE FROM ontology_drafts WHERE id=?", (old["id"],))
    key = uuid4().hex
    conn.execute("""INSERT INTO ontology_drafts
        (id,kb_id,document_id,version,actor_id,token_version,state,updated_at)
        VALUES(?,?,?,?,?,?,'queued',?)""",
        (key,kb,document_id,doc["version"],actor["id"],actor["token_version"],timestamp()))
    db.audit(conn, actor["username"], "请求文档建模", key, reason_code="ontology_extract")
    return dict(id=key, state="queued")


def listing(conn, kb, scope, offset):
    allowed, args = access.predicate(scope)
    rows = list(conn.execute(f"""SELECT j.id,j.state,j.document_id,j.version,j.updated_at,d.filename,
               CASE WHEN j.state='failed' THEN j.result ELSE NULL END AS error
        FROM ontology_drafts j JOIN documents d ON d.id=j.document_id AND d.kb_id=j.kb_id AND d.version=j.version
        WHERE j.kb_id=? AND d.status<>'deleting' AND {allowed}
        ORDER BY j.updated_at DESC,j.id LIMIT 21 OFFSET ?""", (kb,*args,offset)))
    return dict(items=[dict(r) for r in rows[:20]], more=len(rows)>20)


def snapshot(conn, job, *, processing=False):
    """Take a live, SQL-authorized snapshot in a short transaction, never across generation."""
    kb, doc = job["kb_id"], job["document_id"]
    scope = access.Scope("admin")
    if processing:
        user = org_policy.account(conn, job["actor_id"])
        if not user or not user["active"] or user["token_version"] != job["token_version"]:
            raise ExtractionError("申请人权限已变更，请由在职总管理员重新发起。")
        scope = access.Scope(user["role"], user["department"])
        try:
            org_policy.model_scope(conn, kb, scope)
        except HTTPException as exc:
            raise ExtractionError("申请人权限已变更，请重新发起。") from exc
    allowed, args = access.predicate(scope)
    row = conn.execute(f"""SELECT d.filename,d.classification,d.department,k.visibility,k.department AS space_dept,
                (SELECT COUNT(*) FROM document_chunks c WHERE c.document_id=d.id AND c.version=d.version) AS chunks
            FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
            WHERE d.id=? AND d.kb_id=? AND d.version=? AND k.deleting=0 AND d.status='ready'
            AND d.source_indexed=1 AND {allowed}""", (doc,kb,job["version"],*args)).fetchone()
    if not row or not row["chunks"]:
        raise ExtractionError("文档未就绪、已换版或不可读取，请检查索引。")
    if row["chunks"] > 120:
        raise ExtractionError("单份资料超过 120 个片段，请按章节拆分后建模。")
    items = []
    for start in range(0, row["chunks"], 30):
        page = domains.evidence(conn, kb, scope, document_id=doc, offset=start)
        items.extend(page["items"])
    if not items:
        raise ExtractionError("未找到可核验的完整段落，请检查版本、时效和原文分段。")
    narrow = row["visibility"] != "admin" and (
        row["classification"] == "restricted" or (row["department"] and (
            row["visibility"] != "department" or row["space_dept"] != row["department"])))
    stamp = sources.digest(encode([dict(row), items]))
    return dict(stamp=stamp, sources=items, skipped=row["chunks"]-len(items), narrow=bool(narrow))


def detail(conn, kb, key):
    job = conn.execute("SELECT * FROM ontology_drafts WHERE id=? AND kb_id=? AND state='ready'",
                       (key,kb)).fetchone()
    if not job:
        raise HTTPException(409, "草稿已处理或不可用，请刷新")
    result = json.loads(job["result"])
    try:
        live = snapshot(conn, job)
    except ExtractionError as exc:
        raise HTTPException(409, str(exc)) from None
    if result["stamp"] != live["stamp"]:
        raise HTTPException(409, "原文、索引或可见范围已改变，请丢弃草稿后重新提取")
    return {**result, **live}


def fusion(conn, kb, keys):
    """Only expose a preview. Every source is re-read in the approval transaction."""
    combined = domains.Domain()
    sources, notes, alignments, contributions = [], [], [], []
    narrow, skipped = False, 0
    for key in keys:
        data = detail(conn, kb, key)
        if len(keys) > 1 and data["narrow"]:
            raise HTTPException(409, "包含可见范围小于业务空间的文档，请单独审核")
        name = data["sources"][0]["filename"]
        proposal = domains.parse(data["definition"])
        combined, matched = combine(combined, proposal)
        alignments.extend(dict(filename=name, **entry) for entry in matched)
        contributions.append(dict(filename=name, objects=sorted(proposal.objects),
                                  decisions=sorted(proposal.decisions)))
        sources.extend(data["sources"])
        notes.extend(f"{name} · {note}" for note in data["notes"])
        narrow |= data["narrow"]
        skipped += data["skipped"]
    return dict(definition=combined.model_dump(exclude_defaults=True), sources=sources,
                notes=notes, narrow=narrow, skipped=skipped, alignments=alignments,
                contributions=contributions)


def approve(conn, actor, scope, payload, validate_only):
    kb = payload.kb_id
    keys = payload.draft_ids or [payload.draft_id]
    # Recheck every selection, even if the reviewer edited out its tables.
    records = [detail(conn, kb, key) for key in keys]
    _, original = domains.load(conn, kb)
    candidate = domains.parse(payload.definition)
    if any(d["narrow"] for d in records) and (len(keys) > 1 or candidate.types or candidate.objects or candidate.paths):
        raise HTTPException(409, "所选资料有可见范围小于业务空间的文档，不能公开对象与类型。请分别审核。")
    if not (candidate.types or candidate.objects or candidate.decisions):
        raise HTTPException(422, "草稿为空，请补充内容或丢弃草稿")
    bindings = [binding(r) for d in records for r in d["sources"]]
    if any(t.source.model_dump() not in bindings for t in candidate.decisions.values()):
        raise HTTPException(409, "决策表必须绑定本次抽取的原文")
    aligned = []
    if payload.draft_ids:
        merged, aligned = combine(original, candidate)
        definition = merged.model_dump(exclude_defaults=True)
    else:
        definition = merge(original.model_dump(exclude_defaults=True), candidate.model_dump(exclude_defaults=True))
    report = domains.publish(conn, actor, scope, payload.model_copy(update={"definition":definition}), validate_only,
                             drafts=records, candidate=candidate)
    report["alignments"] = aligned
    if not validate_only:
        for key in keys:
            changed = conn.execute("""UPDATE ontology_drafts SET state='approved',result=NULL,updated_at=?
                                   WHERE id=? AND kb_id=? AND state='ready'""", (timestamp(),key,kb))
            if changed.rowcount != 1:
                raise HTTPException(409, "草稿已处理，请刷新")
            db.audit(conn, actor["username"], "审核发布建模草稿", key, reason_code="ontology_approve")
    return report


def discard(conn, actor, kb, key):
    changed = conn.execute("""UPDATE ontology_drafts SET state='discarded',result=NULL,updated_at=?
        WHERE id=? AND kb_id=? AND state IN ('ready','failed','queued','running')""", (timestamp(),key,kb))
    if changed.rowcount != 1:
        raise HTTPException(409, "草稿已处理或不可用")
    db.audit(conn, actor["username"], "丢弃建模草稿", key, reason_code="ontology_discard")
    return {"id":key}


def run_one(stop=None):
    with db.connect() as conn:
        row = conn.execute("""SELECT j.* FROM ontology_drafts j
            JOIN documents d ON d.id=j.document_id AND d.kb_id=j.kb_id AND d.version=j.version
            WHERE j.state='queued' AND d.status IN ('ready','failed') ORDER BY j.updated_at,j.id LIMIT 1""").fetchone()
    if not row:
        return False
    key = row["id"]
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("""UPDATE ontology_drafts SET state='running',updated_at=?
                    WHERE id=? AND state='queued'""", (timestamp(),key)).rowcount:
            return True
    try:
        with db.connect() as conn:
            conn.execute("BEGIN")
            before = snapshot(conn, row, processing=True)
        def recheck():
            if stop is not None and stop.is_set():
                raise ExtractionError("服务停止，请重新提取。")
            with db.connect() as conn:
                conn.execute("BEGIN")
                active = conn.execute("SELECT 1 FROM ontology_drafts WHERE id=? AND state='running'",
                                      (key,)).fetchone()
                if not active or snapshot(conn, row, processing=True)["stamp"] != before["stamp"]:
                    raise ExtractionError("草稿已取消或依据已改变。")

        result = generate(before["sources"], before_next=recheck)
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            after = snapshot(conn, row, processing=True)
            if after["stamp"] != before["stamp"]:
                raise ExtractionError("抽取期间依据已改变，请重试。")
            conn.execute("""UPDATE ontology_drafts SET state='ready',result=?,updated_at=?
                    WHERE id=? AND state='running'""",
                    (encode(dict(result,stamp=after["stamp"])),timestamp(),key))
    except Exception as exc:
        log.warning("Ontology draft %s failed (%s)", key, type(exc).__name__)
        error = str(exc) if isinstance(exc, ExtractionError) else "生成失败，请稍后重试。"
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""UPDATE ontology_drafts SET state='failed',result=?,updated_at=?
                WHERE id=? AND state='running'""", (error,timestamp(),key))
    return True


def worker(stop):
    while not stop.is_set():
        try:
            if run_one(stop):
                continue
        except Exception as exc:
            log.warning("Ontology queue unavailable (%s)", type(exc).__name__)
        stop.wait(2)

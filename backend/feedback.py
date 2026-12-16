import hashlib
import json
import os
from uuid import uuid4

from fastapi import HTTPException

import confidence
import citations
import access
import gaps
import sources

CAUSES = {
    "retrieval_miss": "检索没召到", "rerank_miss": "召到没排上", "generation_error": "生成错",
    "knowledge_missing": "知识缺失", "citation_error": "引用错误", "question_unclear": "提问不明确",
}
CITATION_ERRORS = {"unknown_reference", "chunk_missing", "content_mismatch", "forbidden", "version_unavailable"}


def enabled():
    return os.getenv("KB_FEEDBACK_ENABLED", "true").strip().lower() not in {"false", "0"}


def recall_limit():
    value = int(os.getenv("KB_FEEDBACK_RECALL_LIMIT", "12"))
    if not 5 <= value <= 30:
        raise ValueError("KB_FEEDBACK_RECALL_LIMIT 须为 5 到 30")
    return value


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def metrics(connection):
    row = connection.execute("""
        SELECT COUNT(*) AS answers, COUNT(DISTINCT c.user_id) AS users,
               COUNT(DISTINCT CASE WHEN f.reaction IN ('up','down') THEN c.user_id END) AS voting_users,
               COUNT(DISTINCT CASE WHEN f.reaction='up' OR EXISTS (
                   SELECT 1 FROM feedback_revisions r
                   WHERE r.conversation_id=c.id AND r.answer_message_id=a.id AND r.user_id=c.user_id
                     AND r.kind='reaction' AND r.payload ->> '$.reaction' = 'up'
               ) THEN c.user_id END) AS helped_users,
               COUNT(CASE WHEN f.reaction='up' THEN 1 END) AS up,
               COUNT(CASE WHEN f.reaction='down' THEN 1 END) AS down
        FROM messages a JOIN conversations c ON c.id=a.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        LEFT JOIN answer_feedback f ON f.conversation_id=c.id AND f.answer_message_id=a.id AND f.user_id=c.user_id
        WHERE a.role='assistant' AND a.status='done' AND COALESCE(a.citation_status,'')<>'conversational'
    """).fetchone()
    result = dict(row)
    votes = result["up"] + result["down"]
    result["positive_rate"] = result["up"] / votes if votes else None
    return result


def ensure_case(connection, conversation_id, message_id):
    connection.execute("""
        INSERT INTO badcases(id,conversation_id,answer_message_id) VALUES(?,?,?)
        ON CONFLICT(conversation_id,answer_message_id) DO NOTHING
    """, (uuid4().hex, conversation_id, message_id))


def migrate(connection):
    legacy = connection.execute("""
        SELECT f.* FROM answer_feedback f WHERE f.reaction='down'
        AND NOT EXISTS (SELECT 1 FROM feedback_revisions r WHERE r.conversation_id=f.conversation_id
            AND r.answer_message_id=f.answer_message_id AND r.kind='reaction')
    """).fetchall()
    for row in legacy:
        connection.execute("""
            INSERT INTO feedback_revisions(conversation_id,answer_message_id,user_id,kind,version,payload,created_at)
            VALUES(?,?,?,'reaction',1,?,?)
        """, (row["conversation_id"], row["answer_message_id"], row["user_id"],
              dumps({"reaction": "down"}), row["created_at"]))
        ensure_case(connection, row["conversation_id"], row["answer_message_id"])


def latest_revision(connection, conversation_id, message_id, kind):
    return connection.execute("""
        SELECT * FROM feedback_revisions WHERE conversation_id=? AND answer_message_id=? AND kind=?
        ORDER BY version DESC LIMIT 1
    """, (conversation_id, message_id, kind)).fetchone()


def add_revision(connection, conversation_id, message_id, user_id, kind, payload):
    prior = latest_revision(connection, conversation_id, message_id, kind)
    encoded = dumps(payload)
    if prior is not None and prior["payload"] == encoded:
        return prior["id"]
    version = prior["version"] + 1 if prior else 1
    result = connection.execute("""
        INSERT INTO feedback_revisions(conversation_id,answer_message_id,user_id,kind,version,payload)
        VALUES(?,?,?,?,?,?)
    """, (conversation_id, message_id, user_id, kind, version, encoded))
    return result.lastrowid


def set_reaction(connection, conversation_id, message_id, user_id, reaction):
    key = conversation_id, message_id
    current = connection.execute("""
        SELECT reaction FROM answer_feedback WHERE conversation_id=? AND answer_message_id=?
    """, key).fetchone()
    if (current["reaction"] if current else "none") == reaction:
        return
    if reaction == "none":
        connection.execute("DELETE FROM answer_feedback WHERE conversation_id=? AND answer_message_id=?", key)
    else:
        connection.execute("""
            INSERT INTO answer_feedback(conversation_id,answer_message_id,user_id,reaction) VALUES(?,?,?,?)
            ON CONFLICT(conversation_id,answer_message_id) DO UPDATE SET reaction=excluded.reaction,
              created_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        """, (*key, user_id, reaction))
    if enabled():
        add_revision(connection, *key, user_id, "reaction", {"reaction": reaction})
        if reaction == "down":
            ensure_case(connection, *key)


def correction_references(connection, kb_id, role, references):
    output = []
    for index, ref in enumerate(references, 1):
        row = citations.chunk(connection, ref["chunk_id"])
        if (row is None or not citations.usable(row) or not citations.allowed(row, kb_id, role)
                or row["document_id"] != ref["document_id"] or row["version"] != ref["version"]):
            raise HTTPException(422, "纠错引用不存在、已失效或不可访问")
        if "classification" in ref and ref["classification"] != row["classification"]:
            raise HTTPException(422, "纠错引用的密级已变化")
        locator = json.loads(row["locator"])
        if citations.context(connection, row, locator, row["excerpt"]) is None:
            raise HTTPException(422, "纠错引用与原文不一致")
        # Persist canonical source identities. Preview reads live and rechecks access.
        output.append({key: value for key, value in sources.public_citation(row, index).items()
                       if key not in {"excerpt", "source_url"}})
    return output


def search_sources(connection, kb_id, role, query, limit):
    marker = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    key = citations.ticket_question_key(query)
    title_marker = "%" + key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    permitted, params = access.predicate(role)
    rows = connection.execute(citations.CHUNK_SELECT + f"""
        LEFT JOIN (
            SELECT kb_id,document_id,MAX(reviewed_at) AS reviewed_at,
                   MAX(CASE WHEN question IN (?,?) THEN 1 ELSE 0 END) AS exact_match
            FROM ({citations.PUBLISHED_TICKETS}) tickets
            WHERE kb_id=? AND question LIKE ? ESCAPE '\\'
            GROUP BY kb_id,document_id
        ) published ON published.kb_id=d.kb_id AND published.document_id=d.id
        WHERE d.kb_id=? AND d.status='ready' AND d.source_indexed=1 AND c.version=d.version
        AND {permitted}
        AND (d.filename LIKE ? ESCAPE '\\' OR c.excerpt LIKE ? ESCAPE '\\'
             OR published.document_id IS NOT NULL)
        ORDER BY COALESCE(published.exact_match,0) DESC,published.reviewed_at DESC,d.filename,c.rowid LIMIT ?
    """, (key, key + "?", kb_id, title_marker, kb_id, *params, marker, marker, limit))
    return [sources.public_citation(row, 1) for row in rows]


def suggestion(trace, references, checks, stage_two, evidence_available):
    if any(item.get("number") is not None and item.get("reason") in CITATION_ERRORS for item in checks):
        return {"cause": "citation_error", "basis": "阶段 1 拒绝了模型使用的引用。"}
    if "ambiguous_query" in stage_two and not references:
        return {"cause": "question_unclear", "basis": "问题缺少主体或必要条件，请复核是否应先追问。"}
    if not trace or not trace.get("retrieved") or not references:
        return {"cause": None, "basis": "缺少原始检索轨迹或已选定的正确证据，请核对知识库覆盖。"}
    ids = {ref["chunk_id"] for ref in references}
    if any(item["chunk_id"] in ids and item.get("in_model") for item in trace["recalled"]):
        if ids.issubset({item["chunk_id"] for item in trace["recalled"] if item.get("in_model")}):
            return {"cause": "generation_error", "basis": "所选正确证据均进入模型输入，请复核答案遗漏或错误。"}
        return {"cause": None, "basis": "所选证据经过不同环节，需复核主要原因。"}
    hits = [item for item in trace["recalled"] if item["chunk_id"] in ids]
    if hits:
        if len(hits) == len(ids) and all(item.get("rerank_rank") and not item.get("filter") for item in hits):
            return {"cause": "rerank_miss", "basis": "所选证据已召回并完成重排，但均未进入模型。"}
        return {"cause": None, "basis": "正确证据在距离或其他筛选环节被过滤，需复核。"}
    if evidence_available:
        return {"cause": "retrieval_miss", "basis": "所选证据在当时的可检索范围内，原始召回未命中。"}
    if "missing_evidence" in stage_two:
        return {"cause": None, "basis": "阶段 2 未找到有效证据，需人工核实历史知识覆盖。"}
    return {"cause": None, "basis": "无法确认所选证据在原回答时已可检索。"}


def case_details(connection, row):
    key = row["conversation_id"], row["answer_message_id"]
    revision = latest_revision(connection, *key, "correction")
    correction = None if revision is None else {"id": revision["id"], "version": revision["version"],
                                                 **json.loads(revision["payload"])}
    trace_row = connection.execute("""
        SELECT trace FROM retrieval_traces WHERE conversation_id=? AND answer_message_id=?
    """, key).fetchone()
    trace = json.loads(trace_row["trace"]) if trace_row else None
    checks = [dict(item) for item in connection.execute("""
        SELECT number,chunk_id,result,reason FROM citation_checks WHERE conversation_id=? AND message_id=? ORDER BY id
    """, key)]
    event = connection.execute("""
        SELECT level,score,signals,reason_codes FROM confidence_events WHERE conversation_id=? AND message_id=?
    """, key).fetchone()
    stage_two = dict(event) if event else {}
    if stage_two:
        stage_two["signals"] = json.loads(stage_two["signals"] or "{}")
        stage_two["reason_codes"] = json.loads(stage_two["reason_codes"])
    refs = json.loads(row["review_refs"]) if row["review_refs"] is not None else correction["citations"] if correction else []
    historical = bool(trace and trace.get("captured_at") and refs)
    for ref in refs:
        chunk = citations.chunk(connection, ref["chunk_id"])
        historical = historical and bool(
            chunk and citations.usable(chunk) and chunk["indexed_at"]
            and chunk["indexed_at"] <= trace["captured_at"]
            and citations.allowed(chunk, row["kb_id"], access.Scope(trace["role"], trace.get("department")))
            and trace["scope"].get(chunk["document_id"]) == ref["version"] == chunk["version"]
        )
    return {
        "correction": correction, "review_refs": refs, "trace": ({key: value for key, value in trace.items() if key != "scope"} if trace else None),
        "citation_checks": checks, "confidence": stage_two or None,
        "suggestion": suggestion(trace, refs, checks, stage_two.get("reason_codes", []), historical),
    }


CASE_SELECT = """
    SELECT b.*,c.kb_id,u.role AS owner_role,u.department AS owner_department,u.active AS owner_active,u.username,
           q.content AS question,m.content AS original_answer,m.role,m.status AS answer_status,m.citations,m.citation_status
    FROM badcases b JOIN conversations c ON c.id=b.conversation_id
    JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
    JOIN users u ON u.id=c.user_id JOIN messages m ON m.id=b.answer_message_id
    LEFT JOIN confidence_events e ON e.conversation_id=b.conversation_id AND e.message_id=b.answer_message_id
    LEFT JOIN messages q ON q.conversation_id=b.conversation_id AND q.role='user' AND q.id=COALESCE(e.question_message_id,(
        SELECT p.id FROM messages p WHERE p.conversation_id=b.conversation_id AND p.role='user'
        AND p.id<m.id ORDER BY p.id DESC LIMIT 1
    ))
"""


def find_case(connection, case_id):
    row = connection.execute(CASE_SELECT + " WHERE b.id=?", (case_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Badcase 不存在")
    result = dict(row)
    result["owner_role"] = access.Scope(row["owner_role"], row["owner_department"])
    return result


def case_summary(row):
    fields = ("id", "conversation_id", "answer_message_id", "status", "updated_at", "updated_by", "username")
    return {**{key: row[key] for key in fields}, "tags": json.loads(row["tags"]),
            "cause": row["cause"] if row["status"] in ("attributed", "in_evaluation") else None,
            "question": gaps.redact(row["question"] or "")}


def require_sample_scope(connection, kb, scope, active):
    if not active:
        raise HTTPException(409, "原提问账号已停用")
    permitted, params = access.knowledge_predicate(scope, "")
    if not connection.execute(f"SELECT id FROM knowledge_bases WHERE id=? AND deleting=0 AND {permitted}",
                              (kb, *params)).fetchone():
        raise HTTPException(409, "原提问人已无权访问该知识库")


def evaluation_references(connection, kb, scope, question, refs):
    from closure import clause_query, clause_visible

    try:
        canonical = correction_references(connection, kb, scope, refs)
    except HTTPException:
        permitted, params = access.predicate(scope)
        for ref in refs:
            doc = connection.execute(f"SELECT d.version FROM documents d WHERE d.id=? AND d.kb_id=? AND {permitted}",
                                     (ref["document_id"], kb, *params)).fetchone()
            if doc and doc["version"] != ref["version"]:
                raise HTTPException(409, f"引用文件已从版本 {ref['version']} 更新到版本 {doc['version']}") from None
        raise
    query, params = clause_query(scope)
    validity = {}
    policy = confidence.Settings.from_env(question).publication_policy
    for ref in canonical:
        row = connection.execute(query + " AND c.chunk_id=?", (kb, *params, ref["chunk_id"])).fetchone()
        if not row or not clause_visible(connection, row, policy, (kb, scope), validity):
            raise HTTPException(409, "所引制度已失效或已有适用的新版本")
    return canonical


def review_sample(connection, case, actor, expected_action, question, expected_answer, correction_version):
    correction = latest_revision(connection, case["conversation_id"], case["answer_message_id"], "correction")
    if correction_version != (correction["version"] if correction else None):
        raise HTTPException(409, "纠错版本已变化，请重新查看后审核")
    payload = json.loads(correction["payload"]) if correction else {}
    refs = []
    if expected_action == "answer":
        refs = json.loads(case["review_refs"]) if case["review_refs"] is not None else payload.get("citations", [])
    if expected_action == "answer" and (not expected_answer or not refs):
        raise HTTPException(422, "答案型样本需要期望答案和已核验的引用")
    if expected_action != "answer":
        expected_answer = ""
    require_sample_scope(connection, case["kb_id"], case["owner_role"], case["owner_active"])
    canonical = evaluation_references(connection, case["kb_id"], case["owner_role"], question, refs)
    snapshot = {"question": question, "expected_action": expected_action, "expected_answer": expected_answer,
                "citations": canonical, "cause": case["cause"]}
    fingerprint = hashlib.sha256(dumps([correction["id"] if correction else None, snapshot]).encode()).hexdigest()
    existing = connection.execute("""
        SELECT id,version FROM evaluation_samples WHERE badcase_id=? AND fingerprint=?
    """, (case["id"], fingerprint)).fetchone()
    if existing and case["status"] == "in_evaluation":
        return dict(existing)
    if case["status"] != "attributed" or not case["cause"] or not case["owner_active"]:
        raise HTTPException(409, "请先确认归因，并核对提问账号状态")
    latest_version = connection.execute("SELECT coalesce(max(version),0) FROM evaluation_samples WHERE badcase_id=?",
                                        (case["id"],)).fetchone()[0]
    if existing:
        if existing["version"] != latest_version:
            raise HTTPException(409, "该样本版本已被替代，请核对最新评估样本")
        sample = dict(existing)
    else:
        sample = {"id": uuid4().hex, "version": latest_version + 1}
        connection.execute("""
            INSERT INTO evaluation_samples(id,badcase_id,version,fingerprint,correction_id,question,expected_action,
                                           expected_answer,citations,cause,reviewed_by,initial_state,initial_due)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',0)
        """, (sample["id"], case["id"], sample["version"], fingerprint, correction["id"] if correction else None,
              question, expected_action, expected_answer, dumps(canonical), case["cause"], actor))
        if latest_version:
            from evaluation_remediation import retire_superseded
            retire_superseded(connection, case["id"])
    connection.execute("""
        UPDATE badcases SET status='in_evaluation',updated_by=?,updated_at=? WHERE id=?
    """, (actor, gaps.timestamp(), case["id"]))
    return sample


LATEST_CORRECTION = """(SELECT rev.id FROM feedback_revisions rev
    WHERE rev.conversation_id=b.conversation_id AND rev.answer_message_id=b.answer_message_id
    AND rev.kind='correction' ORDER BY rev.version DESC LIMIT 1)"""


def sample_for_run(connection, sample_id):
    sample = connection.execute(f"""
        SELECT s.*,c.kb_id,c.user_id AS owner_id,{access.ACCOUNT_ROLE_SQL} AS owner_role,
               u.department,u.token_version,u.active,{LATEST_CORRECTION} AS latest_correction,
               (SELECT MAX(newer.version) FROM evaluation_samples newer WHERE newer.badcase_id=s.badcase_id) AS newest
        FROM evaluation_samples s JOIN badcases b ON b.id=s.badcase_id
        JOIN conversations c ON c.id=b.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        JOIN users u ON u.id=c.user_id WHERE s.id=?
    """, (sample_id,)).fetchone()
    if sample is None:
        raise HTTPException(404, "评估样本不存在")
    if not sample["active"] or sample["version"] != sample["newest"]:
        raise HTTPException(409, "该样本的版本或账号已失效，请复核后再运行")
    if sample["correction_id"] != sample["latest_correction"]:
        raise HTTPException(409, "员工已更新纠错，请重新复核原案例")
    scope = access.Scope(sample["owner_role"], sample["department"])
    try:
        expected = evaluation_references(connection, sample["kb_id"], scope, sample["question"], json.loads(sample["citations"]))
    except HTTPException:
        raise HTTPException(409, "样本引用已经失效，请重新核对评估证据") from None
    return sample, {"id": sample["owner_id"], "token_version": sample["token_version"]}, expected


def evaluation_rows(connection, limit, offset, sample_id=None):
    records = connection.execute(f"""
        SELECT {LATEST_CORRECTION} AS latest_correction,s.*,c.kb_id,b.status AS case_status,u.role AS owner_role,u.department AS owner_department,u.active AS owner_active,
            COALESCE(f.attempts,0) AS retry_count, json_extract(r.result,'$.failure_reasons') AS initial_failures, t.stage AS remediation_stage,
            (SELECT max(newer.version) FROM evaluation_samples newer WHERE newer.badcase_id=s.badcase_id) AS newest
        FROM evaluation_samples s JOIN badcases b ON b.id=s.badcase_id
        JOIN conversations c ON c.id=b.conversation_id JOIN knowledge_bases k ON k.id=c.kb_id AND k.deleting=0
        JOIN users u ON u.id=c.user_id
        LEFT JOIN evaluation_results r ON r.run_id=s.initial_run_id AND r.sample_id=s.id
        LEFT JOIN evaluation_remediations t ON t.sample_id=s.id
        LEFT JOIN evaluation_initial_failures f ON f.sample_id=s.id
        WHERE (? IS NULL OR s.id=?)
        ORDER BY s.rowid DESC LIMIT ? OFFSET ?
    """, (sample_id, sample_id, limit + 1, offset)).fetchall()
    items = []
    for record in records[:limit]:
        item = {key: record[key] for key in ("id", "badcase_id", "version", "question", "expected_action",
                                            "expected_answer", "cause", "reviewed_by", "created_at")}
        scope = access.Scope(record["owner_role"], record["owner_department"])
        item.update(initial_state=record["initial_state"], initial_run_id=record["initial_run_id"],
                    initial_failures=json.loads(record["initial_failures"]) if record["initial_failures"] else None,
                    initial_retry_count=record["retry_count"], initial_due=record["initial_due"],
                    remediation_stage=record["remediation_stage"])
        item["can_revise"] = False
        try:
            require_sample_scope(connection, record["kb_id"], scope, record["owner_active"])
            item["can_revise"] = record["case_status"] == "in_evaluation" and item["version"] == record["newest"]
            item["citations"] = evaluation_references(connection, record["kb_id"], scope, record["question"],
                                                      json.loads(record["citations"]))
        except HTTPException as error:
            item.update(status="needs_review", review_reason=error.detail, question="", expected_answer="", citations=[])
        else:
            item["status"] = "active"
        if item["version"] != record["newest"]:
            item["status"] = "superseded"
        elif record["correction_id"] != record["latest_correction"]:
            reason = "员工已更新纠错，请重新复核原案例"
            if item.get("review_reason"):
                reason += "。"+item["review_reason"]
            item.update(status="needs_review", review_reason=reason, correction_changed=True, can_revise=False)
        items.append(item)
    return {"items": items, "has_more": len(records) > limit}


def edition_changes(conn, kb, role, question, refs):
    permitted, params = access.predicate(role)
    policy = confidence.Settings.from_env(question).publication_policy
    changes = {}
    for ref in refs:
        doc_id = ref["document_id"]
        doc = conn.execute(f"""SELECT d.filename,d.version FROM documents d
            WHERE d.id=? AND d.kb_id=? AND {permitted}""", (doc_id, kb, *params)).fetchone()
        if not doc:
            continue
        if ref["version"] != doc["version"]:
            changes[doc_id] = f"{doc['filename']} · 版本 {ref['version']} → {doc['version']}"
        elif policy and citations.temporal_proof(conn, doc_id, policy, {}, (kb, role))["blocked"]:
            changes[doc_id] = f"{doc['filename']} · 原版本已不适用"
    return changes


def edition_impacts(conn, *, tracked=False):
    join = "JOIN" if tracked else "LEFT JOIN"
    rows = conn.execute(f"""
        SELECT s.id,s.badcase_id,s.version,s.question,s.citations,c.kb_id,u.role,u.department,
               s.correction_id,{LATEST_CORRECTION} AS latest_correction,reviewer.username AS reviewer,
               task.started_at,task.signature
        FROM evaluation_samples s JOIN badcases b ON b.id=s.badcase_id
        JOIN conversations c ON c.id=b.conversation_id JOIN users u ON u.id=c.user_id
        LEFT JOIN users reviewer ON reviewer.username=s.reviewed_by AND reviewer.active=1 AND reviewer.role='admin'
        {join} evaluation_edition_tasks task ON task.sample_id=s.id
        WHERE b.status='in_evaluation' AND u.active=1 AND s.expected_action='answer'
          AND NOT EXISTS (SELECT 1 FROM evaluation_samples n WHERE n.badcase_id=s.badcase_id AND n.version>s.version)
        ORDER BY s.rowid DESC
    """)
    for row in rows:
        if row["correction_id"] != row["latest_correction"]:
            continue
        role = access.Scope(row["role"], row["department"])
        try:
            require_sample_scope(conn, row["kb_id"], role, True)
        except HTTPException:
            continue
        refs = json.loads(row["citations"])
        changes = edition_changes(conn, row["kb_id"], role, row["question"], refs)
        if changes:
            yield row, role, refs, changes


def sync_edition_tasks(conn, now):
    remaining = {row["sample_id"] for row in conn.execute("SELECT sample_id FROM evaluation_edition_tasks")}
    for row, _, _, changes in edition_impacts(conn):
        remaining.discard(row["id"])
        signature = hashlib.sha256(dumps(changes).encode()).hexdigest()
        if row["signature"] is None:
            conn.execute("INSERT INTO evaluation_edition_tasks(sample_id,signature,started_at) VALUES(?,?,?)",
                         (row["id"], signature, now))
        elif row["signature"] != signature:
            conn.execute("UPDATE evaluation_edition_tasks SET signature=?,started_at=? WHERE sample_id=?",
                         (signature, now, row["id"]))
    for sample_id in remaining:
        conn.execute("DELETE FROM evaluation_edition_tasks WHERE sample_id=?", (sample_id,))

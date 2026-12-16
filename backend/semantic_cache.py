import hashlib
import hmac
import json
import math
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

import citations
import confidence
import sources
import rag_features
import retrieval_dedup
import snapshot_cache

CACHE_VERSION = "semantic-v3-coordinated-fields"
CRITICAL = re.compile(
    r"(?:[0-9]+(?:[.,][0-9]+)*\s*%?)|工作日|自然日|小时|分钟|年度|生产环境|测试环境|"
    r"预发布|开发环境|禁止|不可|不能|不可以|不允许|无需|尚未|没有|至少|至多|超过|以内|以外|"
    r"之前|之后|以前|以后|\b(?:not|never|without|except|before|after)\b|"
    r"[A-Za-z][A-Za-z0-9_-]*(?:[./-][A-Za-z0-9_-]+)+", re.I,
)
INTENTS = {
    "duration": re.compile(r"多久|几天|多长时间|时限|何时|截止|\bhow long\b|\bwhen\b", re.I),
    "quantity": re.compile(r"多少|几[个份项条人]|\bhow (?:many|much)\b", re.I),
    "process": re.compile(r"如何|怎么|步骤|流程|\bhow (?:do|can|to)\b", re.I),
    "materials": re.compile(r"哪些材料|需要什么|准备哪些|所需材料|\brequirements?\b", re.I),
    "permission": re.compile(r"能否|是否|可不可以|可以吗|\b(?:can|may|is it)\b", re.I),
}
IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[._/-][A-Za-z0-9]+)*")
CJK = re.compile(r"[\u3400-\u9fff]")
MAX_ENTRIES = 120


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    similarity: float = 0.94
    ttl: int = 1800

    def __post_init__(self):
        if not 0.80 <= self.similarity <= 1 or not 1 <= self.ttl <= 86400:
            raise ValueError("语义缓存阈值须在 0.80 到 1 之间，TTL 须在 1 到 86400 秒之间")

    @classmethod
    def from_env(cls):
        flag = os.getenv("KB_CACHE_ENABLED", "true").strip().lower()
        if flag not in {"true", "false", "1", "0"}:
            raise ValueError("KB_CACHE_ENABLED 须为 true 或 false")
        return cls(flag in {"true", "1"}, float(os.getenv("KB_CACHE_SIMILARITY", "0.94")),
                   int(os.getenv("KB_CACHE_TTL_SECONDS", "1800")))


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def private_digest(value):
    return hmac.new(os.environ["JWT_SECRET"].encode(), value.encode(), hashlib.sha256).hexdigest()


_knowledge_revisions = snapshot_cache.BoundedCache(128)


def knowledge_revision(connection, kb_id):
    return _knowledge_revisions.get(snapshot_cache.revision(connection, kb_id),
                                    lambda: _read_knowledge_revision(connection, kb_id))


def _read_knowledge_revision(connection, kb_id):
    documents = connection.execute("""
        SELECT d.id,d.filename,d.version,d.status,d.source_indexed,d.index_generation,d.classification,d.department,d.source_url,
               (SELECT max(c.indexed_at) FROM document_chunks c WHERE c.document_id=d.id) AS indexed_at
        FROM documents d WHERE d.kb_id=? ORDER BY d.id
    """, (kb_id,)).fetchall()
    return digest([tuple(row) for row in documents])


def namespace(connection, kb_id, user, role, confidence_settings, prompt, recall_limit, model_revision):
    library = connection.execute("SELECT visibility,department FROM knowledge_bases WHERE id=?", (kb_id,)).fetchone()
    model = {
        key: os.getenv(key, default) for key, default in {
            "CHAT_MODEL": "gpt-4.1-mini", "EMBED_MODEL": "text-embedding-3-small",
            "MODEL_BASE_URL": "", "CHAT_BASE_URL": "", "EMBED_BASE_URL": "",
            "CHAT_REASONING_EFFORT": "", "RAG_MAX_DISTANCE": "0.75",
        }.items()
    }
    account = connection.execute("SELECT username,password_hash,department FROM users WHERE id=?", (user["id"],)).fetchone()
    return digest({
        "cache_version": CACHE_VERSION, "tenant": "local",
        "scope": [user["id"], role, user["token_version"], account["username"], account["password_hash"], account["department"]],
        "kb": kb_id, "library_scope": tuple(library) if library else None,
        "knowledge_revision": knowledge_revision(connection, kb_id),
        "model": model, "model_revision": model_revision, "prompt": prompt, "recall_limit": recall_limit,
        "confidence_version": confidence_settings.rule_version, "confidence": confidence_settings.snapshot(),
        "evidence_flags": rag_features.evidence_flags(),
        **({"ontology_recall": "business-hybrid-v3.1"} if rag_features.boolean("KB_ONTOLOGY_RECALL", True) else {}),
        # False keeps the 3be2063 namespace byte-for-byte; true is explicit and
        # disjoint, including its policy version through Settings.rule_version.
        **({'KB_SUBJECT_BINDING_ENABLED': True} if confidence_settings.subject_binding_enabled else {}),
        **({'semantic_rerank': confidence.semantic_rerank.VERSION} if confidence.semantic_rerank.enabled() else {}),
        **({"retrieval_dedup": retrieval_dedup.VERSION} if retrieval_dedup.enabled() else {}),
    })


def model_revision():
    revisions = {"configured": os.getenv("KB_CACHE_MODEL_REVISION", "1")}
    catalogs = {}
    for kind, default in (("CHAT", "gpt-4.1-mini"), ("EMBED", "text-embedding-3-small")):
        endpoint = os.getenv(f"{kind}_BASE_URL") or os.getenv("MODEL_BASE_URL", "")
        url = urlsplit(endpoint)
        if url.hostname not in {"127.0.0.1", "localhost", "::1"} or url.port != 11434:
            continue
        base = f"{url.scheme}://{url.netloc}"
        try:
            if base not in catalogs:
                with httpx.Client(timeout=2, trust_env=False) as client:
                    response = client.get(base + "/api/tags")
                    response.raise_for_status()
                    catalogs[base] = {item["name"]: item["digest"] for item in response.json()["models"]}
            name = os.getenv(f"{kind}_MODEL", default)
            entry = catalogs[base].get(name) or catalogs[base].get(name + ":latest")
            if not entry:
                return None
            revisions[kind] = entry
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None
    return revisions


def query_key(question, vector):
    normalized = " ".join(confidence.normalize(question).split())
    norm = math.sqrt(sum(value * value for value in vector))
    if not norm or not math.isfinite(norm):
        return None
    unit = [value / norm for value in vector]
    guard = {
        "critical": sorted(private_digest(re.sub(r"\s+", "", match.group())) for match in CRITICAL.finditer(normalized)),
        "intents": [key for key, pattern in INTENTS.items() if pattern.search(normalized)],
        "identifiers": [
            private_digest(term) for term in IDENTIFIER.findall(unicodedata.normalize("NFKC", question))
            if not term.isalpha() or not term.islower()
        ],
        "terms": sorted(private_digest(term) for term in confidence.terms(normalized, question=True)),
        "slots": len(confidence.requested_slots(question)),
    }
    return {
        "query": private_digest(question), "semantic": digest([round(value, 6) for value in unit]),
        "guard": guard, "vector": unit,
    }


def matching_guard(a, b):
    if any(a[key] != b[key] for key in ("critical", "intents", "slots", "identifiers")):
        return False
    left, right = set(a["terms"]), set(b["terms"])
    return bool(left and right) and len(left & right) / max(len(left), len(right)) >= 0.65


def cosine(a, b):
    return sum(left * right for left, right in zip(a, b)) if len(a) == len(b) else -1


def validate_snapshot(connection, kb_id, role, payload, confidence_settings=None):
    if payload["assessment"]["level"] not in {"high", "medium"} or not payload["citations"]:
        return None
    refs = []
    for saved in payload["citations"]:
        current = citations.current_snapshot(connection, saved, kb_id, role)
        if current is None or current["classification"] != saved["classification"]:
            return None
        row = citations.chunk(connection, current["chunk_id"])
        if confidence_settings and confidence_settings.publication_policy:
            proof = citations.temporal_proof(connection, current['document_id'],
                                             confidence_settings.publication_policy, {}, scope=(kb_id, role))
            if proof['blocked']:
                return None
        if citations.context(connection, row, current["locator"], current["excerpt"]) is None:
            return None
        refs.append(current)
    return refs


def reassess(connection, question, refs, distances, settings):
    candidates = {}
    reports = {}
    for item in refs:
        chunk_id = item["chunk_id"]
        if chunk_id not in candidates:
            row = citations.chunk(connection, chunk_id)
            choices = {}
            if settings.subject_binding_enabled:
                original = citations.context(connection, row, json.loads(row['locator']), row['excerpt'])
                choices = sources.quote_choices(row['excerpt'], original) if original else {}
            candidates[chunk_id] = {**item, "excerpt": row["excerpt"], "distance": distances.get(chunk_id), "choices": choices}
        reports.setdefault(item["excerpt"], []).append(chunk_id)
    cutoff = float(os.getenv("RAG_MAX_DISTANCE", "0.75"))
    ranked = confidence.rerank(candidates, question, cutoff)
    if settings.subject_binding_enabled:
        ranked = confidence.subject_binding.attach_context(connection, ranked)
    if settings.temporal_anchor:
        ranked = confidence.temporal_applicability.filter_candidates(
            connection, ranked, {**settings.temporal_anchor, 'question': question}, settings.temporal_anchor['reference_date'])
    segments = [{"quote": quote, "chunk_ids": ids, "valid": True} for quote, ids in reports.items()]
    return confidence.assess(question, question, False, ranked, segments, "verified", settings)


def exact_key(question):
    return {"query": private_digest(question)}


def exact_exists(connection, partition, key, settings):
    now = time.time()
    return connection.execute("""
        SELECT 1 FROM semantic_cache_entries
        WHERE namespace=? AND query_fingerprint=? AND expires_at>? AND created_at>? LIMIT 1
    """, (partition, key["query"], now, now - settings.ttl)).fetchone() is not None


def lookup(connection, partition, key, kb_id, role, settings, question=None, confidence_settings=None, now=None):
    now = time.time() if now is None else now
    if not key:
        return None, "invalid_vector"
    exact_only = "vector" not in key
    exact_filter = "AND query_fingerprint=?" if exact_only else ""
    parameters = (key["query"],) if exact_only else ()
    rows = connection.execute(f"""
        SELECT * FROM semantic_cache_entries WHERE namespace=? AND expires_at>? AND created_at>?
        {exact_filter} ORDER BY created_at DESC LIMIT ?
    """, (partition, now, now - settings.ttl, *parameters, MAX_ENTRIES)).fetchall()
    ranked = []
    for row in rows:
        if row["query_fingerprint"] == key["query"]:
            ranked.append((1.0, "exact", row))
            continue
        if (exact_only or (confidence_settings and confidence_settings.field_binding_enabled)
                or not matching_guard(key["guard"], json.loads(row["guard"]))):
            continue
        similarity = min(1.0, cosine(key["vector"], json.loads(row["embedding"])))
        if similarity >= settings.similarity:
            ranked.append((similarity, "semantic", row))
    ranked.sort(key=lambda item: (item[1] == "exact", item[0]), reverse=True)
    for similarity, kind, row in ranked:
        payload = json.loads(row["payload"])
        refs = validate_snapshot(connection, kb_id, role, payload, confidence_settings)
        if refs is None:
            continue
        if kind == "semantic":
            if question is None or confidence_settings is None:
                continue
            current = reassess(connection, question, refs, payload.get("distances", {}), confidence_settings)
            if current["level"] == "low":
                continue
            payload["assessment"] = current
        return {**payload, "citations": refs, "cache_id": row["id"], "similarity": round(similarity, 5),
                "match": kind, "tokens": row["tokens"], "token_basis": row["token_basis"]}, None
    return None, "revalidation_failed" if ranked else "no_match"


def store(connection, partition, key, content, refs, assessment, citation_status, usage, settings, distances=None, now=None):
    if not key or not refs or citation_status != "verified" or assessment["level"] not in {"high", "medium"}:
        return False
    now = time.time() if now is None else now
    cache_id = digest([partition, key["query"], key["semantic"]])
    payload = encode({"content": content, "citations": refs, "assessment": assessment, "distances": distances or {}})
    connection.execute("DELETE FROM semantic_cache_entries WHERE expires_at<=?", (now,))
    connection.execute("""
        INSERT INTO semantic_cache_entries(id,namespace,query_fingerprint,semantic_fingerprint,guard,embedding,
                                           payload,tokens,token_basis,created_at,expires_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,tokens=excluded.tokens,
          token_basis=excluded.token_basis,created_at=excluded.created_at,expires_at=excluded.expires_at
    """, (cache_id, partition, key["query"], key["semantic"], encode(key["guard"]), encode(key["vector"]),
          payload, usage[0], usage[1], now, now + settings.ttl))
    connection.execute("""
        DELETE FROM semantic_cache_entries WHERE namespace=? AND id IN (
          SELECT id FROM semantic_cache_entries WHERE namespace=? ORDER BY created_at DESC LIMIT -1 OFFSET ?
        )
    """, (partition, partition, MAX_ENTRIES))
    return cache_id


def token_usage(reported, prompt, generated):
    if isinstance(reported, int) and reported > 0:
        return reported, "measured_reference"
    text = "".join(content for _, content in prompt) + generated
    cjk = len(CJK.findall(text))
    return max(1, cjk + math.ceil((len(text) - cjk) / 4)), "estimated_reference"


def record(connection, conversation_id, message_id, hit=None, reason=None):
    connection.execute("""
        INSERT INTO cache_events(conversation_id,message_id,outcome,reason,cache_id,similarity,saved_tokens,token_basis)
        VALUES(?,?,?,?,?,?,?,?)
    """, (conversation_id, message_id, "hit" if hit else "miss", hit["match"] if hit else reason,
          hit["cache_id"] if hit else None, hit["similarity"] if hit else None,
          hit["tokens"] if hit else 0, hit["token_basis"] if hit else None))


def evict_for_answer(connection, conversation_id, message_id):
    connection.execute("""
        DELETE FROM semantic_cache_entries WHERE id IN (
            SELECT cache_id FROM cache_events WHERE conversation_id=? AND message_id=?
        )
    """, (conversation_id, message_id))


def review(connection, conversation_id, message_id, verdict, actor):
    row = connection.execute("""
        SELECT cache_id FROM cache_events WHERE conversation_id=? AND message_id=? AND outcome='hit'
    """, (conversation_id, message_id)).fetchone()
    if row is None:
        return False
    connection.execute("""
        UPDATE cache_events SET verdict=?,reviewed_by=? WHERE conversation_id=? AND message_id=?
    """, (verdict, actor if verdict else None, conversation_id, message_id))
    if verdict == "incorrect":
        connection.execute("DELETE FROM semantic_cache_entries WHERE id=?", (row["cache_id"],))
    return True


def stats(connection):
    row = connection.execute("""
        SELECT count(*) AS lookups,
          count(CASE WHEN outcome='hit' THEN 1 END) AS hits,
          count(CASE WHEN outcome='hit' AND reason='semantic' THEN 1 END) AS semantic_hits,
          count(CASE WHEN verdict IS NOT NULL THEN 1 END) AS reviewed_hits,
          count(CASE WHEN verdict='incorrect' THEN 1 END) AS incorrect_hits,
          coalesce(sum(saved_tokens),0) AS saved_tokens,
          coalesce(sum(CASE WHEN token_basis='measured_reference' THEN saved_tokens END),0) AS measured_reference_tokens,
          coalesce(sum(CASE WHEN token_basis='estimated_reference' THEN saved_tokens END),0) AS estimated_reference_tokens,
          count(CASE WHEN outcome='hit' AND (
            EXISTS(SELECT 1 FROM answer_feedback f WHERE f.conversation_id=e.conversation_id
                   AND f.answer_message_id=e.message_id AND f.reaction='down')
            OR EXISTS(SELECT 1 FROM feedback_revisions f WHERE f.conversation_id=e.conversation_id
                      AND f.answer_message_id=e.message_id AND f.kind='correction')
          ) THEN 1 END) AS negative_feedback_hits
        FROM cache_events e
    """).fetchone()
    values = dict(row)
    values["misses"] = values["lookups"] - values["hits"]
    values["hit_rate"] = values["hits"] / values["lookups"] if values["lookups"] else None
    values["mis_hit_rate"] = values["incorrect_hits"] / values["reviewed_hits"] if values["reviewed_hits"] else None
    return values

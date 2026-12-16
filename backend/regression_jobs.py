"""Department regression jobs. Each verified question checkpoints in its own transaction."""
import ast
import asyncio
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
from time import time
from uuid import uuid4

from fastapi import HTTPException

import access
import confidence
import db
import feedback
import gap_regression
from evaluation_remediation import RETRY_ALERT, retry_delay
import gaps
import rag_features
import retrieval_dedup
import semantic_rerank


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@lru_cache(maxsize=1)
def retrieval_build():
    files = ("confidence.py", "citations.py", "rag.py", "rag_features.py", "semantic_rerank.py", "retrieval_dedup.py",
             "field_binding.py", "subject_binding.py", "temporal_applicability.py", "gap_revalidation.py")
    checksums = [hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in files]
    entrypoints = {"retrieve", "prepare_generation_evidence", "assess_gap_answer", "replay_gap_approval"}
    module = ast.parse(Path(__file__).with_name("main.py").read_text(encoding="utf-8"))
    checksums.extend(ast.dump(node) for node in module.body if getattr(node, "name", None) in entrypoints)
    return digest(checksums)


def config_version():
    settings = confidence.Settings.from_env()
    policy = settings.checkpoint()
    policy["temporal_anchor"] = settings.temporal_anchor is not None
    policy["temporal_as_of"] = os.getenv("KB_TEMPORAL_AS_OF")
    return digest([retrieval_build(), settings.rule_version, policy, rag_features.evidence_flags(),
                   feedback.recall_limit(), float(os.getenv("RAG_MAX_DISTANCE", "0.75")),
                   retrieval_dedup.enabled(), semantic_rerank.enabled(),
                   [os.getenv(k) for k in ("EMBED_MODEL", "CHAT_MODEL", "MODEL_BASE_URL", "CHAT_BASE_URL",
                                            "EMBED_BASE_URL", "KB_CACHE_MODEL_REVISION", "CHAT_REASONING_EFFORT")]])


def eligible(conn, department=None):
    return db.rows(conn.execute(f"""SELECT DISTINCT g.id,g.topic FROM knowledge_gaps g
        JOIN gap_occurrences o ON o.gap_id=g.id JOIN conversations c ON c.id=o.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id WHERE g.rule_version=? AND g.owner_department IS NOT NULL
        AND (? IS NULL OR g.owner_department=?) AND k.deleting=0 AND {access.employee_knowledge_sql("k", "g.owner_department")}
        AND (g.regression_baseline IS NOT NULL OR o.resolution_notice IS NOT NULL) ORDER BY g.topic,g.id""",
        (gaps.DEPARTMENT_RULE, department, department)))


def new_job(department, reason):
    return dict(id=uuid4().hex, department=department, reason=reason, state="queued", done=0, total=0, passed=0)


def save(conn, gap_id, job):
    conn.execute("UPDATE knowledge_gaps SET regression_job=? WHERE id=?", (json.dumps(job), gap_id))


def retry_summary(job):
    pending = list(job.get("retries", {}).values())
    return dict(retrying=len(pending), escalated_cases=sum(r["attempts"] >= RETRY_ALERT for r in pending),
                next_retry=min((r["due"] for r in pending), default=None))


def outages(conn, department):
    for row in conn.execute(f"""SELECT g.id,g.topic,g.owner_department,g.regression_job FROM knowledge_gaps g
            WHERE g.rule_version=? AND g.owner_department IS NOT NULL AND (? IS NULL OR g.owner_department=?)
            AND g.regression_job IS NOT NULL AND EXISTS (
                SELECT 1 FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
                JOIN knowledge_bases k ON k.id=c.kb_id WHERE o.gap_id=g.id AND k.deleting=0
                AND {access.employee_knowledge_sql("k", "g.owner_department")}
                AND (g.regression_baseline IS NOT NULL OR o.resolution_notice IS NOT NULL))""",
            (gaps.DEPARTMENT_RULE, department, department)):
        job = json.loads(row["regression_job"])
        if job.get("department") != row["owner_department"] or job.get("state") not in {"queued", "retry"}:
            continue
        started = [r["started"] for r in job.get("retries", {}).values() if r["attempts"] >= RETRY_ALERT]
        if started:
            yield row, min(started), dict(done=job["done"], total=job["total"], **retry_summary(job))


def public_jobs(conn, department, enqueue=False):
    rows = eligible(conn, department)
    jobs = []
    for row in rows:
        raw = conn.execute("SELECT regression_job FROM knowledge_gaps WHERE id=?", (row["id"],)).fetchone()[0]
        job = json.loads(raw or "{}")
        jobs.append(job if job.get("department") == department else {})
    # A second click while the same department batch is in progress joins that batch.
    batch = next((j.get("batch") for j in jobs if j.get("batch") and j.get("state") in {"queued", "retry"}), None)
    if enqueue and not batch:
        batch = uuid4().hex
    response = []
    for row, job in zip(rows, jobs):
        if enqueue and job.get("batch") != batch:
            if job.get("state") not in {"queued", "retry"}:
                job = new_job(department, "部门整组回归")
            job["batch"] = batch
            save(conn, row["id"], job)
        if job:
            response.append({**row, **retry_summary(job), "batch": job.get("batch"), **{k: job[k] for k in ("reason", "state", "done", "total", "passed")}})
    return response


def discover(conn, gap_id, config, catalogs=None):
    gap = conn.execute("SELECT * FROM knowledge_gaps WHERE id=?", (gap_id,)).fetchone()
    scope = access.Scope("user", gap["owner_department"])
    kb_sql, kb_args = access.knowledge_predicate(scope)
    doc_sql, doc_args = access.predicate(scope)
    books = conn.execute(f"""SELECT DISTINCT k.id FROM gap_occurrences o JOIN conversations c ON c.id=o.conversation_id
        JOIN knowledge_bases k ON k.id=c.kb_id WHERE o.gap_id=? AND k.deleting=0 AND {kb_sql} ORDER BY k.id""",
        (gap_id, *kb_args))
    if catalogs is None:
        catalogs = {}
    catalogs_for_gap = []
    for book in books.fetchall():
        key = (scope.department, book["id"])
        if key not in catalogs:
            docs = [tuple(row) for row in conn.execute(f"""SELECT d.id,d.version,d.index_generation FROM documents d
                WHERE d.kb_id=? AND {doc_sql} AND d.status='ready' AND d.source_indexed=1 ORDER BY d.id""",
                (book["id"], *doc_args))]
            catalogs[key] = (digest(docs), {d[0]: d[1] for d in docs})
        catalogs_for_gap.append(catalogs[key])
    marker = digest([[entry[0] for entry in catalogs_for_gap], gap["owner_department"], gap["document_refs"],
                     gap["regression_baseline"], gap["revision"]])
    old = json.loads(gap["regression_trigger"] or "{}")
    if old.get("marker") == marker and old.get("config") == config:
        return
    try:
        cases = gap_regression.snapshot(conn, gap)
    except HTTPException as error:
        if error.status_code != 409:
            raise
        cases = []
    editions = {doc: version for _, versions in catalogs_for_gap for doc, version in versions.items()}
    boundaries = sorted((case["original_id"], case["boundary_key"], editions.get(case["boundary"]["expected_doc"]))
                        for case in cases if "boundary" in case)
    boundary_key = digest(boundaries)
    rule_change = bool(old and old["config"] != config)
    if rule_change or (boundaries and old.get("boundaries") != boundary_key):
        replacement = new_job(scope.department, "检索配置变更" if rule_change else "制度生效边界变更")
        active = json.loads(gap["regression_job"] or "{}")
        if active.get("state") in {"queued", "retry"} and active.get("department") == scope.department:
            replacement["batch"] = active.get("batch")
        save(conn, gap_id, replacement)
    conn.execute("UPDATE knowledge_gaps SET regression_trigger=? WHERE id=?",
                 (json.dumps(dict(marker=marker, config=config, boundaries=boundary_key)), gap_id))


def step(gap_id, replay, config):
    with db.connect() as conn:
        conn.execute("BEGIN")
        gap = conn.execute("SELECT * FROM knowledge_gaps WHERE id=?", (gap_id,)).fetchone()
        job = json.loads(gap["regression_job"] or "{}") if gap else {}
        if (job.get("state") not in {"queued", "retry"} or job.get("due", 0) > time()
                or gap["owner_department"] != job["department"] or gap["rule_version"] != gaps.DEPARTMENT_RULE):
            return False
        try:
            cases = gap_regression.snapshot(conn, gap)
        except HTTPException as error:
            if error.status_code != 409:
                raise
            cases = []
        signature = digest([config, gap["revision"], cases])
    if job.get("snapshot") != signature:
        job.update(snapshot=signature, done=0, total=len(cases), passed=0, rows=[], boundaries={}, retries={})
    if cases:
        # Legacy checkpoints store a completed prefix. Empty slots preserve report order.
        rows = job["rows"]
        rows.extend([None] * (len(cases) - len(rows)))
        retries = job.setdefault("retries", {})
        def due(i):
            return retries.get(str(i), {}).get("due", 0)
        index = min((i for i, result in enumerate(rows) if result is None), key=due)
        key = str(index)
        try:
            report = asyncio.run(gap_regression.run([cases[index]], replay, job["boundaries"]))
            row = report["cases"][0]
        except Exception as error:
            logging.getLogger(__name__).warning("回归单题执行异常 gap=%s index=%d %s", gap_id, index, type(error).__name__)
            row = {"state": "incomplete"}
        now = time()
        if row["state"] == "incomplete":
            retry = retries.setdefault(key, dict(attempts=0, started=now))
            retry["attempts"] += 1
            retry["due"] = now + retry_delay(retry["attempts"])
        else:
            retries.pop(key, None)
            rows[index] = row
            job["done"] += 1
            job["passed"] += int(row["state"] == "passed")
        next_due = min((due(i) for i, result in enumerate(rows) if result is None), default=0)
        job.update(state="retry" if next_due > now else "queued", due=next_due)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM knowledge_gaps WHERE id=?", (gap_id,)).fetchone()
        if not current or current["regression_job"] != gap["regression_job"] or current["owner_department"] != job["department"]:
            return False
        if current["revision"] != gap["revision"] or config_version() != config:
            return False
        try:
            latest = gap_regression.snapshot(conn, current)
        except HTTPException as error:
            if error.status_code != 409:
                raise
            latest = []
        if cases != latest:
            return False
        if job["done"] == len(cases):
            report = {"at": gaps.timestamp(), "cases": job.pop("rows")}
            job.pop("retries", None)
            records = job.pop("boundaries")
            job["state"] = "done" if cases else "unavailable"
            if cases:
                gap_regression.save_report(conn, gap_id, report, records)
        save(conn, gap_id, job)
    return job["state"] == "queued"


def run(stop, replay):
    config = config_version()
    with db.connect() as conn:
        items = eligible(conn)
    catalogs = {}
    for item in items:
        if stop.is_set():
            break
        try:
            with db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                discover(conn, item["id"], config, catalogs)
            while not stop.is_set() and step(item["id"], replay, config):
                pass
        except Exception:
            logging.getLogger(__name__).exception("后台回归将在下次扫描继续 gap=%s", item["id"])


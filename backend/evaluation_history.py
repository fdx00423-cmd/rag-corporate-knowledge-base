"""Append-only evaluation runs; snapshots survive changes to the source sample."""

import json

from fastapi import HTTPException


COLUMNS = {
    "evaluation_runs": {"run_id", "run_at", "run_by", "model_name", "model_version", "prompt_version",
                        "prompt_digest", "metrics"},
    "evaluation_results": {"run_id", "sample_id", "question", "actual_action", "actual_answer", "citations",
                           "confidence", "reason_codes", "retrieval_ms", "model_ms", "sample_snapshot", "result"},
}


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def init_schema(connection):
    for statement in (
        """CREATE TABLE IF NOT EXISTS evaluation_runs (
            run_id TEXT PRIMARY KEY,
            run_at TEXT NOT NULL,
            run_by TEXT NOT NULL,
            model_name TEXT NOT NULL,
            model_version TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            prompt_digest TEXT NOT NULL,
            metrics TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS evaluation_runs_time ON evaluation_runs(run_at,run_id)",
        """CREATE TABLE IF NOT EXISTS evaluation_results (
            run_id TEXT NOT NULL REFERENCES evaluation_runs(run_id) ON DELETE CASCADE,
            sample_id TEXT NOT NULL,
            question TEXT NOT NULL,
            actual_action TEXT NOT NULL,
            actual_answer TEXT NOT NULL,
            citations TEXT NOT NULL,
            confidence TEXT NOT NULL,
            reason_codes TEXT NOT NULL,
            retrieval_ms INTEGER NOT NULL,
            model_ms INTEGER NOT NULL,
            sample_snapshot TEXT NOT NULL,
            result TEXT NOT NULL,
            PRIMARY KEY(run_id,sample_id)
        )""",
        "CREATE INDEX IF NOT EXISTS evaluation_results_sample ON evaluation_results(sample_id,run_id)",
    ):
        connection.execute(statement)


def require_schema(connection):
    for table, required in COLUMNS.items():
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if required - columns:
            raise ValueError("evaluation_history_migration_required: run backend/migrate_evaluation_history_mysql.py")


def summarize(results):
    count = len(results)
    text = [item for item in results if item["text_match"] is not None]
    expected = sum(item["expected_count"] for item in results)
    retrieved = sum(item["retrieved_count"] for item in results)
    cited = sum(item["cited_count"] for item in results)
    matched = sum(item["action_match"] for item in results)
    answered = sum(item["actual_action"] == "answer" for item in results)
    text_matched = sum(item["text_match"] for item in text)
    return {"sample_count": count, "answer_count": answered, "answer_rate": answered / count,
            "action_match_count": matched, "action_accuracy": matched / count,
            "text_evaluated_count": len(text), "text_match_count": text_matched,
            "text_accuracy": text_matched / len(text) if text else None,
            "expected_count": expected, "retrieved_count": retrieved, "cited_count": cited,
            "retrieval_recall": retrieved / expected if expected else None,
            "citation_recall": cited / expected if expected else None,
            "retrieval_ms": sum(item["retrieval_ms"] for item in results),
            "model_ms": sum(item["model_ms"] for item in results)}


def save(connection, run, results):
    """Caller owns the write transaction and response serialization. Never upsert."""
    connection.execute("""INSERT INTO evaluation_runs
        (run_id,run_at,run_by,model_name,model_version,prompt_version,prompt_digest,metrics)
        VALUES(?,?,?,?,?,?,?,?)""",
        (run["run_id"], run["run_at"], run["run_by"], run["model_name"], dumps(run["model_version"]),
         run["prompt_version"], run["prompt_digest"], dumps(run["metrics"])))
    for result in results:
        connection.execute("""INSERT INTO evaluation_results
            (run_id,sample_id,question,actual_action,actual_answer,citations,confidence,reason_codes,
             retrieval_ms,model_ms,sample_snapshot,result) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run["run_id"], result["sample_id"], result["question"], result["actual_action"],
             result["actual_answer"], dumps(result["citations"]), result["confidence"], dumps(result["reason_codes"]),
             result["retrieval_ms"], result["model_ms"], dumps(result["sample_snapshot"]), dumps(result)))


def serialize_run(row):
    item = dict(row)
    for field in ("metrics", "model_version"):
        item[field] = json.loads(item[field])
    return item


def detail(connection, run_id):
    row = connection.execute("SELECT * FROM evaluation_runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "评测运行不存在")
    results = connection.execute("SELECT result FROM evaluation_results WHERE run_id=? ORDER BY sample_id",
                                 (run_id,)).fetchall()
    return {**serialize_run(row), "results": [json.loads(row["result"]) for row in results]}


def history(connection, sample_id, from_time, until_time, limit, offset):
    clauses, params = [], []
    if sample_id is not None:
        clauses.append("EXISTS (SELECT 1 FROM evaluation_results e WHERE e.run_id=r.run_id AND e.sample_id=?)")
        params.append(sample_id)
    for value, operator in ((from_time, ">="), (until_time, "<")):
        if value is not None:
            clauses.append(f"r.run_at{operator}?")
            params.append(value)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = connection.execute("SELECT r.* FROM evaluation_runs r" + where +
                              " ORDER BY r.run_at DESC,r.run_id DESC LIMIT ? OFFSET ?",
                              (*params, limit + 1, offset)).fetchall()
    return {"items": [serialize_run(row) for row in rows[:limit]], "has_more": len(rows) > limit}

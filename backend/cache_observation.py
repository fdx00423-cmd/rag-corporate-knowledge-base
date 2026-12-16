"""Best-effort counters only. No cache gates, source-baseline trust, or fallback decisions.

Each metric write owns a separate SAVEPOINT; never commit/rollback a caller's outer
transaction. If there is no outer transaction, releasing the SAVEPOINT commits just
the observation. Lookup entry is recorded before the cache publication transaction;
candidate counters inside it also roll back if later publication fails. Independent
write failures can leave denominator/numerator skew. These are best-effort counts,
not an exact audit trail; warnings expose only whitelisted labels and KB IDs.

NULL cache-entry kb_id is NOT the observation scope: use serve_cached's request
kb_id. Only genuinely unavailable observation context maps to __unknown__. It is a
reserved metric label, never a fabricated real KB. WITHOUT ROWID PK cannot be NULL.

bucket_date is Shanghai civil date (UTC+08, current PRC time); updated_at stays UTC.
Retention includes today plus 89 prior days by default, configurable. Cleanup uses
the date index, at most 200 rows per call, once at lookup entry; no background work.
"""

import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import cache_gate

log = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
UNKNOWN_KB = "__unknown__"
TENANT_ID = "local"
METRICS = frozenset({"lookup_attempt", "candidate_hit", "fallback"})
FALLBACK_REASONS = frozenset({
    "missing_dependency_snapshot", "knowledge_changed_since_snapshot", "change_seq_unavailable",
    "change_seq_regressed", "source_not_fresh",
})
CLEANUP_SQL = """
    DELETE FROM cache_fallback_daily_counts
    WHERE (tenant_id,bucket_date,kb_id,mode,metric_type,decision_kind,reason_code) IN (
        SELECT tenant_id,bucket_date,kb_id,mode,metric_type,decision_kind,reason_code
        FROM cache_fallback_daily_counts INDEXED BY cache_fallback_daily_expiry
        WHERE bucket_date<? ORDER BY bucket_date LIMIT 200
    )
"""


def _scope(kb_id):
    if kb_id is None:
        return UNKNOWN_KB
    if not isinstance(kb_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", kb_id) is None:
        raise ValueError("invalid_metric_scope")
    return kb_id


def _time(now):
    value = datetime.now(timezone.utc) if now is None else now
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("invalid_metric_time")
    return value


def _warn(metric_type, reason_code, kb_id, error_code):
    metric = metric_type if isinstance(metric_type, str) and metric_type in METRICS else "unknown"
    reason = reason_code if isinstance(reason_code, str) and (reason_code in FALLBACK_REASONS or reason_code == "none") else "unknown"
    try:
        scope = _scope(kb_id)
    except ValueError:
        scope = UNKNOWN_KB
    log.warning("metric_type=%s reason_code=%s kb_id=%s error_code=%s", metric, reason, scope, error_code)


def _isolated(connection, name, operation, metric_type, reason_code, kb_id, error_code):
    # OBSERVATION FAILURE BOUNDARY: own savepoint only, never caller rollback or
    # a decision to reject an answer. No raw exceptions, cache text or credentials.
    active = False
    try:
        connection.execute("SAVEPOINT " + name)
        active = True
        operation()
        connection.execute("RELEASE " + name)
        return True
    except (sqlite3.Error, ValueError, TypeError, OverflowError):
        if active:
            try:
                connection.execute("ROLLBACK TO " + name)
                connection.execute("RELEASE " + name)
            except sqlite3.Error:
                pass
        _warn(metric_type, reason_code, kb_id, error_code)
        return False


def record_metric(connection, kb_id, metric_type, reason_code="none", *, mode, decision_kind, decision=None, now=None):
    """Increment one attempt, no per-event deduplication. Retry is a new attempt.

    Each invocation has its OWN SAVEPOINT. Never call from lookup internals.
    mode AND decision_kind are REQUIRED. Entry/candidate use unknown (not a
    failure classification); only historical fallback is unknown. Live fallback
    must carry its original issued gate result: no reason-to-kind inference.
    Returns False on observation error; callers MUST continue normal answer work.
    """
    def write():
        if metric_type not in METRICS or not (
                (metric_type == "fallback" and reason_code in FALLBACK_REASONS)
                or (metric_type != "fallback" and reason_code == "none")):
            raise ValueError("invalid_metric_labels")
        if mode not in {"pre_b_gate", "observe", "enforce"}:
            raise ValueError("invalid_metric_mode")
        if decision_kind not in {"unknown", "soft", "hard"}:
            raise ValueError("invalid_decision_kind")
        if metric_type != "fallback" and decision_kind != "unknown":
            raise ValueError("nonfailure_decision_kind")
        if metric_type == "fallback" and not (
                (mode == "pre_b_gate" and decision_kind == "unknown" and decision is None)
                or (mode != "pre_b_gate" and decision_kind in {"soft", "hard"}
                    and cache_gate.issued_decision_matches(decision, reason_code, decision_kind))):
            raise ValueError("gate_decision_mismatch")
        scope = _scope(kb_id)
        instant = _time(now)
        day = instant.astimezone(SHANGHAI).date().isoformat()
        updated = instant.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        connection.execute("""
            INSERT INTO cache_fallback_daily_counts(tenant_id,bucket_date,kb_id,mode,metric_type,decision_kind,reason_code,attempt_count,updated_at)
            VALUES(?,?,?,?,?,?,?,1,?)
            ON CONFLICT(tenant_id,bucket_date,kb_id,mode,metric_type,decision_kind,reason_code)
            DO UPDATE SET attempt_count=attempt_count+1,updated_at=excluded.updated_at
        """, (TENANT_ID, day, scope, mode, metric_type, decision_kind, reason_code, updated))
    return _isolated(connection, "cache_observation_write", write, metric_type, reason_code, kb_id, "metric_write_failed")


def prune_expired(connection, kb_id=None, *, now=None, retention_days=None):
    """Date-indexed lazy cleanup, at most 200 rows. Returns None on failure."""
    removed = None

    def prune():
        nonlocal removed
        days = int(os.getenv("KB_CACHE_OBSERVATION_RETENTION_DAYS", "90")) if retention_days is None else retention_days
        if type(days) is not int or days < 1:
            raise ValueError("invalid_retention")
        today = _time(now).astimezone(SHANGHAI).date()
        cutoff = (today - timedelta(days=days - 1)).isoformat()
        removed = connection.execute(CLEANUP_SQL, (cutoff,)).rowcount
    success = _isolated(connection, "cache_observation_cleanup", prune, "lookup_attempt", "none", kb_id,
                        "metric_cleanup_failed")
    return removed if success else None


def record_fallback(connection, kb_id, reason_code, *, mode, decision_kind, decision=None, now=None):
    """Account once for the caller's final priority-selected rejection reason.

    Kind is failure NATURE: observe soft is would-reject, observe hard actually
    falls back; enforce soft/hard both fall back. Preserve evaluator labels and
    its issued immutable object. This function never classifies by reason_code.
    A False result cannot block normal answer generation/reuse.
    """
    return record_metric(connection, kb_id, "fallback", reason_code, mode=mode,
                         decision_kind=decision_kind, decision=decision, now=now)

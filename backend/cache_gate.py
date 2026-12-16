"""Cache publication trust gate. No change hooks, CLI enable, backfill or epoch mutation.

Observe defaults on: it records would-reject but does not confer trust or improve
source freshness. Authorization/citation validation and complete ORIGINAL evidence
remain mandatory in BOTH modes. Inherit source baseline; never stamp current seq.
Core write errors escape the transaction as CachePublicationError; only the explicit
post-rollback handler may choose normal generation, never a broad cache exception.
"""

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from weakref import WeakSet

import freshness

SUPPORTED_PROTOCOLS = frozenset({2})
# Deliberately empty until ALL managed mutation paths are implemented and tested.
# Neither schema existence, startup, environment nor CLI may populate this set.
COMPLETE_WRITER_PROTOCOLS = frozenset()
INHERITED_FIELDS = ("status", "reason_codes", "checked_change_seq", "checked_at", "change_id",
                    "seq_source", "seq_protocol_version", "seq_epoch")
_ISSUED_DECISIONS = WeakSet()


@dataclass(frozen=True, eq=False)
class GateDecision:
    """Immutable evaluator output; kind describes failure NATURE, never action.

    Iterable as (reason_code, decision_kind). The observation primitive accepts
    only the ORIGINAL issued instance with matching labels, not a replaced copy.
    This guards caller mistakes, not hostile reflection inside the Python process.
    """
    reason_code: str | None
    decision_kind: str | None
    hard_conditions: tuple

    def __iter__(self):
        yield self.reason_code
        yield self.decision_kind


def issued_decision_matches(decision, reason_code, decision_kind):
    return (isinstance(decision, GateDecision) and decision in _ISSUED_DECISIONS
            and (decision.reason_code, decision.decision_kind) == (reason_code, decision_kind))


@dataclass(frozen=True)
class Settings:
    enforce: bool = False

    @property
    def mode(self):
        return "enforce" if self.enforce else "observe"

    @classmethod
    def from_env(cls):
        flag = os.getenv("KB_CACHE_GATE_ENFORCE", "false").strip().lower()
        if flag not in {"true", "false", "1", "0"}:
            raise ValueError("invalid_cache_gate_enforce")
        return cls(flag in {"true", "1"})


class CachePublicationError(RuntimeError):
    error_code = "cache_publication_failed"


def _positive(value):
    return type(value) is int and value >= 1


def generation_protocol_trusted(before, after):
    keys = ("protocol_version", "epoch", "ready")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    return (tuple(before.get(key) for key in keys) == tuple(after.get(key) for key in keys)
            and type(after.get("ready")) is int and after["ready"] == 1
            and _positive(after.get("protocol_version")) and _positive(after.get("epoch"))
            and after["protocol_version"] in SUPPORTED_PROTOCOLS
            and after["protocol_version"] in COMPLETE_WRITER_PROTOCOLS)


def read_protocol(connection, kb_id):
    """Read failure/absent/invalid protocol becomes unavailable, never an exception."""
    try:
        row = connection.execute("""
            SELECT protocol_version,epoch,ready,change_seq FROM knowledge_bases
            WHERE id=? AND tenant_id='local' AND deleting=0
        """, (kb_id,)).fetchone()
        return dict(row) if row else None
    except sqlite3.Error:
        return None


def evaluate(source, protocol, dependencies_complete, *, dependencies, publication_copyable, wired_protocols=None):
    """Order: provenance whitelist -> protocol/epoch -> state -> dependencies -> seq.

    If source is non-fresh AND dependencies are missing, source_not_fresh wins
    (after earlier provenance/protocol checks). Never select source via an inner
    dependency join, which would hide this priority. 0 is a valid sequence value.
    """
    # HARD CONDITIONS [cache_gate.py:108-113]: ALL checked before priority.
    # derive kind from reason. Malformed provenance is distinct from an otherwise
    # legal but untrusted legacy source. Runtime SQL/COMMIT errors stay in the
    # core rollback path; a read-only precheck cannot predict arbitrary triggers.
    hard_checks = (
        ("missing_original_dependencies", source is None or not dependencies_complete),
        ("incomplete_dependency_fields", not _dependency_fields_complete(dependencies)),
        ("illegal_source_protocol_epoch", not _provenance_copyable(source)),
        ("publication_metadata_not_copyable", not _metadata_copyable(source) or not publication_copyable),
    )
    hard_conditions = tuple(name for name, failed in hard_checks if failed)
    # REASON PRIORITY [cache_gate.py:117-145]: unchanged, independent of hard flags.
    # after provenance/protocol checks, while ANY hard condition still yields hard.
    wired = COMPLETE_WRITER_PROTOCOLS if wired_protocols is None else wired_protocols
    if source is None:
        reason = "missing_dependency_snapshot"
    elif source.get("seq_source") not in {"generated_verified", "backfilled"}:
        reason = "change_seq_unavailable"
    elif (not isinstance(protocol, dict) or type(protocol.get("ready")) is not int or protocol["ready"] != 1
            or not _positive(source.get("seq_protocol_version")) or not _positive(source.get("seq_epoch"))
            or not _positive(protocol.get("protocol_version")) or not _positive(protocol.get("epoch"))
            or source["seq_protocol_version"] not in SUPPORTED_PROTOCOLS
            or source["seq_protocol_version"] not in wired
            or source["seq_protocol_version"] != protocol.get("protocol_version")
            or source["seq_epoch"] != protocol.get("epoch")):
        reason = "change_seq_unavailable"
    elif source.get("status") != "fresh":
        reason = "source_not_fresh"
    elif not dependencies_complete or not _dependency_fields_complete(dependencies):
        reason = "missing_dependency_snapshot"
    else:
        current, baseline = protocol.get("change_seq"), source.get("checked_change_seq")
        if any(type(value) is not int or value < 0 for value in (current, baseline)):
            reason = "change_seq_unavailable"
        elif current > baseline:
            reason = "knowledge_changed_since_snapshot"
        elif current < baseline:
            reason = "change_seq_regressed"
        else:
            reason = None
    if reason is None and hard_conditions:
        reason = "missing_dependency_snapshot"
    # SINGLE DUAL-VALUE EXIT [cache_gate.py:147-149]: failure NATURE; allow=(None,None).
    decision = GateDecision(reason, ("hard" if hard_conditions else "soft") if reason else None, hard_conditions)
    _ISSUED_DECISIONS.add(decision)
    return decision


def _dependency_fields_complete(dependencies):
    if not isinstance(dependencies, (list, tuple)) or not dependencies:
        return False
    for dep in dependencies:
        try:
            locator = json.loads(dep.locator)
            if (not isinstance(dep.document_id, str) or not dep.document_id
                    or not isinstance(dep.chunk_id, str) or not dep.chunk_id or not _positive(dep.version)
                    or not isinstance(dep.chunk_digest, str) or re.fullmatch(r"[0-9a-f]{64}", dep.chunk_digest) is None
                    or not isinstance(locator, dict) or type(locator.get("start")) is not int
                    or type(locator.get("end")) is not int or not 0 <= locator["start"] < locator["end"]
                    or not isinstance(locator.get("kind"), str) or not locator["kind"]):
                return False
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
    return True


def _provenance_copyable(source):
    if not isinstance(source, dict):
        return False
    origin, protocol, epoch = (source.get(key) for key in ("seq_source", "seq_protocol_version", "seq_epoch"))
    if origin == "legacy_unverified":
        return protocol is None and epoch is None
    if origin in {"generated_verified", "backfilled"}:
        return _positive(protocol) and _positive(epoch)
    # Current destination CHECK cannot store an unknown enum. Its priority reason
    # is unavailable, but its inability to be copied makes the combined failure hard.
    return False


def _metadata_copyable(source):
    try:
        return (isinstance(source, dict) and source.get("tenant_id") == "local"
                and source.get("status") in freshness.FRESHNESS_STATUSES
                and all(field in source for field in INHERITED_FIELDS)
                and isinstance(json.loads(source["reason_codes"]), list)
                and all(isinstance(code, str) for code in json.loads(source["reason_codes"]))
                and (source["checked_change_seq"] is None or
                     (type(source["checked_change_seq"]) is int and source["checked_change_seq"] >= 0))
                and all(source[field] is None or isinstance(source[field], str) for field in ("checked_at", "change_id")))
    except (KeyError, TypeError, ValueError):
        return False


def publication_copyable(connection, answer_id, source, dependencies):
    """Read-only destination checks in the SAME BEGIN IMMEDIATE as publication.

    Check target identity, existing metadata/conflicts and referenced change ID.
    No probe INSERT, no Chroma or live source reconstruction. SQL read failure is
    conservatively not-copyable; trigger/disk/COMMIT failures still roll back core.
    """
    try:
        target = connection.execute("SELECT role,status FROM messages WHERE id=?", (answer_id,)).fetchone()
        checks = [connection.in_transaction, target is not None and tuple(target) == ("assistant", "streaming")]
        checks.append(connection.execute("SELECT 1 FROM answer_freshness WHERE answer_message_id=?", (answer_id,)).fetchone() is None)
        change_id = source.get("change_id") if isinstance(source, dict) else None
        checks.append(change_id is None or connection.execute(
            "SELECT 1 FROM knowledge_changes WHERE id=? AND tenant_id='local'", (change_id,)).fetchone() is not None)
        for dep in dependencies:
            row = connection.execute("""
                SELECT tenant_id,chunk_digest,locator,dependency_type FROM answer_dependencies
                WHERE answer_message_id=? AND document_id=? AND chunk_id=? AND version=?
            """, (answer_id, dep.document_id, dep.chunk_id, dep.version)).fetchone()
            checks.append(row is None or tuple(row) == ("local", dep.chunk_digest, dep.locator, "cache_reuse"))
        return all(checks)
    except (sqlite3.Error, AttributeError, TypeError, ValueError):
        return False


def _citation_signature(refs):
    return sorted((ref["number"], ref["document_id"], ref["chunk_id"], ref["version"],
                   ref["classification"], ref["excerpt"],
                   json.dumps(ref["locator"], ensure_ascii=False, sort_keys=True, separators=(",", ":")))
                  for ref in refs)


def resolve_source(connection, kb_id, owner_id, hit):
    """Bind cache_id AND exact cached content/citation identity to original ledger.

    Do NOT choose an older fresh answer to bypass a newer matching non-fresh source.
    No dependency inner join, no live chunk/Chroma reconstruction for old caches.
    """
    source = None
    try:
        signature = _citation_signature(hit["citations"])
        rows = connection.execute("""
            SELECT m.id AS source_answer_id,m.content,m.citations,f.tenant_id,
                   f.status,f.reason_codes,f.checked_change_seq,f.checked_at,f.change_id,
                   f.seq_source,f.seq_protocol_version,f.seq_epoch
            FROM cache_events e JOIN messages m ON m.id=e.message_id AND m.conversation_id=e.conversation_id
            JOIN conversations c ON c.id=m.conversation_id
            LEFT JOIN answer_freshness f ON f.answer_message_id=m.id
            WHERE e.cache_id=? AND e.outcome='miss' AND c.kb_id=? AND c.user_id=?
              AND m.role='assistant' AND m.status='done'
            ORDER BY m.id DESC
        """, (hit["cache_id"], kb_id, owner_id)).fetchall()
        for row in rows:
            if row["content"] != hit["content"]:
                continue
            try:
                if _citation_signature(json.loads(row["citations"])) != signature:
                    continue
            except (KeyError, ValueError, TypeError):
                continue
            source = dict(row)
            dependencies = connection.execute("""
                SELECT * FROM answer_dependencies WHERE answer_message_id=? AND tenant_id='local'
            """, (source["source_answer_id"],)).fetchall()
            by_identity = {(dep["document_id"], dep["chunk_id"], dep["version"]): dep for dep in dependencies}
            selected = {}
            for ref in hit["citations"]:
                identity = ref["document_id"], ref["chunk_id"], ref["version"]
                dep = by_identity.get(identity)
                if dep is None or dep["dependency_type"] not in {"generated", "cache_reuse"} or not _positive(dep["version"]):
                    return source, [], False
                locator = json.loads(dep["locator"])
                quote_location = ref["locator"]
                if (re.fullmatch(r"[0-9a-f]{64}", dep["chunk_digest"]) is None
                        or not locator["start"] <= quote_location["start"] < quote_location["end"] <= locator["end"]
                        or any(locator.get(key) != quote_location.get(key)
                               for key in ("kind", "page_no", "paragraph_no", "sheet_name"))):
                    return source, [], False
                selected[identity] = freshness.DependencySnapshot(*identity, dep["chunk_digest"], dep["locator"])
            return source, list(selected.values()), bool(selected)
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        pass
    return source, [], False


def can_inherit(source):
    """Legal exact copy is mandatory even in observe; never invent source metadata."""
    return _provenance_copyable(source) and _metadata_copyable(source)


def inherit(connection, answer_id, source, dependencies):
    """Same transaction as DONE body. Copy basis EXACTLY; no trust/promotion here.

    seq_source is baseline provenance, not answer production mode. The latter is
    cache_reuse. Do not refresh checked_at/seq/epoch or improve non-fresh state.
    Observe may copy a source's recorded fresh status, which is NOT proof that its
    baseline passed today's gate. Publication updated_at may use current time.
    fresh + legacy_unverified is LEGAL: freshness and sequence provenance are
    orthogonal. Display must read BOTH; fresh alone never certifies current trust.
    """
    try:
        if not connection.in_transaction or not can_inherit(source) or not dependencies:
            raise ValueError("incomplete_cache_basis")
        for dep in dependencies:
            connection.execute("""
                INSERT INTO answer_dependencies(tenant_id,answer_message_id,document_id,chunk_id,version,
                                                chunk_digest,locator,dependency_type)
                VALUES('local',?,?,?,?,?,?,'cache_reuse')
                ON CONFLICT(tenant_id,answer_message_id,document_id,chunk_id,version) DO NOTHING
            """, (answer_id, dep.document_id, dep.chunk_id, dep.version, dep.chunk_digest, dep.locator))
            saved = connection.execute("""
                SELECT chunk_digest,locator,dependency_type FROM answer_dependencies
                WHERE tenant_id='local' AND answer_message_id=? AND document_id=? AND chunk_id=? AND version=?
            """, (answer_id, dep.document_id, dep.chunk_id, dep.version)).fetchone()
            if tuple(saved) != (dep.chunk_digest, dep.locator, "cache_reuse"):
                raise ValueError("cache_basis_conflict")
        fields = ",".join(INHERITED_FIELDS)
        connection.execute(f"""
            INSERT INTO answer_freshness(answer_message_id,tenant_id,{fields})
            VALUES(?,'local',?,?,?,?,?,?,?,?)
        """, (answer_id, *(source[field] for field in INHERITED_FIELDS)))
    except (sqlite3.Error, TypeError, ValueError, KeyError):
        raise CachePublicationError(CachePublicationError.error_code) from None

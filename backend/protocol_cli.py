"""Local protocol operations, single tenant local. No implicit migration/enable.

OS identity is audit attribution, NOT tenant authorization. Future non-local
support requires real tenant authorization before ANY audit-history query.
"""

import argparse
import json
import os
import re
import socket
import sqlite3
import sys
from contextlib import closing, contextmanager

import cache_gate
import db

REQUIRED_STRUCTURE = {
    "knowledge_bases": frozenset({"id", "tenant_id", "deleting", "protocol_version", "epoch", "ready"}),
    "audit_events": frozenset({"id", "actor", "action", "target", "created_at", "source", "reason_code"}),
}
CLI_REASON_CODES = frozenset({"protocol_writers_not_wired", "already_disabled", "protocol_disabled"})


class CommandError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def os_username():
    """Actual OS identity, never USER/USERNAME/--actor environment overrides."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        buffer = ctypes.create_unicode_buffer(257)
        size = wintypes.DWORD(len(buffer))
        read = ctypes.WinDLL("advapi32", use_last_error=True).GetUserNameW
        read.argtypes = (wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
        read.restype = wintypes.BOOL
        if not read(buffer, ctypes.byref(size)):
            raise OSError("username_unavailable")
        return buffer.value
    import pwd
    return pwd.getpwuid(os.geteuid()).pw_name


def identity():
    try:
        username = os_username()
        if not isinstance(username, str) or not username.strip():
            return None, "username_unavailable"
    except (OSError, KeyError, ImportError):
        return None, "username_unavailable"
    try:
        hostname = socket.gethostname()
        if not isinstance(hostname, str) or not hostname.strip():
            return None, "hostname_unavailable"
    except OSError:
        return None, "hostname_unavailable"
    return f"{username}@{hostname}", "available"


@contextmanager
def connection(*, write=False):
    if db.mysql_enabled():
        with db.connect() as current:
            current.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield current
        return
    # mode=rw does not create a missing database. Neither path ever calls init.
    uri = (db.DATA / "app.sqlite3").resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as current:
        current.row_factory = sqlite3.Row
        current.execute("PRAGMA foreign_keys=ON")
        if not write:
            current.execute("PRAGMA query_only=ON")
        current.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield current
            current.commit()
        except BaseException:
            current.rollback()
            raise


def require_structure(current):
    """All-or-nothing: ANY missing base table/required column is schema error.

    No partial ready output and no skipped last_enable_attempt when audit schema
    is incomplete, including the single-column-missing reason_code case.
    """
    for table, required in REQUIRED_STRUCTURE.items():
        exists = current.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        columns = {row[1] for row in current.execute(f"PRAGMA table_info({table})")} if exists else set()
        if not required <= columns:
            raise CommandError("schema_not_migrated")


def require_local_kb(current, kb_id):
    # PERMISSION/SCOPE FRONTIER: resolve allowed KB BEFORE selecting audit data.
    # No --tenant switch; OS username alone never grants a future tenant scope.
    row = current.execute("""SELECT protocol_version,epoch,ready FROM knowledge_bases
        WHERE id=? AND tenant_id='local' AND deleting=0""", (kb_id,)).fetchone()
    if row is None:
        raise CommandError("kb_not_available")
    return dict(row)


def target(kb_id):
    return "knowledge_protocol:" + kb_id


def status(kb_id):
    actor, actor_status = identity()  # Optional for READ only.
    try:
        with connection() as current:
            require_structure(current)
            kb = require_local_kb(current, kb_id)
            row = current.execute("""SELECT id,action,reason_code,actor,source,created_at FROM audit_events
                WHERE target=? AND source IN ('cli','http')
                  AND action IN ('enable_rejected','enable_succeeded') ORDER BY id DESC LIMIT 1
                """, (target(kb_id),)).fetchone()
            last = {"result": "none", "event_id": None, "reason_code": None,
                    "actor": None, "source": None, "created_at": None}
            if row:
                last.update(result="rejected" if row["action"] == "enable_rejected" else "succeeded",
                            event_id=row["id"], reason_code=row["reason_code"], actor=row["actor"],
                            source=row["source"], created_at=row["created_at"])
            return {"ok": True, "kb_id": kb_id, **kb, "actor": actor, "actor_status": actor_status,
                    "complete_writer_protocols": sorted(cache_gate.COMPLETE_WRITER_PROTOCOLS), "last_enable_attempt": last}
    except sqlite3.Error:
        raise CommandError("database_read_failed") from None


def record_cli_audit(current, actor, action, kb_id, reason_code):
    # Application-only evolving whitelist, deliberately NO DB reason_code CHECK.
    if reason_code not in CLI_REASON_CODES:
        raise CommandError("invalid_reason_code")
    db.audit(current, actor, action, target(kb_id), source="cli", reason_code=reason_code)
    return current.execute("SELECT last_insert_rowid()").fetchone()[0]


def write_command(command, kb_id):
    actor, actor_status = identity()
    if actor is None:
        raise CommandError(actor_status)
    audit_started = False
    try:
        with connection(write=True) as current:
            require_structure(current)
            kb = require_local_kb(current, kb_id)
            if command == "enable":
                # REJECT-ONLY CONTRACT: read protocol state + ONE rejection audit.
                # No seq increment, protocol/epoch/ready UPDATE or metric writes.
                # Future enable needs a separate implementation and writer proof;
                # startup/schema/environment cannot declare completeness/ready.
                result, action, reason = "rejected", "enable_rejected", "protocol_writers_not_wired"
            elif command == "disable":
                if kb["ready"] == 0:
                    result, action, reason = "noop", "disable_noop", "already_disabled"
                else:
                    current.execute("UPDATE knowledge_bases SET ready=0 WHERE id=? AND tenant_id='local'", (kb_id,))
                    result, action, reason = "succeeded", "disable_succeeded", "protocol_disabled"
            else:
                raise CommandError("invalid_command")
            audit_started = True
            event_id = record_cli_audit(current, actor, action, kb_id, reason)
        # SUCCESS/REFUSAL OUTPUT ONLY AFTER COMMIT; no false audit acknowledgement.
        return {"ok": command != "enable", "kb_id": kb_id, "result": result,
                "reason_code": reason, "audit_recorded": True, "event_id": event_id}, (2 if command == "enable" else 0)
    except sqlite3.Error:
        # Audit/COMMIT failure is still a refusal. Disable rolls its ready update
        # back with the audit; never claim completion of an unaudited disable.
        payload = {"ok": False, "kb_id": kb_id, "error": "audit_write_failed" if audit_started else "database_operation_failed",
                   "audit_recorded": False}
        if command == "enable":
            payload.update(result="rejected", reason_code="protocol_writers_not_wired")
        return payload, 1


def kb_argument(value):
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is None:
        raise argparse.ArgumentTypeError("invalid_kb_id")
    return value


def parser():
    required = "; ".join(table + "(" + ",".join(sorted(fields)) + ")" for table, fields in REQUIRED_STRUCTURE.items())
    cli = argparse.ArgumentParser(description="Local knowledge protocol CLI; no automatic migration or enable.",
        epilog="status JSON: ok,kb_id,protocol_version,epoch,ready,actor,actor_status,complete_writer_protocols,last_enable_attempt. "
               "last_enable_attempt: result(succeeded/rejected/none),event_id,reason_code,actor,source,created_at; "
               "only COMMITTED audit attempts are recoverable. Required structure (ANY missing item => schema_not_migrated): " + required +
               ". Identity is optional for status; unavailable => actor=null. Write commands require OS identity. "
               "Exit: success=0, expected enable refusal=2, schema/database/identity/audit failure=1.")
    commands = cli.add_subparsers(dest="command", required=True)
    for name in ("status", "enable", "disable"):
        child = commands.add_parser(name, help={"status": "Read-only JSON status", "enable": "Reject and audit (writers not wired)",
                                               "disable": "Disable or audited idempotent noop"}[name], epilog=cli.epilog)
        child.add_argument("--kb-id", required=True, type=kb_argument, help="Required local KB ID; no default or tenant switching")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "status":
            payload, code = status(args.kb_id), 0
        else:
            payload, code = write_command(args.command, args.kb_id)
    except CommandError as error:
        payload, code = {"ok": False, "error": error.code, "kb_id": args.kb_id}, 1
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())

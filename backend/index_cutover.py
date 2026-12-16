"""Single-host index cutover commands. Use with the maintenance runbook."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from qdrant_client.http.exceptions import ApiException

import db
import freshness
import index_publish
import index_runtime as runtime
import index_tasks
import vector_integrity

STOP_WINDOW = 300
DRAIN_LIMIT = 120
MANUAL_METHODS = ("deployment_manager", "manual_ps", "container_inspect", "remote_hosts_checked", "mixed")


@contextmanager
def readonly(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        yield connection


def process_snapshot():
    """Return PID, parent, and start identity. Never collect command lines."""
    if os.name == "nt":
        command = (
            "$ErrorActionPreference='Stop'; "
            "@(Get-CimInstance Win32_Process | Where-Object CreationDate | "
            "ForEach-Object {@{pid=[int]$_.ProcessId; ppid=[int]$_.ParentProcessId;"
            "started=$_.CreationDate.ToUniversalTime().Ticks.ToString()}}) | ConvertTo-Json -Compress"
        )
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                capture_output=True, check=True, text=True, timeout=15)
        rows = json.loads(result.stdout)
        return [rows] if isinstance(rows, dict) else rows
    if not sys.platform.startswith("linux"):
        raise runtime.CutoverRejected("unsupported_process_inspection_platform")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    rows = []
    for path in Path("/proc").iterdir():
        if path.name.isdecimal():
            try:
                stat = (path / "stat").read_text().rsplit(")", 1)[1].split()
                rows.append({"pid": int(path.name), "ppid": int(stat[1]), "started": f"{boot}:{stat[19]}"})
            except (FileNotFoundError, ProcessLookupError):
                continue
    return rows


def process_tree(rows, roots):
    pids = set(roots)
    while True:
        children = {row["pid"] for row in rows if row["ppid"] in pids}
        if children <= pids:
            return [row for row in rows if row["pid"] in pids]
        pids.update(children)


def check_stopped(previous):
    live = {(row["pid"], row["started"]) for row in process_snapshot()}
    if live.intersection((row["pid"], row["started"]) for row in previous):
        raise runtime.CutoverRejected("active_legacy_worker")


def _manual(record):
    method = record.get("manual_verification")
    note = record.get("manual_verification_note")
    hosts = record.get("remote_hosts")
    if (method not in MANUAL_METHODS or not isinstance(note, str)
            or (method != "deployment_manager" and not note.strip())
            or not isinstance(hosts, list) or any(not isinstance(host, str) or not host.strip() for host in hosts)
            or (method == "remote_hosts_checked" and not hosts)):
        raise runtime.CutoverRejected("invalid_manual_verification")


def _process_fields(record):
    tree = record.get("process_tree")
    pid = record.get("pid")
    started = record.get("process_started_at")
    if (not isinstance(tree, list) or not tree or type(pid) is not int or pid < 1
            or not isinstance(started, str) or not started.strip()
            or any(not isinstance(row, dict) or type(row.get("pid")) is not int or row["pid"] < 1
                   or type(row.get("ppid")) is not int or row["ppid"] < 0
                   or not isinstance(row.get("started"), str) or not row["started"].strip() for row in tree)
            or not any(row["pid"] == pid and row["started"] == started for row in tree)):
        raise runtime.CutoverRejected("invalid_stop_record")
    return tree


def validate_stop(record, *, require_fresh=True):
    if not isinstance(record, dict):
        raise runtime.CutoverRejected("stop_record_required")
    if (record.get("previous_worker") != "legacy" or record.get("data_dir") != str(db.DATA.resolve())
            or record.get("exited") is not True or any(type(record.get(key)) is not int for key in ("queued", "indexing"))
            or type(record.get("recorded_at_utc")) is not int):
        raise runtime.CutoverRejected("invalid_stop_record")
    if require_fresh and not 0 <= int(time.time()) - record["recorded_at_utc"] <= STOP_WINDOW:
        raise runtime.CutoverRejected("stop_record_expired")
    if record["queued"] != 0 or record["indexing"] != 0:
        raise runtime.CutoverRejected("legacy_queue_not_drained")
    _manual(record)
    check_stopped(_process_fields(record))


def _drained(report):
    return report["queued"] == report["indexing"] == 0


def record_stop(pid, manual_method, note, hosts):
    """Run while the known legacy process is live. Operator performs normal stop."""
    record = {"manual_verification": manual_method, "manual_verification_note": note, "remote_hosts": hosts}
    _manual(record)
    rows = process_snapshot()
    root = next((row for row in rows if row["pid"] == pid), None)
    if root is None or pid == os.getpid():
        raise runtime.CutoverRejected("legacy_pid_not_observed")
    observed = process_tree(rows, [pid])
    deadline = time.monotonic() + DRAIN_LIMIT
    print("waiting_for_legacy_queue_drain", file=sys.stderr, flush=True)
    drained = False
    while time.monotonic() < deadline:
        report = index_tasks.preflight()
        live = process_snapshot()
        identities = {(row["pid"], row["started"]) for row in live}
        live_roots = [row["pid"] for row in observed if (row["pid"], row["started"]) in identities]
        if not live_roots:
            if not drained or not _drained(report):
                raise runtime.CutoverRejected("legacy_exited_before_drain")
            return {**record, "previous_worker": "legacy", "data_dir": str(db.DATA.resolve()), "pid": pid,
                    "process_started_at": root["started"], "process_tree": observed, "exited": True,
                    "queued": report["queued"], "indexing": report["indexing"], "recorded_at_utc": int(time.time())}
        seen = {(row["pid"], row["started"]) for row in observed}
        observed.extend(row for row in process_tree(live, live_roots) if (row["pid"], row["started"]) not in seen)
        if _drained(report) and not drained:
            drained = True
            print("legacy_queue_drained_stop_service_gracefully", file=sys.stderr, flush=True)
        time.sleep(1)
    raise runtime.CutoverRejected("legacy_drain_timeout")


def manifest(directory):
    if not directory.is_dir():
        raise runtime.CutoverRejected("snapshot_directory_missing")
    entries = []
    for path in sorted(directory.rglob("*")):
        if (path.is_symlink() or getattr(path, "is_junction", lambda: False)()
                or not path.resolve().is_relative_to(directory)):
            raise runtime.CutoverRejected("snapshot_contains_external_path")
        # A read-only SQLite WAL reader can create these transient sidecars.
        # A nonempty WAL is durable state and remains part of the snapshot.
        if (path in (directory / runtime.LOCK_NAME, directory / "app.sqlite3-shm")
                or (path == directory / "app.sqlite3-wal" and path.stat().st_size == 0)):
            continue
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as source:
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(block)
            entries.append((path.relative_to(directory).as_posix(), digest.hexdigest()))
    return hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode()).hexdigest()


def _isolated_paths(backup, restore, root):
    live = db.DATA.resolve()
    def overlap(a, b):
        return a.is_relative_to(b) or b.is_relative_to(a)
    if (not root.is_dir() or restore == root or not restore.is_relative_to(root)
            or overlap(live, root) or overlap(live, backup) or overlap(backup, root)
            or restore.exists()):
        raise runtime.CutoverRejected("restore_not_isolated")


def _verify_restored(restore):
    with readonly(restore / "app.sqlite3") as connection:
        if (connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise runtime.CutoverRejected("backup_sqlite_integrity_failed")
        try:
            return vector_integrity.verify_sql_snapshot(connection)
        except ValueError as error:
            raise runtime.CutoverRejected(str(error)) from error


def verify_backup(backup, restore, root, stop):
    backup, restore, root = (path.resolve() for path in (backup, restore, root))
    _isolated_paths(backup, restore, root)
    if not (backup / "app.sqlite3").is_file():
        raise runtime.CutoverRejected("backup_missing_components")
    with runtime.worker_lock():
        validate_stop(stop)
        expected = manifest(backup)
        if manifest(db.DATA.resolve()) != expected:
            raise runtime.CutoverRejected("backup_source_point_mismatch")
        shutil.copytree(backup, restore)
        if manifest(restore) != expected or manifest(backup) != expected:
            raise runtime.CutoverRejected("backup_restore_copy_mismatch")
        docs, chunks, fingerprint = _verify_restored(restore)
    return {"restore_verified": True, "data_dir": str(db.DATA.resolve()), "backup": str(backup),
            "restore": str(restore), "manifest": expected, "ready_documents": docs, "verified_chunks": chunks,
            "vector_backend": "qdrant", "qdrant_payload_sha256": fingerprint}


def _require_fresh_table(connection):
    for table in ("document_index_tasks", "document_index_attempts"):
        if (connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                and connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()):
            raise runtime.CutoverRejected("unexpected_tasks_from_legacy_worker")


def preflight(stop):
    validate_stop(stop)
    with readonly(db.DATA / "app.sqlite3") as connection:
        report = index_tasks.preflight(connection)
        active = runtime.committed_cutover(connection)
        if active:
            return {"committed": True, "apply_id": active["apply_id"], "action": "start_or_restore_backup"}
        if report["cutover_blocked"] or not all(report["ledger_tables"].values()) or not _drained(report):
            raise runtime.CutoverRejected("cutover_preflight_blocked")
        _require_fresh_table(connection)
    return {**report, "legacy_stopped": True, "committed": False}


def apply(stop, backup):
    with runtime.worker_lock():
        return _apply_locked(stop, backup)


def _apply_locked(stop, backup, *, initialize_schema=False):
    """Apply under the data-directory lock. Automatic startup can migrate in the same commit."""
    if stop is None:
        raise runtime.CutoverRejected("stop_record_required")
    with readonly(db.DATA / "app.sqlite3") as connection:
        if runtime.committed_cutover(connection):
            raise runtime.CutoverRejected("already_applied_use_start_or_restore_backup")
        validate_stop(stop)
        report = index_tasks.preflight(connection)
        if (report["cutover_blocked"] or not _drained(report)
                or (not initialize_schema and not all(report["ledger_tables"].values()))):
            raise runtime.CutoverRejected("cutover_preflight_blocked")
        _require_fresh_table(connection)
    if (not isinstance(backup, dict) or backup.get("restore_verified") is not True
            or backup.get("data_dir") != str(db.DATA.resolve()) or backup.get("vector_backend") != "qdrant"
            or not isinstance(backup.get("backup"), str) or not isinstance(backup.get("manifest"), str)
            or manifest(Path(backup["backup"]).resolve()) != backup["manifest"]
            or manifest(db.DATA.resolve()) != backup["manifest"]):
        raise runtime.CutoverRejected("verified_backup_required")
    if _verify_restored(db.DATA.resolve())[2] != backup.get("qdrant_payload_sha256"):
        raise runtime.CutoverRejected("verified_qdrant_snapshot_changed")
    if initialize_schema:
        return db.init(after_schema=lambda connection: _register(connection, stop, backup))
    with db.connect() as connection, freshness.write_transaction(connection):
        return _register(connection, stop, backup)


def _register(connection, stop, backup):
    if runtime.committed_cutover(connection):
        raise runtime.CutoverRejected("already_applied_use_start_or_restore_backup")
    validate_stop(stop)
    report = index_tasks.preflight(connection)
    if report["cutover_blocked"] or not all(report["ledger_tables"].values()) or not _drained(report):
        raise runtime.CutoverRejected("cutover_preflight_blocked")
    _require_fresh_table(connection)
    # Take over still-hidden legacy documents without allocating a visibility change.
    pending = connection.execute("""
        SELECT d.id,d.kb_id FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
        WHERE d.status='ready' AND d.source_indexed=0 AND k.tenant_id='local' AND k.deleting=0
        ORDER BY d.id
    """).fetchall()
    for document_id, kb_id in pending:
        connection.execute("UPDATE documents SET status='queued' WHERE id=?", (document_id,))
        index_publish.enqueue(connection, kb_id=kb_id, document_id=document_id, purpose="legacy_takeover")
    connection.execute("""
        CREATE TABLE index_cutover_state(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), apply_id TEXT NOT NULL,
            data_dir TEXT NOT NULL, legacy_processes TEXT NOT NULL, backup_manifest TEXT NOT NULL,
            committed_at TEXT NOT NULL)
    """)
    apply_id = uuid4().hex
    connection.execute("""
        INSERT INTO index_cutover_state VALUES(1,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    """, (apply_id, str(db.DATA.resolve()), json.dumps(stop["process_tree"]), backup["manifest"]))
    return {"committed": True, "apply_id": apply_id, "registered": len(pending), "lease_wait": 0}


def start(apply_id, port):
    record = runtime.check_start("new", apply_id)
    check_stopped(json.loads(record["legacy_processes"]))
    env = {name: value for name, value in os.environ.items()
           if name.upper() not in {"CUTOVER_MODE", "CUTOVER_APPLY_ID", "KB_DATA_DIR", "WEB_CONCURRENCY"}}
    env.update(CUTOVER_MODE="new", CUTOVER_APPLY_ID=apply_id, KB_DATA_DIR=str(db.DATA.resolve()))
    # The child takes the lock and repeats all startup checks before db.init.
    argv = [sys.executable, "-m", "uvicorn", "main:app", "--app-dir", str(Path(__file__).resolve().parent),
            "--host", "127.0.0.1", "--port", str(port), "--workers", "1"]
    return subprocess.run(argv, env=env, shell=False).returncode


def read_record(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_record(path, record):
    # Readable by the operator, stored outside the application data directory.
    target = path.resolve()
    if target.is_relative_to(db.DATA.resolve()):
        raise runtime.CutoverRejected("record_must_be_outside_live_data")
    with target.open("x", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Single-host managed indexing cutover")
    commands = parser.add_subparsers(dest="command", required=True)
    stop = commands.add_parser("record-stop")
    identity = stop.add_mutually_exclusive_group(required=True)
    identity.add_argument("--legacy-pid", type=int)
    identity.add_argument("--refresh", type=Path, help="Re-inspect a previously captured process tree with fresh manual evidence")
    stop.add_argument("--manual-verification", required=True, choices=MANUAL_METHODS)
    stop.add_argument("--manual-verification-note", default="")
    stop.add_argument("--remote-host", action="append", default=[])
    stop.add_argument("--output", required=True, type=Path)
    check = commands.add_parser("preflight")
    verify = commands.add_parser("verify-backup")
    register = commands.add_parser("apply")
    for command in (check, verify, register):
        command.add_argument("--legacy-stop-record", required=True, type=Path)
    verify.add_argument("--backup", required=True, type=Path)
    verify.add_argument("--restore-dir", required=True, type=Path)
    verify.add_argument("--isolation-root", required=True, type=Path)
    verify.add_argument("--output", required=True, type=Path)
    register.add_argument("--verified-backup", required=True, type=Path)
    launch = commands.add_parser("start")
    launch.add_argument("--apply-record", required=True)
    launch.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    try:
        if args.command == "record-stop":
            if args.refresh is None:
                record = record_stop(args.legacy_pid, args.manual_verification, args.manual_verification_note, args.remote_host)
            else:
                original = read_record(args.refresh)
                validate_stop(original, require_fresh=False)
                if not args.manual_verification_note.strip() or not _drained(index_tasks.preflight()):
                    raise runtime.CutoverRejected("fresh_manual_drain_verification_required")
                record = {**original, "recorded_at_utc": int(time.time()),
                          "manual_verification": args.manual_verification,
                          "manual_verification_note": args.manual_verification_note, "remote_hosts": args.remote_host}
                validate_stop(record)
            write_record(args.output, record)
            result = {"legacy_stopped": True, "queued": 0, "indexing": 0}
        elif args.command == "preflight":
            result = preflight(read_record(args.legacy_stop_record))
        elif args.command == "verify-backup":
            result = verify_backup(args.backup, args.restore_dir, args.isolation_root, read_record(args.legacy_stop_record))
            write_record(args.output, result)
        elif args.command == "apply":
            result = apply(read_record(args.legacy_stop_record), read_record(args.verified_backup))
        else:
            return start(args.apply_record, args.port)
    except runtime.CutoverRejected as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError, ApiException) as exc:
        print(json.dumps({"ok": False, "error": "cutover_operation_failed", "type": type(exc).__name__}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Restart the native Qdrant single-write service after draining."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

import httpx
from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / '.env'
STATE = ROOT / 'backend/data/.vector-read-service.json'
LOG_DIR = ROOT / 'deploy'
HOST, PORT = '127.0.0.1', 8000


def _ps(code):
    # PowerShell 5 otherwise emits the Windows code page into redirected pipes.
    code = '[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);' + code
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', code],
                            capture_output=True, text=True, encoding='utf-8', check=True)
    return json.loads(result.stdout) if result.stdout.strip() else None


def process_info(pid):
    if os.name == 'nt':
        return _ps(f"$serviceProcess=Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
                   "if($serviceProcess){@{pid=[int]$serviceProcess.ProcessId;"
                   "started=$serviceProcess.CreationDate.ToUniversalTime().Ticks.ToString();"
                   "rss_bytes=[long]$serviceProcess.WorkingSetSize;"
                   "command=$serviceProcess.CommandLine}|ConvertTo-Json -Compress}")
    path = Path('/proc') / str(pid)
    if not path.exists():
        return None
    return dict(pid=pid, started=(path / 'stat').read_text().rsplit(')', 1)[1].split()[19],
                rss_bytes=int((path / 'statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE'),
                command=(path / 'cmdline').read_bytes().decode().replace('\0', ' '))


def _listener():
    return _ps(f"$listeners=@(Get-NetTCPConnection -State Listen -LocalPort {PORT} -ErrorAction SilentlyContinue);"
               "if($listeners){[int]$listeners[0].OwningProcess|ConvertTo-Json}")


def _config():
    return {key: value for key, value in dotenv_values(ENV_FILE).items() if value is not None}


def inventory():
    config = _config()
    if config.get('KB_SQL_BACKEND', 'sqlite') != 'sqlite':
        raise ValueError('native_controller_requires_sqlite; use the Docker deployment restart for MySQL')
    directory = Path(config.get('KB_DATA_DIR', ROOT / 'backend/data')).resolve()
    with sqlite3.connect((directory / 'app.sqlite3').as_uri() + '?mode=ro', uri=True) as connection:
        return dict(ready_documents=connection.execute("SELECT count(*) FROM documents WHERE status='ready' AND source_indexed=1").fetchone()[0],
                    busy_documents=connection.execute("SELECT count(*) FROM documents WHERE status IN ('queued','indexing','deleting')").fetchone()[0],
                    streaming_messages=connection.execute("SELECT count(*) FROM messages WHERE status='streaming'").fetchone()[0],
                    pending_sync_failures=connection.execute('SELECT count(*) FROM vector_sync_failures WHERE synced_at IS NULL').fetchone()[0])


def stop():
    if not STATE.exists():
        if os.name == 'nt' and _listener():
            raise RuntimeError('unmanaged_backend_listener; refusing to stop an unrelated process')
        return
    state = json.loads(STATE.read_text(encoding='utf-8'))
    if state['project_root'] != str(ROOT):
        raise RuntimeError('backend_process_owner_mismatch')
    current = process_info(state['server']['pid'])
    if current is None:
        return
    expected = state['server']
    if (current['started'] != expected['started'] or '--app-dir' not in current['command']
            or str(ROOT / 'backend').replace('/', '\\').lower() not in current['command'].replace('/', '\\').lower()):
        raise RuntimeError('backend_process_identity_changed')
    deadline = time.monotonic() + 90
    while True:
        counts = inventory()
        if not counts['busy_documents'] and not counts['streaming_messages']:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError('backend_not_drained; config and service left unchanged')
        time.sleep(.2)
    os.kill(expected['pid'], signal.SIGTERM)
    if state['launcher_pid'] != expected['pid']:
        launcher = process_info(state['launcher_pid'])
        if launcher and launcher['started'] == state['launcher_started']:
            os.kill(state['launcher_pid'], signal.SIGTERM)
    deadline = time.monotonic() + 15
    while process_info(expected['pid']) is not None:
        if time.monotonic() >= deadline:
            raise RuntimeError('backend_process_did_not_stop')
        time.sleep(.1)


def start(backend='qdrant', *, cache_override=None):
    if backend != 'qdrant':
        raise ValueError('unsupported_vector_backend')
    write_mode = 'backend'
    config = _config()
    environment = {**os.environ, **config, 'VECTOR_BACKEND': backend, 'VECTOR_WRITE_MODE': write_mode}
    if cache_override is not None:
        environment['KB_CACHE_ENABLED'] = 'true' if cache_override else 'false'
    executable = ROOT / '.venv/Scripts/python.exe' if os.name == 'nt' else Path(sys.executable)
    command = [str(executable), '-m', 'uvicorn', 'main:app', '--app-dir', str(ROOT / 'backend'),
               '--host', HOST, '--port', str(PORT)]
    LOG_DIR.mkdir(exist_ok=True)
    with (LOG_DIR / 'vector-backend.out.log').open('ab') as output, (LOG_DIR / 'vector-backend.err.log').open('ab') as error:
        process = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=output, stderr=error,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0, start_new_session=os.name != 'nt')
    launcher = process_info(process.pid)
    server = None
    deadline = time.monotonic() + 70
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('backend_start_failed; inspect deploy/vector-backend.err.log')
        try:
            response = httpx.get(f'http://{HOST}:{PORT}/healthz', timeout=2)
            if response.status_code == 200:
                first_health_200_at = datetime.now(timezone.utc).isoformat()
                server = process_info(_listener() if os.name == 'nt' else process.pid)
                break
        except httpx.HTTPError:
            pass
        time.sleep(.2)
    if server is None:
        process.terminate()
        raise RuntimeError('backend_start_timeout')
    state = dict(project_root=str(ROOT), launcher_pid=process.pid, launcher_started=launcher['started'], server=server,
                 read_backend=backend, write_mode=write_mode, cache_override=cache_override,
                 first_health_200_at=first_health_200_at,
                 started_at=datetime.now(timezone.utc).isoformat())
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
    return state


def switch(backend='qdrant', *, cache_override=None):
    if backend != 'qdrant':
        raise ValueError('unsupported_vector_backend')
    if inventory()['pending_sync_failures']:
        raise RuntimeError('pending_vector_sync_failures')
    started = time.monotonic()
    stop()
    before = inventory()
    set_key(ENV_FILE, 'VECTOR_BACKEND', 'qdrant', quote_mode='never')
    set_key(ENV_FILE, 'VECTOR_WRITE_MODE', 'backend', quote_mode='never')
    state = start(cache_override=cache_override)
    after = inventory()
    if after['ready_documents'] != before['ready_documents']:
        raise RuntimeError('ready_document_count_changed_during_restart')
    return dict(read_backend='qdrant', write_mode='backend', elapsed_seconds=round(time.monotonic() - started, 3),
                first_health_200_at=state['first_health_200_at'], health_status=200, before=before, after=after,
                server_pid=state['server']['pid'], completed_at=datetime.now(timezone.utc).isoformat())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('backend', nargs='?', default='qdrant', choices=['qdrant'])
    args = parser.parse_args(argv)
    try:
        result = switch(args.backend)
    except Exception as error:
        print(json.dumps(dict(ok=False, error=type(error).__name__ + ': ' + str(error)), ensure_ascii=False))
        return 1
    print(json.dumps(dict(ok=True, **result), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

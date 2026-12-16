"""Read existing Q&A telemetry and, optionally, a running worker's switch evidence."""
import argparse
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PARAGRAPH = 'KB_EVIDENCE_PARAGRAPH_OPTIONS'
BUDGET = 'KB_EVIDENCE_DYNAMIC_BUDGET'
V2 = 'KB_CONFIDENCE_V2_ENABLED'
GUARD = 'KB_TEMPORAL_PUBLICATION_GUARD_ENABLED'
SUBJECT = 'KB_SUBJECT_BINDING_ENABLED'
TEMPORAL = 'KB_TEMPORAL_APPLICABILITY_ENABLED'
FIELD = 'KB_FIELD_BINDING_ENABLED'
RERANK = 'KB_SEMANTIC_RERANK_ENABLED'
COVERAGE = 'KB_SEMANTIC_COVERAGE_ENABLED'

EXPECTED = {PARAGRAPH: True, BUDGET: True, V2: True, GUARD: True, SUBJECT: True,
            TEMPORAL: True, FIELD: True, RERANK: False, COVERAGE: False}
SIGNALS = {V2: 'gate_policy', GUARD: 'temporal_guard', SUBJECT: 'subject_binding',
           TEMPORAL: 'temporal_applicability', FIELD: 'field_binding'}
WORKER_ONLY = (PARAGRAPH, BUDGET, RERANK, COVERAGE)


class ProbeError(Exception):
    pass


def expected_version(switches):
    for enabled, version in (
        (switches[FIELD], 'confidence-v15-field-binding'),
        (switches[TEMPORAL], 'confidence-v14-temporal-applicability'),
        (switches[SUBJECT], 'confidence-v13-subject-binding'),
        (switches[V2] and switches[GUARD], 'confidence-v12-temporal-publication'),
        (switches[V2], 'confidence-v11-tiered-evidence-mean'),
    ):
        if enabled:
            return version
    return 'confidence-v10-contextual-coverage'


def assess(event, flags=None, *, disabled=(), require_all=False):
    switches = {name: value and name not in disabled for name, value in EXPECTED.items()}
    version = expected_version(switches)
    signals = event.get('signals')
    if event.get('state') != 'scored' or not isinstance(signals, dict):
        raise ProbeError('指定问答没有已评分的 confidence_events 记录')
    reasons = event.get('reason_codes')
    if not isinstance(reasons, list) or 'cache_reuse' in reasons:
        raise ProbeError('请选择新生成的已评分问答；缓存复用记录不可作为本次证据')
    checks = {}
    for name, desired in switches.items():
        signal = SIGNALS.get(name)
        configured = (flags or {}).get(name)
        effective = desired if name != GUARD else desired and switches[V2]
        if signal:
            actual = isinstance(signals.get(signal), dict)
            status = 'pass' if actual == effective else 'mismatch'
            source = f'confidence_events.signals.{signal}'
        else:
            actual = configured
            status = 'unverified' if configured is None else 'pass' if configured is desired else 'mismatch'
            source = 'worker_flags' if configured is not None else None
        if configured is not None and configured is not desired:
            status = 'mismatch'
        checks[name] = dict(expected=desired, expected_effective=effective, observed=actual,
                            worker_observed=configured, source=source, status=status)
    differences = [name for name, check in checks.items() if check['status'] == 'mismatch']
    if event.get('rule_version') != version:
        differences.insert(0, 'rule_version')
    unknown = [name for name, check in checks.items() if check['status'] == 'unverified']
    return dict(ok=not differences and not (require_all and unknown), fully_verified=not differences and not unknown,
                require_all=require_all, event={name:event.get(name) for name in
                    ('id', 'conversation_id', 'message_id', 'created_at')},
                rule_version=dict(expected=version, observed=event.get('rule_version')),
                signals_present=[signal for signal in SIGNALS.values() if isinstance(signals.get(signal), dict)],
                differences=differences, unverified=unknown, switches=checks)


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed
    except (ValueError, TypeError):
        pass
    raise ProbeError('时间须使用带时区的 ISO 8601 格式')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_event(base_url, token, conversation, answer, since):
    parts = urlsplit(base_url)
    if (parts.scheme not in {'https', 'http'} or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment):
        raise ProbeError('无效的实例 URL')
    opener = build_opener(NoRedirect)
    for offset in range(0, 1001, 100):
        params = urlencode(dict(from_time=since.isoformat(), limit=100, offset=offset))
        url = base_url.rstrip('/') + '/api/admin/confidence?' + params
        request = Request(url, headers={'Authorization': 'Bearer '+token, 'Accept': 'application/json'}, method='GET')
        with opener.open(request, timeout=15) as response:
            data = json.load(response)
        if not isinstance(data, dict) or not isinstance(data.get('items'), list):
            raise ProbeError('置信度接口返回格式无效')
        for event in data['items']:
            if not isinstance(event, dict):
                raise ProbeError('置信度接口返回了无效记录')
            if event.get('conversation_id') == conversation and str(event.get('message_id')) == str(answer):
                if timestamp(event.get('created_at')) < since:
                    raise ProbeError('指定置信记录早于本次检查起点')
                return event
        if data.get('has_more') is not True:
            break
    raise ProbeError('未找到指定的新问答置信记录；核对会话、回答 ID 和时间')


def worker_flags(backend_dir):
    """Use the same image/configuration as its lone Uvicorn worker, without importing the app."""
    if (backend_dir.parent/'.env').exists():
        raise ProbeError('检测到 worker 进程内 dotenv 文件；无法仅凭启动环境确认当前开关')
    workers = []
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            args = (proc/'cmdline').read_bytes().split(b'\0')
        except (FileNotFoundError, PermissionError):
            continue
        if (b'main:app' in args and (b'uvicorn' in args or Path(os.fsdecode(args[0])).name == 'uvicorn')
                and Path(os.fsdecode(args[0])).name.startswith(('python', 'uvicorn'))):
            workers.append(proc)
    if len(workers) != 1:
        raise ProbeError('未识别到唯一 Uvicorn worker；请从目标容器内取证')
    proc, = workers
    entries = (proc/'environ').read_bytes().split(b'\0')
    start_env = dict(os.fsdecode(pair).split('=', 1) for pair in entries if b'=' in pair)
    if any(start_env.get(name) != os.environ.get(name) for name in WORKER_ONLY):
        raise ProbeError('核对进程的开关环境与 Uvicorn worker 不一致')
    args = (proc/'cmdline').read_bytes().split(b'\0')
    if (b'--workers' in args and args[args.index(b'--workers')+1] != b'1'
            or b'--workers' not in args and start_env.get('WEB_CONCURRENCY', '1') != '1'):
        raise ProbeError('worker 证据要求单 Uvicorn worker')
    sys.path.insert(0, str(backend_dir))
    try:
        import rag_features
        import semantic_rerank
        if importlib.util.find_spec('semantic_coverage') is not None:
            raise ProbeError('检测到语义覆盖实现；此基线探针无法判断该版本的生效状态')
        flags = {**rag_features.evidence_flags(), RERANK: semantic_rerank.enabled(), COVERAGE: False}
    finally:
        sys.path.pop(0)
    return {'source': 'running_uvicorn_environment', 'pid': int(proc.name), 'flags': flags,
            'semantic_coverage_implementation': 'absent'}


def load_flags(path):
    if path is None:
        return None
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    values = data.get('flags') if isinstance(data, dict) else None
    if (not isinstance(values, dict) or set(values) - EXPECTED.keys()
            or any(type(value) is not bool for value in values.values())):
        raise ProbeError('worker 开关证据必须是只含受支持开关与布尔值的 JSON flags 对象')
    return values


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    audit = commands.add_parser('audit', help='GET the confidence event for an existing turn')
    audit.add_argument('--base-url', required=True)
    audit.add_argument('--conversation-id', required=True)
    audit.add_argument('--answer-id', required=True, type=int)
    audit.add_argument('--since', required=True, help='UTC or timezone-aware start time before the new question')
    audit.add_argument('--runtime-flags', type=Path, help='JSON from the same worker; no .env file')
    audit.add_argument('--require-all', action='store_true', help='fail if any expected switch cannot be observed')
    audit.add_argument('--disabled', action='append', choices=[name for name, value in EXPECTED.items() if value],
                       default=[], help='explicitly check the expected rollback profile')
    worker = commands.add_parser('worker', help='read only the allowed switches within the backend container')
    worker.add_argument('--backend-dir', type=Path, default=Path('/app/backend'))
    args = parser.parse_args(argv)
    try:
        if args.command == 'worker':
            result = worker_flags(args.backend_dir.resolve())
            code = 0
        else:
            token = os.environ.get('PREFLIGHT_TOKEN', '').strip()
            if not token:
                raise ProbeError('请在 PREFLIGHT_TOKEN 中提供已登录的管理员令牌')
            event = fetch_event(args.base_url, token, args.conversation_id, args.answer_id, timestamp(args.since))
            result = assess(event, load_flags(args.runtime_flags),
                            disabled=args.disabled, require_all=args.require_all)
            code = 0 if result['ok'] else 1
    except HTTPError as exc:
        result, code = {'ok':False, 'error':f'置信度读取 HTTP {exc.code}'}, 2
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        result, code = {'ok':False, 'error':type(exc).__name__}, 2
    except ProbeError as exc:
        result, code = {'ok':False, 'error':str(exc)}, 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == '__main__':
    raise SystemExit(main())

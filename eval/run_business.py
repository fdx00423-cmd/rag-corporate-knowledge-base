"""Fresh isolated business-corpus evaluation using the existing HTTP ingest worker.

No gold generation, no dependency installation, no reuse of an existing database,
collection or output. Run --corpus DIR --hash-only before authoring a case file.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import csv
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

from dotenv import dotenv_values
import requests

from dataset_support import document_id
from judgement import citation_match
from prepare import DEFAULT_ACCOUNTS, seed_accounts
from run import metrics as original_metrics, parse_stream

REPO = Path(__file__).resolve().parents[1]
NOTICE = '无 gold 组不产生准确率，不参与任何准确率结论'
EXTENSIONS = {'.pdf', '.docx', '.md', '.markdown', '.txt', '.xlsx'}
HASH_VERSION = 'business-corpus-sha256-v1'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def git_output(*args):
    # Windows drops empty values in explicit subprocess environments. Inherited
    # GIT_CONFIG_COUNT/key/value triples can then be incomplete; provenance reads
    # use the repository's normal config without the host's injected triples.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_CONFIG_')}
    return subprocess.check_output(['git', *args], cwd=REPO, env=env)


def corpus_inventory(root):
    if Path(root).is_symlink():
        raise ValueError('Corpus root symlink refused')
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('corpus must be a directory')
    entries = []
    for path in root.rglob('*'):
        if path.is_symlink():
            raise ValueError('Corpus symlink refused: ' + str(path))
        if path.is_dir():
            continue
        relative = path.relative_to(root).as_posix()
        if path.suffix.lower() not in EXTENSIONS:
            raise ValueError('Unsupported corpus file: ' + relative)
        raw = path.read_bytes()
        if not 0 < len(raw) <= 10 * 1024 * 1024:
            raise ValueError('Empty or over 10 MiB: ' + relative)
        entries.append(dict(path=relative, size=len(raw), sha256=sha(raw)))
    entries.sort(key=lambda item: item['path'].encode('utf-8'))
    if not entries:
        raise ValueError('Empty corpus')
    names = [Path(item['path']).name.casefold() for item in entries]
    if len(names) != len(set(names)):
        raise ValueError('Duplicate basenames refused; rename files before evaluation')
    digest = hashlib.sha256((HASH_VERSION + '\0').encode())
    for item in entries:
        name = item['path'].encode('utf-8')
        raw = (root / item['path']).read_bytes()
        if sha(raw) != item['sha256']:
            raise ValueError('Corpus changed while hashing: ' + item['path'])
        digest.update(len(name).to_bytes(8, 'big'))
        digest.update(name)
        digest.update(len(raw).to_bytes(8, 'big'))
        digest.update(raw)
    return digest.hexdigest(), entries


def validate_accounts(accounts):
    if not isinstance(accounts, dict) or not {'admin', 'public'} <= accounts.keys():
        raise ValueError('emails mapping requires admin and public logins')
    if any(not isinstance(k, str) or not k.strip() or k != k.strip() or len(k) > 80
           or not isinstance(v, str) or not 1 <= len(v) <= 80 or v != v.strip()
           for k, v in accounts.items()):
        raise ValueError('Invalid department/login in emails mapping')
    if len(set(accounts.values())) != len(accounts):
        raise ValueError('Logins must be unique across departments')


def normalize_dataset(data, inventory, accounts):
    """Validate all cases before limiting; gold absence never becomes zero accuracy."""
    validate_accounts(accounts)
    if not isinstance(data, dict) or not isinstance(data.get('id'), str) or not data['id']:
        raise ValueError('Dataset id required')
    if not re.fullmatch('[0-9a-f]{64}', data.get('corpus_sha256', '')):
        raise ValueError('corpus_sha256 required; run --hash-only')
    paths = {item['path'] for item in inventory}
    docs = data.get('documents', [dict(path=p) for p in sorted(paths)])
    if (not isinstance(docs, list) or any(not isinstance(d, dict) for d in docs)
            or len(docs) != len(paths) or {d.get('path') for d in docs} != paths):
        raise ValueError('documents metadata must cover every corpus file exactly once')
    aliases = {}
    metadata = {}
    for doc in docs:
        path = doc['path']
        department = doc.get('department')
        classification = doc.get('classification', 'shared')
        if department is not None and department not in accounts.keys() - {'admin', 'public'}:
            raise ValueError('Unknown document department: ' + str(department))
        if classification not in {'shared', 'restricted'} or (classification == 'restricted' and department is not None):
            raise ValueError('Invalid classification/department: ' + path)
        metadata[path] = dict(doc, classification=classification, department=department)
        if not isinstance(doc.get('aliases', []), list):
            raise ValueError('aliases must be a list: ' + path)
        keys = [path, *doc.get('aliases', [])]
        if data.get('fixture_kb_id'):
            keys.append(document_id(data['fixture_kb_id'], Path(path).name))
        for key in keys:
            if not isinstance(key, str) or (key in aliases and aliases[key] != path):
                raise ValueError('Ambiguous document alias: ' + str(key))
            aliases[key] = path
    def resolve(identity):
        if identity not in aliases:
            raise ValueError('Unknown expected/gold document: ' + str(identity))
        return aliases[identity]
    cases = data.get('cases')
    if not isinstance(cases, list) or not cases:
        raise ValueError('Nonempty cases required')
    normalized, seen = [], set()
    for case in cases:
        ident = case.get('id', '')
        if not isinstance(ident, str) or not re.fullmatch('[A-Za-z0-9_-]{1,100}', ident) or ident in seen:
            raise ValueError('Duplicate/unsafe case id: ' + str(ident))
        seen.add(ident)
        if not isinstance(case.get('question'), str) or not case['question'].strip():
            raise ValueError('Nonempty question required: ' + ident)
        if 'department' not in case and 'expected_department' not in case:
            raise ValueError('department required (null allowed): ' + ident)
        department = case.get('department', case.get('expected_department'))
        if 'department' in case and 'expected_department' in case and department != case['expected_department']:
            raise ValueError('department conflicts with expected_department: ' + ident)
        if department is not None and department not in accounts.keys() - {'admin', 'public'}:
            raise ValueError('Unknown department: ' + str(department) + ' in ' + ident)
        if case.get('expected_action') not in {None, 'answer', 'refuse'}:
            raise ValueError('Invalid expected_action: ' + ident)
        if not isinstance(case.get('category', 'business'), str) or not case.get('category', 'business') or case.get('category') == 'overall':
            raise ValueError('Invalid category: ' + ident)
        expected = [resolve(x) for x in case.get('expected_doc_ids', [])]
        gold = []
        for evidence in case.get('gold_evidence', []):
            path = resolve(evidence['document_id'])
            registered = next(x for x in inventory if x['path'] == path)
            if evidence.get('source_sha256') and registered['sha256'] != evidence['source_sha256']:
                raise ValueError('Gold source SHA mismatch: ' + ident)
            for quote in evidence['supporting_quotes']:
                gold.append(dict(path=path, quote=quote))
        for support in case.get('supporting_quotes', []):
            if isinstance(support, str):
                if len(expected) != 1:
                    raise ValueError('String supporting_quotes need one expected document: ' + ident)
                gold.append(dict(path=expected[0], quote=support))
            elif isinstance(support, dict):
                gold.append(dict(path=resolve(support['document_id']), quote=support['quote']))
            else:
                raise ValueError('Invalid supporting quote: ' + ident)
        if any(not isinstance(g['quote'], str) or not g['quote'].strip() for g in gold):
            raise ValueError('Empty supporting quote: ' + ident)
        if gold and not expected:
            expected = list(dict.fromkeys(g['path'] for g in gold))
        if gold and any(g['path'] not in expected for g in gold) and case.get('expected_action') != 'refuse':
            raise ValueError('Gold source outside expected documents: ' + ident)
        normalized.append(dict(case, department=department, category=case.get('category', 'business'),
                               expected_action=(case.get('expected_action') or 'answer') if gold else None,
                               expected_paths=expected, gold=gold, group='gold' if gold else 'no_gold'))
    if seen & {ident + '-anchor' for ident in seen}:
        raise ValueError('Case id collides with anchor SSE filename')
    return metadata, normalized


def operations(rows):
    latencies = sorted(row['elapsed_ms'] for row in rows)
    return dict(case_count=len(rows), answered=sum(r['action'] == 'answer' for r in rows),
                answer_rate=sum(r['action'] == 'answer' for r in rows) / len(rows),
                citation_count=sum(len(r['answer'].get('citations', [])) for r in rows),
                mean_ms=sum(latencies) / len(rows), p95_ms=latencies[math.ceil(.95 * len(rows)) - 1])


def measured(rows):
    values = operations(rows)
    if all(r['group'] == 'gold' for r in rows):
        # Preserve the existing runner's exact metrics and denominators.
        values.update(original_metrics(rows))
    return values


def report(output, rows, dataset):
    groups = []
    for group in ('all', 'gold', 'no_gold'):
        selected = rows if group == 'all' else [r for r in rows if r['group'] == group]
        if not selected:
            continue
        for category in ['overall', *sorted({r['category'] for r in selected})]:
            subset = selected if category == 'overall' else [r for r in selected if r['category'] == category]
            values = operations(subset) if group == 'all' and any(r['group'] == 'no_gold' for r in rows) else measured(subset)
            groups.append(dict(group=group, category=category, **values))
    dump(output / 'results.json', dict(notice=NOTICE, dataset=dataset['id'], metrics=measured(rows),
                                       groups=groups, cases=rows))
    def write_csv(name, records, fields):
        with (output / name).open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
            writer.writeheader()
            for item in records:
                writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                                 for k, v in item.items()})
    summary_fields = ['group', 'category', 'case_count', 'answered', 'answer_rate', 'citation_count',
                      'mean_ms', 'p95_ms', 'citation_accuracy', 'correct_citations', 'recall_at_5',
                      'refusal_rate', 'refused', 'errors', 'pending', 'expected_refusals', 'positive_cases']
    write_csv('summary.csv', groups, summary_fields)
    flat = []
    for row in rows:
        item = {k: row[k] for k in ('id', 'category', 'group', 'department', 'question', 'action', 'elapsed_ms')}
        item['citation_count'] = len(row['answer'].get('citations', []))
        if row['group'] == 'gold':
            checks = row['citation_checks']
            item.update(expected_action=row['expected_action'], recall_at_5=row['recall_at_5'],
                        correct_citations=sum(c['correct'] for c in checks),
                        citation_accuracy=sum(c['correct'] for c in checks) / len(checks) if checks else None)
        flat.append(item)
    write_csv('cases.csv', flat, ['id', 'category', 'group', 'department', 'question', 'action',
              'elapsed_ms', 'citation_count', 'expected_action', 'recall_at_5', 'correct_citations', 'citation_accuracy'])
    audit = [dict(case_id=r['id'], **c) for r in rows if r['group'] == 'gold' for c in r['citation_checks']]
    write_csv('citation-audit.csv', audit, ['case_id', 'number', 'document_id', 'source_path', 'excerpt',
              'locator', 'source_status', 'source_match', 'verified', 'gold_match', 'semantic_points', 'correct'])
    (output / 'README.md').write_text('# 业务盘评估报告\n\n> **' + NOTICE + '**\n\n'
        '无 gold 题只能回答“答没答”，不能回答“答得对不对”；请先补支持原文。\n\n'
        'summary.csv 中留空的准确率表示未评估；all 混合组不计算准确率。'
        '逐题原始证据见 sse/ 与 evidence/，批次状态和指纹见 manifest.json。\n', encoding='utf-8')


def sql(database, query, params=()):
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(query, params)]


def wait_documents(database, kb_id, expected_count, timeout, server):
    deadline = time.monotonic() + timeout
    while True:
        states = sql(database, 'SELECT id,status,error,chunk_count,source_indexed FROM documents WHERE kb_id=?', (kb_id,))
        failed = [d for d in states if d['status'] == 'failed']
        if failed:
            raise RuntimeError('Documents failed indexing: ' + json.dumps(failed, ensure_ascii=False))
        if len(states) == expected_count and all(d['status'] == 'ready' and d['source_indexed'] for d in states):
            return states
        if server.poll() is not None:
            raise RuntimeError('Backend exited during ingest')
        if time.monotonic() >= deadline:
            raise TimeoutError('Documents not ready: ' + json.dumps(states, ensure_ascii=False))
        time.sleep(.5)


def loopback_url(value):
    parsed = urlsplit(value)
    if parsed.scheme != 'http' or parsed.username or parsed.password or parsed.path not in {'', '/'} or parsed.query or parsed.fragment:
        raise ValueError('--url must be a plain loopback HTTP origin')
    if parsed.hostname != 'localhost' and not ipaddress.ip_address(parsed.hostname).is_loopback:
        raise ValueError('--url must be loopback; runner starts its own isolated backend')
    return parsed.hostname, parsed.port or 80


def runtime_environment(directory, collection, password):
    values = {} if os.getenv('PYTHON_DOTENV_DISABLED') == '1' else dotenv_values(REPO / '.env')
    env = {k: v for k, v in {**values, **os.environ}.items() if v is not None}
    env.update(KB_DATA_DIR=str(directory), QDRANT_COLLECTION_NAME=collection,
               KB_SQL_BACKEND='sqlite', JWT_SECRET=secrets.token_hex(32), EVAL_PASSWORD=password,
               PYTHONUTF8='1', PYTHON_DOTENV_DISABLED='1')
    if not env.get('QDRANT_URL'):
        raise ValueError('QDRANT_URL must identify an existing local/private Qdrant service')
    return env


def model_fingerprint(session, env):
    result = {}
    for kind in ('CHAT', 'EMBED'):
        name = env.get(kind + '_MODEL')
        base = env.get(kind + '_BASE_URL') or env.get('MODEL_BASE_URL')
        if not name or not base:
            raise ValueError(kind + ' model name/base URL required')
        endpoint = urlsplit(base)
        host = '[' + endpoint.hostname + ']' if ':' in endpoint.hostname else endpoint.hostname
        origin = f'{endpoint.scheme}://{host}' + (f':{endpoint.port}' if endpoint.port else '')
        identity = dict(model=name, base_url=origin + endpoint.path)
        # Ollama fingerprints are file digests, not just model display names.
        if endpoint.hostname in {'localhost', '127.0.0.1', '::1'}:
            try:
                response = session.get(origin + '/api/tags', timeout=10)
                response.raise_for_status()
                match = next((m for m in response.json()['models'] if m['name'] == name), None)
                if match:
                    identity['digest'] = match['digest']
                else:
                    identity['unavailable_reason'] = 'model not in local Ollama catalog'
            except (requests.RequestException, ValueError, KeyError):
                identity['unavailable_reason'] = 'provider does not expose local Ollama digests'
        else:
            identity['unavailable_reason'] = 'provider file digest not available; model name is not an immutable fingerprint'
        result[kind.lower()] = identity
    return result


def query_turn(session, url, database, token, kb_id, ident, question, output, timeout, conversation=None):
    headers = {'Authorization': 'Bearer ' + token}
    if conversation is None:
        response = session.post(url + '/api/conversations', headers=headers, json={'kb_id': kb_id}, timeout=timeout)
        response.raise_for_status()
        conversation = response.json()['id']
    start = time.perf_counter_ns()
    response = session.post(url + f'/api/conversations/{conversation}/stream', headers=headers,
                            json={'content': question}, stream=True, timeout=timeout)
    raw_path = output / 'sse' / (ident + '.sse')
    # Persist bytes as they arrive, including partial evidence on transport errors.
    with response, raw_path.open('wb') as stream:
        for block in response.iter_content(chunk_size=4096):
            stream.write(block)
            stream.flush()
    elapsed = (time.perf_counter_ns() - start) / 1_000_000
    raw = raw_path.read_bytes()
    response.raise_for_status()
    outcome = parse_stream(raw)
    if not any(e['type'] in {'done', 'interrupted', 'error'} for e in outcome['events']):
        raise RuntimeError('SSE missing terminal event: ' + ident)
    message_id = outcome['answer_id']
    traces = sql(database, 'SELECT trace FROM retrieval_traces WHERE conversation_id=? AND answer_message_id=?',
                 (conversation, message_id))
    events = sql(database, 'SELECT * FROM confidence_events WHERE conversation_id=? AND message_id=?',
                 (conversation, message_id))
    for event in events:
        for key in ('signals', 'reason_codes', 'thresholds'):
            if key in event and isinstance(event[key], str):
                event[key] = json.loads(event[key])
    source_checks = []
    for cite in outcome['answer'].get('citations', []):
        check = session.get(url + f"/api/conversations/{conversation}/messages/{outcome['answer']['id']}/citations/{cite['number']}",
                            headers=headers, timeout=timeout)
        body = check.json()
        source_checks.append(dict(**cite, source_status=check.status_code, source_match=body.get('match'),
                                  verified=check.status_code == 200 and body.get('match') == cite['excerpt'],
                                  source_response=body))
    row = dict(id=ident, question=question, conversation_id=conversation, http_status=response.status_code,
               elapsed_ms=elapsed, sse_sha256=sha(raw), trace=json.loads(traces[0]['trace']) if traces else {},
               confidence_events=events, confidence_event=events[0] if events else {},
               citation_verifications=source_checks, **outcome)
    dump(output / 'evidence' / (ident + '.json'), row)
    return row


def score_row(row, case, mapping):
    reverse = {identity: path for path, identity in mapping.items()}
    ranked = sorted([c for c in row['trace'].get('recalled', []) if c.get('rerank_rank') is not None],
                    key=lambda c: c['rerank_rank'])
    top5 = list(dict.fromkeys(c['document_id'] for c in ranked[:5]))
    row.update(group=case['group'], category=case['category'], department=case['department'],
               expected_answer_points=case.get('expected_answer_points', []), notes=case.get('notes'), top5_doc_ids=top5)
    if case['group'] != 'gold':
        return row
    expected = [mapping[p] for p in case['expected_paths']]
    rubric = dict(case, expected_doc_ids=expected, gold_evidence=[dict(document_id=mapping[g['path']],
                  supporting_quotes=[g['quote']]) for g in case['gold']])
    checks = []
    for source in row['citation_verifications']:
        relevant, points = citation_match(rubric, source['document_id'], source['excerpt'])
        check = {k: v for k, v in source.items() if k != 'source_response'}
        checks.append(dict(check, source_path=reverse.get(source['document_id']), gold_match=relevant,
                           semantic_points=points, correct=source['verified'] and relevant))
    row.update(expected_action=case['expected_action'], expected_doc_ids=expected, citation_checks=checks,
               recall_at_5=len(set(expected) & set(top5)) / len(set(expected)) if expected else None)
    return row


def run(args):
    root = args.corpus.resolve()
    corpus_hash, inventory = corpus_inventory(root)
    if args.hash_only:
        print(json.dumps(dict(hash_version=HASH_VERSION, corpus_sha256=corpus_hash, files=inventory), ensure_ascii=False))
        return
    if not all((args.cases, args.output, args.db, args.url)):
        raise ValueError('--cases, --output, --db and --url are required unless --hash-only')
    raw_cases = args.cases.read_bytes()
    data = json.loads(raw_cases.decode('utf-8-sig'))
    accounts = json.loads(args.emails.read_text(encoding='utf-8-sig')) if args.emails else dict(DEFAULT_ACCOUNTS)
    metadata, cases = normalize_dataset(data, inventory, accounts)
    if data['corpus_sha256'] != corpus_hash:
        raise ValueError('corpus_sha256 mismatch; update corpus/case version deliberately, not silently')
    if args.limit is not None:
        if args.limit < 1:
            raise ValueError('--limit must be positive')
        cases = cases[:args.limit]
    if args.ready_timeout <= 0 or args.request_timeout <= 0:
        raise ValueError('Timeouts must be positive')
    password = args.password or os.environ.get('EVAL_PASSWORD', '')
    if not 12 <= len(password) <= 256:
        raise ValueError('EVAL_PASSWORD/--password must contain 12–256 characters')
    database, output = args.db.resolve(), args.output.resolve()
    directory = database.parent
    if database.name != 'app.sqlite3' or directory == (REPO / 'backend/data').resolve():
        raise ValueError('--db must be app.sqlite3 in a fresh isolated directory')
    if output == directory or output.is_relative_to(directory) or directory.is_relative_to(output):
        raise ValueError('output and data directories must be separate')
    if any(p.is_relative_to(root) for p in (output, directory)):
        raise ValueError('Output/data must be outside corpus')
    if output.exists() or directory.exists():
        raise FileExistsError('Existing output/data directory refused; use a new batch')
    host, port = loopback_url(args.url)
    with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET) as probe:
        probe.bind((host, port))
    collection = 'eval_business_' + uuid.uuid4().hex
    kb_id = 'kb_business_' + uuid.uuid4().hex
    env = runtime_environment(directory, collection, password)
    # Import existing database/ingest modules only after isolating their environment.
    os.environ.update(env)
    sys.path.insert(0, str(REPO / 'backend'))
    import db
    import qdrant_connection
    with qdrant_connection.client() as client:
        if client.collection_exists(collection):
            raise FileExistsError('Existing Qdrant collection refused')
    output.mkdir(parents=True)
    (output / 'sse').mkdir()
    (output / 'evidence').mkdir()
    session = requests.Session()
    session.trust_env = False
    started = time.perf_counter()
    status = git_output('status', '--porcelain=v1')
    source_paths = [Path(__file__), REPO / 'eval/prepare.py', REPO / 'eval/run.py', REPO / 'eval/judgement.py',
                    *sorted((REPO / 'backend').glob('*.py'))]
    manifest = dict(notice=NOTICE, status='running', started_at_utc=datetime.now(timezone.utc).isoformat(),
                    corpus_sha256=corpus_hash, hash_version=HASH_VERSION, corpus_files=inventory,
                    cases_sha256=sha(raw_cases), dataset=data['id'], limit=args.limit,
                    selected_case_ids=[c['id'] for c in cases],
                    head=git_output('rev-parse', 'HEAD').decode().strip(),
                    git_status=status.decode('utf-8', errors='replace').splitlines(),
                    source_sha256={p.relative_to(REPO).as_posix(): sha(p.read_bytes()) for p in source_paths},
                    kb_data_dir=str(directory), db=str(database), collection=collection, kb_id=kb_id,
                    url=args.url, accounts=accounts, document_metadata=metadata, stages={},
                    configuration={k: v for k, v in env.items() if (k.startswith(('KB_', 'RAG_', 'CHAT_', 'EMBED_'))
                                   and not any(word in k for word in ('KEY', 'PASSWORD', 'SECRET', 'TOKEN'))
                                   and not k.endswith('_BASE_URL'))})
    dump(output / 'manifest.json', manifest)
    server = None
    rows = []
    try:
        manifest['models'] = model_fingerprint(session, env)
        if db.DATA != directory:
            raise RuntimeError('Database module does not point to the isolated directory')
        db.init()
        with db.connect() as connection:
            seed_accounts(connection, password, accounts)
            connection.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES(?,?,?,'public')",
                               (kb_id, data['id'], 'Disposable business evaluation fixture'))
        with (output / 'server.log').open('w', encoding='utf-8') as log:
            server = subprocess.Popen([sys.executable, '-B', '-m', 'uvicorn', 'main:app', '--app-dir', str(REPO / 'backend'),
                                       '--host', host, '--port', str(port)], cwd=REPO, env=env,
                                       stdout=log, stderr=subprocess.STDOUT,
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            deadline = time.monotonic() + args.ready_timeout
            while True:
                if server.poll() is not None:
                    raise RuntimeError('Backend exited; inspect server.log')
                try:
                    session.get(args.url.rstrip('/') + '/openapi.json', timeout=2).raise_for_status()
                    break
                except requests.RequestException:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Backend startup timeout')
                    time.sleep(.5)
            url = args.url.rstrip('/')
            tokens = {}
            for department, username in accounts.items():
                response = session.post(url + '/api/auth/login', json={'username': username, 'password': password},
                                        timeout=args.request_timeout)
                response.raise_for_status()
                tokens[department] = response.json()['token']
            mapping = {}
            for item in inventory:
                path, meta = root / item['path'], metadata[item['path']]
                if sha(path.read_bytes()) != item['sha256']:
                    raise ValueError('Corpus changed before upload: ' + item['path'])
                with path.open('rb') as content:
                    response = session.post(url + f'/api/kbs/{kb_id}/documents',
                        headers={'Authorization': 'Bearer ' + tokens['admin']},
                        files={'file': (path.name, content)},
                        data={'classification': meta['classification'], 'department': meta['department'] or ''},
                        timeout=args.request_timeout)
                if response.status_code != 202:
                    raise RuntimeError(f"Upload failed: {item['path']}: {response.status_code} {response.text}")
                mapping[item['path']] = response.json()['id']
            if len(set(mapping.values())) != len(mapping):
                raise ValueError('Upload content deduplication merged sources; remove duplicate content before evaluation')
            manifest['document_ids'] = mapping
            dump(output / 'manifest.json', manifest)
            manifest['document_states'] = wait_documents(database, kb_id, len(mapping), args.ready_timeout, server)
            # Validate literal gold against the product's parsed, normalized stored source.
            import sources
            texts = {}
            for path, identity in mapping.items():
                with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
                    filename, content = connection.execute('SELECT filename,content FROM documents WHERE id=?', (identity,)).fetchone()
                texts[path] = '\n'.join(section.text for section in sources.sections(filename, content))
            for case in cases:
                for gold in case['gold']:
                    if gold['quote'] not in texts[gold['path']]:
                        raise ValueError('Nonliteral supporting quote: ' + case['id'] + ' in ' + gold['path'])
            manifest['stages']['prepare_ingest_ready_seconds'] = time.perf_counter() - started
            dump(output / 'manifest.json', manifest)
            query_start = time.perf_counter()
            for case in cases:
                # Recheck the complete corpus before every question, never silently skip a source.
                states = sql(database, 'SELECT status,source_indexed FROM documents WHERE kb_id=?', (kb_id,))
                if len(states) != len(mapping) or any(d['status'] != 'ready' or not d['source_indexed'] for d in states):
                    raise RuntimeError('Documents no longer ready before ' + case['id'])
                token = tokens[case['department'] or 'public']
                anchor = query_turn(session, url, database, token, kb_id, case['id'] + '-anchor',
                                    case['anchor_question'], output, args.request_timeout) if case.get('anchor_question') else None
                row = query_turn(session, url, database, token, kb_id, case['id'], case['question'], output,
                                 args.request_timeout, anchor['conversation_id'] if anchor else None)
                row['anchor'] = anchor
                score_row(row, case, mapping)
                rows.append(row)
                dump(output / 'evidence' / (case['id'] + '.json'), row)
                report(output, rows, data)
                print(case['id'], row['group'], row['action'], f"{row['elapsed_ms']:.3f}ms", flush=True)
            if corpus_inventory(root)[0] != corpus_hash or sha(args.cases.read_bytes()) != manifest['cases_sha256']:
                raise ValueError('Corpus/cases changed during evaluation; batch invalid')
            manifest['stages']['questions_seconds'] = time.perf_counter() - query_start
            manifest['status'] = 'complete'
    except Exception as error:
        manifest.update(status='failed', error_type=type(error).__name__, error=str(error), completed_case_count=len(rows))
        if database.exists():
            try:
                manifest['document_states'] = sql(database, 'SELECT id,status,error,chunk_count,source_indexed FROM documents WHERE kb_id=?', (kb_id,))
            except sqlite3.Error as state_error:
                manifest['document_states_unavailable'] = type(state_error).__name__
        raise
    finally:
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
        session.close()
        manifest['stages']['total_seconds'] = time.perf_counter() - started
        manifest['finished_at_utc'] = datetime.now(timezone.utc).isoformat()
        dump(output / 'manifest.json', manifest)
    print(json.dumps(measured(rows), ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', type=Path, required=True)
    parser.add_argument('--cases', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--url')
    parser.add_argument('--db', type=Path)
    parser.add_argument('--emails', type=Path)
    parser.add_argument('--password')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--ready-timeout', type=float, default=1800)
    parser.add_argument('--request-timeout', type=float, default=180)
    parser.add_argument('--hash-only', action='store_true')
    args = parser.parse_args()
    try:
        run(args)
    except Exception as error:
        parser.exit(1, f'business evaluation stopped: {type(error).__name__}: {error}\n')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    main()

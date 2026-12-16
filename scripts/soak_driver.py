"""Real HTTP soak traffic; independent sessions, durable receipts, sticky failures.

Local operator tokens use the existing JWT secret/SQL identity, never modify users.
This exercises the full Q&A API, not password login. No embeddings or answers mocked.
"""
import argparse
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import time
from uuid import uuid4

import httpx
import jwt
from dotenv import dotenv_values

import vector_health as health
from vector_soak import write_json, single_instance


def now():
    return health.utc_text(datetime.now(timezone.utc))


def append(path, value):
    with path.open('a', encoding='utf8') as handle:
        handle.write(json.dumps(value, ensure_ascii=False) + '\n')
        handle.flush()
        os.fsync(handle.fileno())


def events(directory):
    from vector_soak_review import read_jsonl
    rows, partial = read_jsonl(directory / 'driver-events.jsonl')
    if partial:
        raise ValueError('driver_event_tail_incomplete; preserve evidence, start a new epoch')
    return rows


def driver_report(directory):
    rows = events(directory)
    failed = [row for row in rows if row.get('success') is not True]
    return dict(ok=bool(rows) and not failed, calls=len(rows), failures=len(failed),
        failure_rate=len(failed)/len(rows) if rows else None,
        qa_success=sum(row.get('operation') == 'qa' and row.get('success') is True for row in rows),
        write_success=sum(row.get('operation') == 'rebuild' and row.get('success') is True for row in rows),
        failed_events=[row['event_id'] for row in failed], workload_source='automated_real_http_not_human_traffic')


def preflight(config):
    endpoint=httpx.URL(config['base_url'])
    if endpoint.host not in {'127.0.0.1','localhost','::1'}:
        raise ValueError('operator_signed_driver_is_loopback_only')
    questions=config.get('questions') or [row for row in json.loads(
        (health.ROOT/'scripts/backend_comparison_cases.json').read_text(encoding='utf8'))
        if row['category'] in {'fact','cross_document'}]
    if not questions or any(not row.get('id') or not row.get('question') for row in questions):
        raise ValueError('fixed_question_set_required')
    compressed = config.get('rules_version') in {'v3', 'v4'}
    if not compressed and (config.get('qa_interval_seconds', 600) <= 0 or config.get('write_interval_seconds', 7200) != 7200):
        raise ValueError('positive_qa_interval_and_two_hour_write_interval_required')
    with health.readonly_sql() as sql:
        user = sql.execute('SELECT id,active,token_version,role FROM users WHERE username=?', (config['username'],)).fetchone()
        temporary = config.get('temporary_kb_id')
        if temporary and sql.execute('SELECT 1 FROM knowledge_bases WHERE id=? AND deleting=0', (temporary,)).fetchone() is None:
            raise ValueError('temporary_soak_fixture_deleted: start a new prepare epoch')
        document = sql.execute('SELECT id,kb_id,status,index_generation FROM documents WHERE id=?', (config['write_document_id'],)).fetchone()
    if not user or not user['active'] or user['role'] != 'admin':
        raise ValueError('active_local_admin_identity_required')
    if not document or document['kb_id'] != config['kb_id'] or document['status'] != 'ready':
        raise ValueError('ready_write_document_in_target_kb_required')
    return questions


def headers(config):
    with health.readonly_sql() as sql:
        user = sql.execute('SELECT id,active,token_version FROM users WHERE username=?', (config['username'],)).fetchone()
    if not user or not user['active']:
        raise ValueError('operator_identity_inactive')
    secret = os.environ.get('JWT_SECRET') or dotenv_values(health.ROOT / '.env').get('JWT_SECRET')
    if not secret:
        raise ValueError('local_jwt_secret_missing')
    token = jwt.encode(dict(sub=str(user['id']), ver=user['token_version'], exp=int(time.time())+600), secret, algorithm='HS256')
    return {'Authorization': 'Bearer ' + token}


def ask(client, config, question):
    auth = headers(config)
    room = client.post('/api/conversations', headers=auth, json={'kb_id': config['kb_id']})
    room.raise_for_status()
    conversation = room.json()['id']
    done = None
    with client.stream('POST', f'/api/conversations/{conversation}/stream', headers=auth,
                       json={'content': question['question']}) as response:
        response.raise_for_status()
        event, data = None, []
        for line in response.iter_lines():
            if line.startswith('event:'):
                event = line[6:].strip()
            elif line.startswith('data:'):
                data.append(line[5:].strip())
            elif not line and data:
                payload = json.loads('\n'.join(data))
                if event == 'error':
                    raise RuntimeError('qa_stream_error: ' + str(payload.get('message', payload.get('error', 'unknown'))))
                if event == 'done':
                    done = payload
                data = []
    if done is None or not done.get('content') or not done.get('citation_status'):
        raise ValueError('complete_answer_event_required')
    return dict(conversation_id=conversation, message_id=done.get('id'), citation_status=done['citation_status'],
                answer=done['content'], citations=done.get('citations', []), cache=done.get('cache'))


def rebuild(client, config):
    document_id, kb = config['write_document_id'], config['kb_id']
    with health.readonly_sql() as sql:
        before = sql.execute('SELECT index_generation FROM documents WHERE id=?', (document_id,)).fetchone()[0]
    response = client.post(f'/api/kbs/{kb}/documents/{document_id}/reindex', headers=headers(config))
    response.raise_for_status()
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        with health.readonly_sql() as sql:
            document = sql.execute('SELECT status,index_generation FROM documents WHERE id=?', (document_id,)).fetchone()
        if not document or document['status'] == 'failed':
            raise RuntimeError('write_document_failed_or_missing')
        if document['status'] == 'ready' and document['index_generation'] != before:
            state = health.check_health(integrity='sample', sample_size=20)
            row = next(row for row in state['documents'] if row['document_id'] == document_id)
            if row['difference'] or state['pending_sync_failures'] or state['pending_retirements']:
                raise RuntimeError('write_vector_counts_or_ledger_not_clean')
            return dict(document_id=document_id, kb_id=kb, operation_id=document['index_generation'],
                sql_chunks=row['sql_chunks'], qdrant_points=row['qdrant'], pending_sync_failures=0)
        time.sleep(1)
    raise TimeoutError('rebuild_completion_timeout')


def call(directory, config, operation, question=None, slot=None):
    started, tick = now(), time.monotonic()
    row = dict(event_id=uuid4().hex, operation=operation, started_at=started, question_id=question['id'] if question else None,
               question=question['question'] if question else None, write_slot=slot, success=False, citation_status=None)
    try:
        with httpx.Client(base_url=config['base_url'], timeout=httpx.Timeout(300, connect=10), trust_env=False) as client:
            row.update(ask(client, config, question) if operation == 'qa' else rebuild(client, config))
        row['success'] = True
    except Exception as error:
        row['error'] = type(error).__name__ + ': ' + str(error)
    row.update(completed_at=now(), elapsed_seconds=time.monotonic()-tick)
    append(directory / 'driver-events.jsonl', row)
    if operation == 'rebuild' and row['success']:
        append(directory / 'activity.jsonl', row)
    write_json(directory / 'driver-latest.json', dict(checked_at=now(), **driver_report(directory)))
    return row


def run(directory, config):
    if config.get('rules_version') in {'v3', 'v4'}:
        from soak_v3 import dense_driver
        return dense_driver(directory, config)
    from vector_soak_review import instant
    preflight(config)
    questions = config.get('questions') or preflight(config)
    baseline = json.loads((directory / 'start.json').read_text(encoding='utf8'))
    start = instant(baseline['started_at'])
    while True:
        rows = events(directory)
        qa = [row for row in rows if row['operation'] == 'qa']
        writes = [row for row in rows if row['operation'] == 'rebuild']
        slot = max((row['write_slot'] for row in writes), default=0) + 1
        current = datetime.now(timezone.utc)
        if current >= start + timedelta(seconds=7200*slot):
            call(directory, config, 'rebuild', slot=slot)
        elif not qa or (current-instant(qa[-1]['completed_at'])).total_seconds() >= config.get('qa_interval_seconds', 600):
            call(directory, config, 'qa', questions[len(qa) % len(questions)])
        time.sleep(5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--preflight', action='store_true')
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text(encoding='utf-8-sig'))
    if args.preflight:
        print(json.dumps(dict(ok=True, questions=len(preflight(config)), authentication='local_operator_signed; password_login_not_tested')))
        return 0
    with single_instance(args.directory/'.driver.lock'):
        run(args.directory, config)


if __name__ == '__main__':
    raise SystemExit(main())

"""Compressed load soak v3; separate epoch, sticky failures, mandatory quiet tail.

Coverage: resource stability under compressed real HTTP load. Not equivalent to
cross-day rotation/scheduling/cache/fragmentation coverage of the production cycle.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
import threading
import time

sys.dont_write_bytecode = True
import httpx
from dotenv import dotenv_values
import soak_driver as driver
from soak_missing_events import archive_window
import soak_rss
import switch_vector_read as service
import vector_health as health
import vector_soak as soak
from vector_soak_review import instant, inspect_log, read_jsonl

HOURS = 3
QUIET_SECONDS = 1800
MIN_QA = 144
MIN_WRITES = 12
INTERVAL = 60
MAX_GAP = 180


def stamp():
    return health.utc_text(datetime.now(timezone.utc))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    soak.write_json(path, value)


def config(directory):
    return json.loads((directory / 'config.json').read_text(encoding='utf-8'))


def activity_snapshot():
    """Quiet means no business operations, including external users, not no probes."""
    with health.readonly_sql() as sql:
        if not health.db.mysql_enabled():
            sql.execute('BEGIN')
        return dict(messages=list(sql.execute('SELECT count(*),coalesce(max(id),0) FROM messages').fetchone()),
                    audits=list(sql.execute('SELECT count(*),coalesce(max(id),0) FROM audit_events').fetchone()),
                    documents=[list(row) for row in sql.execute(
                        'SELECT id,kb_id,status,version,index_generation,source_indexed FROM documents ORDER BY id')],
                    knowledge=[list(row) for row in sql.execute('SELECT id,change_seq FROM knowledge_bases ORDER BY id')],
                    tasks=[list(row) for row in sql.execute('SELECT operation_id,state FROM document_index_tasks ORDER BY operation_id')])


def quota(rows):
    return dict(qa=sum(r.get('operation') == 'qa' and r.get('success') is True for r in rows),
                writes=sum(r.get('operation') == 'rebuild' and r.get('success') is True for r in rows),
                failures=sum(r.get('success') is not True for r in rows))


def dense_driver(directory, settings):
    """Serial immediate completions: twelve groups of 12 asks + one temp rebuild.

    No 600/7200-second throttles. After quotas, remain idle; the separate collector
    continues for the full three hours and certifies the final quiet half-hour.
    """
    baseline = json.loads((directory / 'start.json').read_text(encoding='utf-8'))
    quiet_at = instant(baseline['quiet_starts_at'])
    questions = settings['questions']
    write_settings = {**settings, 'kb_id': settings['temporary_kb_id']}
    driver.preflight(write_settings)
    while not (directory / 'STOP').exists():
        rows, partial = read_jsonl(directory / 'driver-events.jsonl')
        counts = quota(rows)
        if partial or counts['failures']:
            raise ValueError('driver_failure_or_partial_evidence')
        if counts['qa'] >= MIN_QA and counts['writes'] >= MIN_WRITES:
            write(directory / 'load-complete.json', dict(completed_at=stamp(), **counts))
            return
        if datetime.now(timezone.utc) >= quiet_at:
            raise ValueError('load_not_complete_before_quiet_segment')
        if counts['qa'] >= (counts['writes'] + 1) * 12 and counts['writes'] < MIN_WRITES:
            row = driver.call(directory, write_settings, 'rebuild', slot=counts['writes'] + 1)
        else:
            row = driver.call(directory, settings, 'qa', questions[counts['qa'] % len(questions)])
        if not row['success']:
            raise ValueError('real_http_operation_failed: ' + row.get('error', 'unknown'))


def prepare(directory, *, rules_version='v3'):
    if rules_version not in {'v3','v4'}:
        raise ValueError('unsupported_soak_rules_version')
    if directory.exists():
        raise ValueError('new_directory_required; never overwrite earlier epochs')
    # Called only after 1074/update evidence and full diagnostic health preflight.
    evidence_root = directory.parent / 'v3-prerequisites'
    ready = json.loads((evidence_root / 'ready.json').read_text(encoding='utf-8'))
    if not ready.get('ok'):
        raise ValueError('two_prerequisites_not_ready')
    directory.mkdir(parents=True)
    write(directory / 'prerequisites.json', ready)
    old = json.loads((health.ROOT / 'deploy/soak-resident.json').read_text(encoding='utf-8'))
    settings = {**old, 'rules_version': rules_version, 'directory': str(directory),
                'qa_interval_seconds': 0, 'write_interval_seconds': 0}
    # Restore the configured Qdrant service, without touching .env or backend code.
    service.stop()
    state = service.start('qdrant')
    auth = driver.headers(settings)
    with httpx.Client(base_url=settings['base_url'], timeout=30, trust_env=False) as client:
        response = client.post('/api/kbs', headers=auth, json={
            'name': rules_version+' soak temporary ' + directory.name,
            'visibility': 'admin', 'description': 'Temporary load fixture; never a real document'})
        response.raise_for_status()
        kb = response.json()['id']
        response = client.post('/api/kbs/' + kb + '/documents', headers=auth,
            files={'file': ('v3-load-fixture.txt', '压缩负载测试临时凭证保管三十七个自然日。'.encode('utf-8'), 'text/plain')},
            data={'classification': 'shared'})
        response.raise_for_status()
        document = response.json()['id']
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        with health.readonly_sql() as sql:
            row = sql.execute('SELECT status FROM documents WHERE id=? AND kb_id=?', (document, kb)).fetchone()
        if row and row[0] == 'ready':
            break
        if row and row[0] == 'failed':
            raise ValueError('temporary_fixture_index_failed')
        time.sleep(1)
    else:
        raise TimeoutError('temporary_fixture_not_ready')
    settings.update(temporary_kb_id=kb, write_document_id=document)
    write(directory / 'config.json', settings)
    warmdir = directory / 'warmup'
    warmdir.mkdir()
    questions = settings.get('questions') or driver.preflight({**settings, 'kb_id': kb})
    settings['questions'] = questions
    write(directory / 'config.json', settings)
    answers = [driver.call(warmdir, settings, 'qa', question) for question in questions[:5]]
    if len(answers) != 5 or any(not row['success'] for row in answers):
        raise ValueError('five_warmup_answers_failed')
    samples = []
    for index in range(3):
        if index:
            time.sleep(60)
        current = service.process_info(state['server']['pid'])
        if not current or current['started'] != state['server']['started']:
            raise ValueError('warmup_process_changed')
        samples.append(dict(captured_at=stamp(), rss_bytes=current['rss_bytes'],
                            pid=current['pid'], process_started=current['started']))
    warmup = dict(rules_version='v2', questions=answers, samples=samples,
                  baseline_rss_bytes=median(s['rss_bytes'] for s in samples))
    soak_rss.validate_warmup(warmup, state['server'])
    probe = soak.health_probe(directory, since=stamp(), rules_version=rules_version)
    if not probe['ok'] or probe['report'].get('skipped_rebuild_inflight'):
        raise ValueError('pre_epoch_health_not_clean; see full health-probes')
    start = datetime.now(timezone.utc)
    logfile = service.LOG_DIR / 'vector-backend.err.log'
    raw = logfile.read_bytes()
    baseline = dict(rules_version=rules_version, started_at=health.utc_text(start),
        earliest_review_at=health.utc_text(start + timedelta(hours=HOURS)),
        quiet_starts_at=health.utc_text(start + timedelta(hours=HOURS) - timedelta(seconds=QUIET_SECONDS)),
        rss_bytes=warmup['baseline_rss_bytes'], rss_warmup=warmup,
        server={k: v for k, v in state['server'].items() if k != 'rss_bytes'},
        vector_health=probe['report'], container=settings['qdrant_container'],
        qdrant_connections=soak.connections(settings['qdrant_container']),
        log_path=str(logfile), log_offset=len(raw), log_prefix_sha256=hashlib.sha256(raw).hexdigest(),
        minimum_hours=HOURS, sample_interval_seconds=INTERVAL, maximum_gap_seconds=MAX_GAP,
        minimum_qa=MIN_QA, minimum_writes=MIN_WRITES, quiet_seconds=QUIET_SECONDS,
        rule_change=('判据v4：Qdrant全量完整性阻塞；transient_missing只记录，persistent_missing阻塞；历史v3失败保留'
            if rules_version=='v4' else '判据v3变更：压缩负载资源稳定性，不豁免v2失败；不等价于跨天覆盖，非对历史失败放宽判定'),
        coverage='resource stability under compressed load',
        excluded='cross-day log rotation, scheduled tasks, daily cache and long-term fragmentation',
        quiet_activity=None, read_backend='qdrant', write_mode='backend')
    write(directory / 'start.json', baseline)
    write(directory / 'latest.json', dict(status='prepared', captured_at=stamp()))
    write(directory.parent / 'active.json', dict(directory=str(directory), data_dir=str(health.db.DATA.resolve())))
    print(json.dumps(dict(status='prepared', started_at=baseline['started_at'],
                          earliest_review_at=baseline['earliest_review_at']), ensure_ascii=False), flush=True)
    return baseline


def sample(directory, baseline, count):
    probe = soak.health_probe(directory, since=baseline['started_at'],rules_version=baseline['rules_version'])
    if not probe['ok']:
        raise ValueError('vector_health_failed; full subchecks/exit/stdout/stderr in health-probes')
    current = service.process_info(baseline['server']['pid'])
    if not current or current['started'] != baseline['server']['started']:
        raise ValueError('backend_process_changed')
    report = probe['report']
    log = inspect_log(baseline)
    if log['occurrences']:
        raise ValueError('qdrant_health_unavailable')
    if report['failure_ids_since_window'] or report['pending_sync_failures'] or report['pending_retirements']:
        raise ValueError('vector_failures_or_pending_nonzero')
    row = dict(captured_at=stamp(), started_at=baseline['started_at'], samples=count,
        rss_bytes=current['rss_bytes'], qdrant_connections=soak.connections(baseline['container']),
        health=report, health_exit_code=probe['exit_code'], qdrant_health_unavailable=log['occurrences'])
    rows, partial = read_jsonl(directory / 'samples.jsonl')
    memory = soak_rss.verdict(baseline, rows + [row], current, datetime.now(timezone.utc))
    row['rss_v2'] = memory
    # The slope rule is a verdict over the completed steady observation window,
    # not a slope inferred from two startup samples a minute apart.
    if not memory['same_process'] or not memory['growth_under_10_percent']:
        raise ValueError('rss_rule_failed: ' + json.dumps(memory))
    driver.append(directory / 'samples.jsonl', row)
    write(directory / 'latest.json', dict(status='observing', captured_at=row['captured_at'], samples=count,
                                        health_ok=True, rss=memory, workload=quota(driver.events(directory))))
    return row


def run(directory):
    baseline = json.loads((directory / 'start.json').read_text(encoding='utf-8'))
    settings = config(directory)
    errors = []
    def drive():
        try:
            dense_driver(directory, settings)
        except Exception as error:
            errors.append(type(error).__name__ + ': ' + str(error))
    thread = threading.Thread(target=drive, daemon=True)
    thread.start()
    start = instant(baseline['started_at'])
    end = instant(baseline['earliest_review_at'])
    quiet_at = instant(baseline['quiet_starts_at'])
    last, number, quiet = start, 0, None
    next_sample = time.monotonic()
    try:
        while True:
            if (directory / 'STOP').exists() or errors:
                raise ValueError('stopped_or_driver_failed: ' + repr(errors))
            now = datetime.now(timezone.utc)
            if (now - last).total_seconds() > MAX_GAP:
                raise ValueError('sampling_freshness_exceeded_180s')
            rows = driver.events(directory)
            counts = quota(rows)
            if counts['failures']:
                raise ValueError('driver_failure_rate_nonzero')
            if now >= quiet_at and quiet is None:
                if thread.is_alive() or counts['qa'] < MIN_QA or counts['writes'] < MIN_WRITES:
                    raise ValueError('load_not_finished_before_quiet')
                quiet = dict(started_at=stamp(), activity=activity_snapshot())
                write(directory / 'quiet-start.json', quiet)
            if quiet and activity_snapshot() != quiet['activity']:
                raise ValueError('business_operation_during_quiet')
            number += 1
            row = sample(directory, baseline, number)
            if (instant(row['captured_at']) - last).total_seconds() > MAX_GAP:
                raise ValueError('sample_completed_after_freshness_limit')
            last = instant(row['captured_at'])
            if now >= end and quiet and (datetime.now(timezone.utc) - instant(quiet['started_at'])).total_seconds() >= QUIET_SECONDS:
                result = review(directory)
                write(directory / 'final-review.json', result)
                print(json.dumps(result, ensure_ascii=False), flush=True)
                return 0 if result['passed'] else 1
            next_sample += INTERVAL
            time.sleep(max(0, next_sample - time.monotonic()))
    except Exception as error:
        (directory / 'STOP').write_text(stamp(), encoding='utf-8')
        result = dict(passed=False, rules_version=baseline['rules_version'], status='failed', captured_at=stamp(),
                      error=type(error).__name__ + ': ' + str(error), driver_errors=errors)
        try:
            record_missing_summary(directory, baseline, result, datetime.now(timezone.utc))
        except (OSError, ValueError, KeyError) as archive_error:
            result['missing_event_evidence_error'] = str(archive_error)
        write(directory / 'failure.json', result)
        write(directory / 'latest.json', result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 1


def evaluate(baseline, rows, calls, now, current, quiet, activity, live_health):
    times = [instant(baseline['started_at'])] + [instant(r['captured_at']) for r in rows] + [now]
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
    counts = quota(calls)
    health_rows = [r['health'] for r in rows] + [live_health]
    quiet_start = instant(quiet['started_at']) if quiet else now
    quiet_calls = [r for r in calls if instant(r['started_at']) >= quiet_start or instant(r['completed_at']) > quiet_start]
    rss = soak_rss.verdict(baseline, rows, current, now)
    connection_values = [baseline['qdrant_connections']['established_total']] + [r['qdrant_connections']['established_total'] for r in rows]
    gates = dict(
        continuous_3h=(now - times[0]).total_seconds() >= 10800 and len(rows) >= 180 and bool(gaps) and min(gaps) >= 0 and max(gaps) <= MAX_GAP,
        successful_workload=counts['qa'] >= MIN_QA and counts['writes'] >= MIN_WRITES and counts['failures'] == 0,
        quiet_30min=bool(quiet) and (now - quiet_start).total_seconds() >= QUIET_SECONDS and not quiet_calls and quiet['activity'] == activity,
        rss_v2=rss['passed'] and all(r['rss_v2']['growth_under_10_percent'] for r in rows),
        connections=not soak.trend(connection_values)['nondecreasing_with_growth'],
        vector_consistency=all(h['ok'] and not h['pending_sync_failures'] and not h['pending_retirements']
            and not h['failure_ids_since_window'] and not h['mismatched_documents'] and not any(h['index_errors'].values()) for h in health_rows),
        no_health_log_errors=all(r['qdrant_health_unavailable'] == 0 for r in rows),
        no_skipped_endpoint=not live_health.get('skipped_rebuild_inflight'))
    if baseline.get('rules_version')=='v4':
        gates['qdrant_full_integrity']=all(h.get('qdrant_index_integrity',{}).get('ok',False)
            and h['qdrant_index_integrity'].get('eligible_coverage_complete',False) for h in health_rows)
    return dict(passed=all(gates.values()), rules_version=baseline.get('rules_version','v3'), reviewed_at=health.utc_text(now),
                gates=gates, workload=counts, maximum_sample_gap_s=max(gaps) if gaps else None,
                rss=rss, quiet_calls=quiet_calls, samples=len(rows), started_at=baseline['started_at'])


def review(directory):
    baseline = json.loads((directory / 'start.json').read_text(encoding='utf-8'))
    if (directory / 'failure.json').exists() or (directory / 'STOP').exists():
        return dict(passed=False, rules_version=baseline.get('rules_version','v3'), error='sticky_failure; no cutover')
    rows, partial = read_jsonl(directory / 'samples.jsonl')
    calls, partial_calls = read_jsonl(directory / 'driver-events.jsonl')
    if partial or partial_calls:
        raise ValueError('partial_evidence')
    quiet_path = directory / 'quiet-start.json'
    quiet = json.loads(quiet_path.read_text(encoding='utf-8')) if quiet_path.exists() else None
    probe = soak.health_probe(directory, since=baseline['started_at'],rules_version=baseline['rules_version'])
    current = service.process_info(baseline['server']['pid'])
    now = datetime.now(timezone.utc)
    if not probe['ok'] or not current or inspect_log(baseline)['occurrences']:
        result = dict(passed=False, rules_version=baseline['rules_version'], error='endpoint_health_or_process_or_log_failed')
    else:
        result = evaluate(baseline, rows, calls, now, current, quiet, activity_snapshot(), probe['report'])
    return record_missing_summary(directory, baseline, result, now)


def record_missing_summary(directory, baseline, result, now):
    if baseline.get('rules_version') == 'v4':
        summary = archive_window(directory, until=now)
        result['missing_events'] = {key: summary[key] for key in
            ('transient_missing', 'persistent_missing', 'mean_transient_recovery_seconds')}
        no_persistent = summary['persistent_missing'] == 0
        result.setdefault('gates', {})['no_persistent_missing'] = no_persistent
        result['passed'] = result['passed'] and no_persistent
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['prepare', 'run', 'review'])
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--rules-version', choices=['v3','v4'],default='v3')
    args = parser.parse_args(argv)
    try:
        if args.mode == 'prepare':
            prepare(args.directory,rules_version=args.rules_version)
            return 0
        if args.mode == 'run':
            return run(args.directory)
        result = review(args.directory)
        write(args.directory / 'final-review.json', result)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['passed'] else 1
    except Exception as error:
        write(args.directory / 'failure.json', dict(passed=False, error=type(error).__name__ + ': ' + str(error)))
        raise


if __name__ == '__main__':
    raise SystemExit(main())

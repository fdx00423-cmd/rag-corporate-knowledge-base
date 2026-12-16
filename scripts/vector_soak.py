"""Local soak evidence collector and automatic eight-condition final review.

Capture only after a fresh controller restart; first /healthz=200 is the epoch.
Watch records RSS, established Qdrant connections, ledger history and log deltas.
Production has a separate peak/release/scheduled-job cycle, not this local 24h rule.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

from dotenv import dotenv_values

import vector_health as health
import switch_vector_read as service


@contextmanager
def single_instance(path):
    """Nonblocking process lock; an orphan worker must not duplicate write traffic."""
    with path.open('a+b') as handle:
        if handle.seek(0,2)==0:
            handle.write(b'0'); handle.flush()
        handle.seek(0)
        if __import__('os').name=='nt':
            import msvcrt
            msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def connections(container):
    result = subprocess.run(['docker', 'exec', container, 'sh', '-c', 'cat /proc/net/tcp /proc/net/tcp6'],
                            capture_output=True, text=True, check=True, timeout=15)
    counts = {'6333': 0, '6334': 0}
    for row in result.stdout.splitlines():
        fields = row.split()
        if len(fields) > 3 and fields[3] == '01':
            port = fields[1].rsplit(':', 1)[-1].upper()
            for number in counts:
                if port == f'{int(number):04X}':
                    counts[number] += 1
    return dict(established_total=sum(counts.values()), by_port=counts,
                definition='Container inbound ESTABLISHED TCP on 6333/6334; TIME_WAIT excluded')


def workload(since, activity):
    from vector_soak_review import count_workload
    return count_workload(since, health.utc_text(datetime.now(timezone.utc)), activity)


def health_probe(directory, *, since=None, timeout=150, rules_version='v3'):
    """Persist full subchecks and exact child output, including crashes/timeouts.

    Run the same full vector_health core as the collector, without applying an
    older epoch's sampling-freshness check to a new preflight. Every invocation
    has its own immutable evidence file; no red subcheck is reduced to a label.
    """
    folder = directory / 'health-probes'
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    prefix = folder / stamp
    code = ('import json,sys;from soak_integrity import check_with_retries;'
            'r=check_with_retries(since=sys.argv[1] or None,rules_version=sys.argv[2],'
            'observation_path=sys.argv[3] if sys.argv[2]=="v4" else None);'
            'print(json.dumps(r,ensure_ascii=False));'
            'raise SystemExit(0 if r["ok"] else 1)')
    command = [sys.executable, '-B', '-X', 'utf8', '-c', code, since or '', rules_version,
               str((directory/'persistent_missing.json').resolve())]
    environment = dict(__import__('os').environ)
    environment['PYTHONPATH'] = str(health.ROOT / 'scripts') + __import__('os').pathsep + environment.get('PYTHONPATH', '')
    started = health.utc_text(datetime.now(timezone.utc))
    try:
        process = subprocess.run(command, cwd=health.ROOT, env=environment,
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout)
        stdout, stderr, exit_code = process.stdout, process.stderr, process.returncode
    except subprocess.TimeoutExpired as error:
        def decoded(value):
            return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value or ''
        stdout, stderr, exit_code = decoded(error.stdout), decoded(error.stderr), None
        stderr += '\nhealth_probe_timeout: ' + str(timeout)
    prefix.with_suffix('.stdout.txt').write_text(stdout, encoding='utf-8')
    prefix.with_suffix('.stderr.txt').write_text(stderr, encoding='utf-8')
    try:
        report = json.loads(stdout)
        if not isinstance(report, dict):
            raise ValueError('expected health JSON object')
    except (ValueError, TypeError) as error:
        report = dict(ok=False, checked_at=health.utc_text(datetime.now(timezone.utc)),
                      error='health_probe_output_invalid: ' + str(error))
    envelope = dict(started_at=started, finished_at=health.utc_text(datetime.now(timezone.utc)),
        exit_code=exit_code, timed_out=exit_code is None, stdout=stdout, stderr=stderr,
        report=report, ok=exit_code == 0 and report.get('ok') is True,
        stdout_file=str(prefix.with_suffix('.stdout.txt')), stderr_file=str(prefix.with_suffix('.stderr.txt')))
    write_json(prefix.with_suffix('.json'), envelope)
    return envelope


def capture(directory, container, *, prerequisites=None, warmup=None, epoch_started_at=None):
    state = json.loads(service.STATE.read_text(encoding='utf-8'))
    if not state.get('first_health_200_at') or 'rss_bytes' not in state['server']:
        raise ValueError('fresh_restart_required_for_first_health_epoch_and_rss')
    config = dotenv_values(service.ENV_FILE)
    if (state['read_backend'], config.get('VECTOR_WRITE_MODE')) != ('qdrant', 'backend'):
        raise ValueError('soak_requires_qdrant_single_write')
    if directory.exists():
        raise ValueError('soak_directory_already_exists; never reset old evidence')
    from soak_rss import validate_warmup, RULE_VERSION
    if warmup is None:
        raise ValueError('v2_requires_five_answer_three_sample_warmup')
    warm_rss=validate_warmup(warmup,state['server'])
    since = health.parse_since(epoch_started_at or health.utc_text(datetime.now(timezone.utc)))
    if datetime.fromisoformat(since.replace('Z','+00:00'))<=datetime.fromisoformat(warmup['samples'][-1]['captured_at'].replace('Z','+00:00')):
        raise ValueError('v2_epoch_must_follow_completed_warmup')
    initial = health.check_health(since=since)
    if not initial['ok'] or initial['failure_ids_since_window'] or initial.get('skipped_rebuild_inflight'):
        raise ValueError('soak_start_not_clean')
    directory.mkdir(parents=True)
    logfile = service.LOG_DIR / 'vector-backend.err.log'
    log_offset = logfile.stat().st_size
    log_prefix = hashlib.sha256()
    with logfile.open('rb') as handle:
        remaining = log_offset
        while remaining:
            block = handle.read(min(65536, remaining))
            if not block:
                raise ValueError('soak_log_truncated_during_capture')
            log_prefix.update(block)
            remaining -= len(block)
    snapshot = dict(started_at=since, captured_at=health.utc_text(datetime.now(timezone.utc)),
        earliest_review_at=health.utc_text(datetime.fromisoformat(since.replace('Z', '+00:00')) + timedelta(hours=24)),
        server={key:value for key,value in state['server'].items() if key!='rss_bytes'}, rss_bytes=warm_rss,
        rules_version=RULE_VERSION,rss_warmup=warmup,service_first_health_200_at=state['first_health_200_at'],
        qdrant_connections=connections(container), vector_health=initial, container=container,
        log_path=str(logfile), log_offset=log_offset, log_prefix_sha256=log_prefix.hexdigest(), minimum_hours=24,
        data_dir=str(health.db.DATA.resolve()),
        read_backend='qdrant', write_mode='backend', status='observing', manual_endpoint_review_required=False,
        snapshot_note='v2: RSS baseline is median of three samples after five answers; epoch starts after warmup, same process. Cold-start RSS criterion retired.')
    if prerequisites is not None:
        snapshot.update(prerequisites=prerequisites, power_policy_evidence='电源策略已生效', driver_required=True)
    write_json(directory / 'start.json', snapshot)
    write_json(directory / 'latest.json', snapshot)
    write_json(directory/'eight-baseline.json',dict(rules_version='v2',started_at=since,is_baseline_not_verdict=True,
        power_policy_evidence=snapshot.get('power_policy_evidence'),conditions={
            '1':dict(started_at=since,minimum_hours=24),
            '2':dict(real_qa=0,successful_writes=0,warmup_excluded=True),
            '3':dict(pending_sync_failures=initial['pending_sync_failures'],pending_retirements=initial['pending_retirements']),
            '4':dict(documents=initial['documents'],mismatched_documents=initial['mismatched_documents']),
            '5':dict(index_errors=initial['index_errors']),
            '6':dict(baseline_rss_bytes=warm_rss,method='median_after_five_answers_then_three_samples',
                     rules_version='v2',steady_regression='pending_post_epoch_samples'),
            '7':snapshot['qdrant_connections'],'8':dict(occurrences=0,log_offset=log_offset)}))
    return snapshot


def trend(values):
    return dict(samples=len(values), first=values[0], last=values[-1], minimum=min(values), maximum=max(values),
                strictly_increasing=len(values) > 1 and all(a < b for a, b in zip(values, values[1:])),
                nondecreasing_with_growth=len(values) > 1 and values[-1] > values[0] and all(a <= b for a, b in zip(values, values[1:])))


def watch(directory, interval=60, full_interval=300, resident=False):
    baseline = json.loads((directory / 'start.json').read_text(encoding='utf-8'))
    since = baseline['started_at']
    logfile, offset = Path(baseline['log_path']), baseline['log_offset']
    needle, carry, logged_errors = b'qdrant_health_unavailable', b'', 0
    rss, connection_counts = [baseline['rss_bytes']], [baseline['qdrant_connections']['established_total']]
    next_full, violations, samples = 0., [], 0
    previous_health = baseline['vector_health']
    rss_samples=[]
    if resident:
        from vector_soak_review import read_jsonl
        history, partial = read_jsonl(directory / 'samples.jsonl')
        if partial:
            raise ValueError('partial_sample_tail_requires_new_epoch; never overwrite evidence')
        for row in history:
            rss.append(row['rss_bytes'])
            connection_counts.append(row['qdrant_connections']['established_total'])
            violations.extend(row.get('violations', []))
        samples = len(history)
        rss_samples=list(history)
        if (directory / 'observation-errors.jsonl').exists():
            violations.append('historical_observation_error')
        if (directory / 'resident-errors.jsonl').exists():
            violations.append('historical_resident_worker_exit')
        previous_at = history[-1]['captured_at'] if history else since
        if (datetime.now(timezone.utc)-datetime.fromisoformat(previous_at.replace('Z','+00:00'))).total_seconds() > 180:
            violations.append('historical_sampling_gap')
    deadline = datetime.fromisoformat(since.replace('Z', '+00:00')) + timedelta(hours=24)
    while True:
        try:
            process = service.process_info(baseline['server']['pid'])
            if process is None or process['started'] != baseline['server']['started']:
                raise RuntimeError('soak_process_identity_changed; restart requires a new epoch')
            current_connections = connections(baseline['container'])
            state = health.sql_snapshot(since=since)
            new_failures = set(state['failure_ids']) - set(baseline['vector_health']['failure_ids'])
            if state['pending_sync_failures'] or state['failure_ids_since_window'] or new_failures:
                violations.append('pending_was_nonzero; ledger includes even already-reconciled failures')
            if any(state['index_errors'].values()):
                violations.append('new_index_citation_error')
            if time.monotonic() >= next_full:
                probe = health_probe(directory, since=since)
                previous_health = probe['report']
                if not probe['ok']:
                    # Keep exception/timeout envelopes as well as normal red
                    # results, then stop a nonresident run at the first failure.
                    write_json(directory / 'health-failure-latest.json', probe)
                    violations.append('vector_health_failed')
                if 'mismatched_documents' not in previous_health:
                    raise RuntimeError('vector_health_probe_failed; inspect health-probes full output')
                next_full = time.monotonic() + full_interval
                if not previous_health['ok']:
                    violations.append('vector_health_failed')
            if logfile.stat().st_size < offset:
                raise RuntimeError('soak_log_truncated; cannot prove absence of errors')
            with logfile.open('rb') as handle:
                handle.seek(offset)
                block = handle.read()
                offset = handle.tell()
            combined = carry + block
            logged_errors += combined.count(needle)
            carry = combined[-(len(needle) - 1):]
            if logged_errors:
                violations.append('qdrant_health_unavailable_logged')
            rss.append(process['rss_bytes'])
            connection_counts.append(current_connections['established_total'])
            samples += 1
            now = datetime.now(timezone.utc)
            load = workload(since, directory / 'activity.jsonl')
            sample = dict(captured_at=health.utc_text(now), elapsed_hours=(now - datetime.fromisoformat(since.replace('Z', '+00:00'))).total_seconds() / 3600,
                rss_bytes=process['rss_bytes'], rss_growth=(process['rss_bytes'] / baseline['rss_bytes']) - 1,
                qdrant_connections=current_connections, pending_sync_failures=state['pending_sync_failures'],
                new_failure_records=len(new_failures | set(state['failure_ids_since_window'])), index_errors=state['index_errors'],
                mismatched_documents=previous_health['mismatched_documents'], vector_health_checked_at=previous_health['checked_at'],
                mismatches=previous_health['mismatches'],
                qdrant_health_unavailable=logged_errors, workload=load, samples=samples,
                rss_trend=trend(rss), connection_trend=trend(connection_counts), violations=sorted(set(violations)),
                status='failed' if violations else 'awaiting_final_review' if now >= deadline else 'observing',
                started_at=since, earliest_review_at=baseline['earliest_review_at'], manual_endpoint_review_required=False,
                gates=dict(minimum_24h=now >= deadline, real_qa_at_least_50=load['real_qa'] >= 50,
                    successful_writes_at_least_10=load['successful_writes'] >= 10,
                    pending_always_zero=not new_failures and not state['failure_ids_since_window'] and not state['pending_sync_failures'],
                    per_document_counts_equal=previous_health['mismatched_documents'] == 0,
                    no_new_index_errors=not any(state['index_errors'].values()),
                    rss_growth_under_10_percent=process['rss_bytes'] < baseline['rss_bytes'] * 1.1,
                    no_qdrant_health_log_errors=logged_errors == 0))
            if baseline.get('rules_version')=='v2':
                from soak_rss import verdict
                sample['rules_version']='v2'
                sample['rss_v2']=verdict(baseline,rss_samples+[sample],process,now,include_endpoint=False)
                sample['gates']['rss_v2']=sample['rss_v2']['passed']
            sample['skipped_rebuild_inflight']=previous_health.get('skipped_rebuild_inflight',[])
            rss_samples.append(sample)
            with (directory / 'samples.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(sample, ensure_ascii=False) + '\n')
            write_json(directory / 'latest.json', sample)
            print(json.dumps({key: sample[key] for key in ['captured_at', 'status', 'pending_sync_failures', 'new_failure_records', 'rss_growth', 'workload']}, ensure_ascii=False), flush=True)
            if violations and not resident:
                return 1
        except Exception as error:
            write_json(directory / 'latest.json', dict(status='observation_error', error=type(error).__name__ + ': ' + str(error),
                started_at=since, captured_at=health.utc_text(datetime.now(timezone.utc)), manual_endpoint_review_required=False))
            if not resident:
                return 1
            violations.append('historical_observation_error')
            with (directory / 'observation-errors.jsonl').open('a', encoding='utf8') as handle:
                handle.write(json.dumps(dict(captured_at=health.utc_text(datetime.now(timezone.utc)),
                    error=type(error).__name__+': '+str(error)), ensure_ascii=False)+'\n')
        time.sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['capture', 'watch', 'status', 'review'])
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--qdrant-container')
    parser.add_argument('--interval', type=float, default=60)
    parser.add_argument('--full-check-interval', type=float, default=300)
    parser.add_argument('--resident', action='store_true', help='Keep collecting after errors; retain historical failures and sequence')
    parser.add_argument('--report', type=Path, help='review JSON output (default: DIRECTORY/final-review.json)')
    parser.add_argument('--warmup',type=Path,help='v2 capture requires a completed warmup JSON manifest')
    args = parser.parse_args(argv)
    if args.mode == 'review':
        try:
            baseline = json.loads((args.directory / 'start.json').read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            baseline = {}
        if baseline.get('rules_version') in {'v3', 'v4'}:
            import soak_v3
            result = soak_v3.review(args.directory)
            report_path = args.report or args.directory / 'final-review.json'
            report_path.parent.mkdir(parents=True, exist_ok=True)
            write_json(report_path, result)
            plain = baseline['rules_version']+'最终复核：' + ('通过' if result['passed'] else '未通过')
            report_path.with_suffix('.txt').write_text(plain + '\n', encoding='utf-8')
            print(json.dumps(result, ensure_ascii=False))
            print(plain)
            return 0 if result['passed'] else 1
        import vector_soak_review as final_review
        try:
            report = final_review.review(args.directory)
        except Exception as error:
            report = final_review.failure_report(error)
        report_path = args.report or args.directory / 'final-review.json'
        report_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(report_path, report)
        plain = final_review.conclusion(report)
        report_path.with_suffix('.txt').write_text(plain + '\n', encoding='utf-8')
        print(json.dumps(report, ensure_ascii=False))
        print(plain)
        return 0 if report['passed'] else 1
    if args.mode == 'capture':
        if not args.qdrant_container:
            parser.error('--qdrant-container is required for capture')
        if not args.warmup:
            parser.error('--warmup is required for v2 capture')
        print(json.dumps(capture(args.directory,args.qdrant_container,
            warmup=json.loads(args.warmup.read_text(encoding='utf8'))),ensure_ascii=False))
        return 0
    if args.mode == 'status':
        print((args.directory / 'latest.json').read_text(encoding='utf-8'))
        return 0
    if args.interval <= 0 or args.full_check_interval <= 0:
        parser.error('intervals must be positive')
    if args.resident:
        with single_instance(args.directory/'.collector.lock'):
            return watch(args.directory,args.interval,args.full_check_interval,True)
    return watch(args.directory, args.interval, args.full_check_interval)


if __name__ == '__main__':
    raise SystemExit(main())

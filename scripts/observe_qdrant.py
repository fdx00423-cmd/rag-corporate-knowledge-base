"""Collect a 72-hour post-removal observation on the native local service."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import time

import httpx

import soak_driver
import soak_integrity
import soak_rss
import switch_vector_read as service
import vector_health as health
from vector_soak import single_instance, write_json


def now():
    return datetime.now(timezone.utc)


def receipt(path):
    return json.loads(path.read_bytes())


def percentile95(values):
    if values:
        return sorted(values)[math.ceil(.95 * len(values)) - 1]
    return None


def collect(directory, config_path, frozen_path):
    config = receipt(config_path)
    if config['base_url'] != 'http://127.0.0.1:8000':
        raise ValueError('native_loopback_endpoint_required')
    question_ids = ('F01','F04','F07')
    questions = {item['id']:item for item in config['questions'] if item['id'] in question_ids}
    if set(questions) != set(question_ids):
        raise ValueError('fixed_probe_questions_missing')
    frozen = receipt(frozen_path)
    if (health.db.DATA/'chroma').exists() or frozen['chroma_points'] != 453:
        raise ValueError('verified_post_removal_baseline_required')
    state = receipt(service.STATE)
    if state['read_backend'] != 'qdrant' or state['write_mode'] != 'backend' or state['project_root'] != str(service.ROOT):
        raise ValueError('native_qdrant_single_writer_required')

    directory.mkdir()
    started = now()
    start = health.utc_text(started)
    planned_end = started + timedelta(hours=72)
    baseline = dict(started_at=start, ends_at=health.utc_text(planned_end), duration_hours=72,
        observer_pid=os.getpid(), original_backend_pid=state['server']['pid'], last_chroma_point_count=frozen['chroma_points'],
        last_chroma_point_count_at=frozen['at'], qdrant_collection=health.COLLECTION_NAME, sample_interval_seconds=60,
        full_audit_interval_seconds=900, qa_probe_interval_seconds=900, qa_probe_ids=question_ids,
        p95_scope='completed synthetic HTTP Q&A probes', chroma_transient_missing_observable=False,
        qdrant_transient_missing_definition='first confirmed point absence, recovered within retry window')
    write_json(directory/'start.json', baseline)
    rss_by_process, latencies, completed_audits = {}, [], []
    previous_at, max_gap = started, 0.
    samples = errors = unhealthy_audits = qa_failed = next_audit = 0
    observed = {}
    with single_instance(directory/'observer.lock'), httpx.Client(base_url=config['base_url'], timeout=90, trust_env=False) as http:
        while True:
            captured = now()
            sample = dict(captured_at=health.utc_text(captured), chroma_path_absent=not (health.db.DATA/'chroma').exists())
            max_gap = max(max_gap, (captured-previous_at).total_seconds())
            previous_at = captured
            try:
                state = receipt(service.STATE)
                process = service.process_info(state['server']['pid'])
                if not process or process['started'] != state['server']['started']:
                    raise ValueError('backend_process_unavailable')
                sample.update(pid=process['pid'], process_started=process['started'], rss_bytes=process['rss_bytes'])
                rss = rss_by_process.setdefault(process['started'], [])
                rss.append(sample)
                sample['health_http_status'] = http.get('/api/healthz', timeout=5).status_code
                sql = health.sql_snapshot(since=start)
                sample['index_vector_missing'] = sql['index_errors']['index_vector_missing']
                sample['index_vector_mismatch'] = sql['index_errors']['index_vector_mismatch']
                sample['legacy_chunk_missing'] = sql['citation_checks_selected_window'].get('chunk_missing',0)
                sample['pending_sync'] = sql['pending_sync_failures']
            except Exception as error:
                sample['monitor_error'] = type(error).__name__
                errors += 1

            if time.monotonic() >= next_audit:
                position = len(completed_audits)
                audit = soak_integrity.check_with_retries(since=start, rules_version='v4',
                    observation_path=directory/'persistent_missing.json')
                stamp = audit['checked_at']
                retry = audit.get('integrity_retry', {})
                for event in retry.get('events', []):
                    observed[event['backend'],event['physical_id'],event['first_failed_at']] = event['classification']
                coverage = audit.get('qdrant_index_integrity',{}).get('coverage_complete') is True
                unhealthy_audits += not(audit['ok'] and coverage)
                complete = dict(checked_at=stamp, ok=audit['ok'], coverage_complete=coverage,
                    sql_chunks=audit.get('sql_chunks'), qdrant_points=audit.get('qdrant_points'),
                    qdrant_checked=audit.get('qdrant_index_integrity',{}).get('checked_points'),
                    transient_missing=retry.get('transient_missing',0), persistent_missing=retry.get('persistent_missing',0))
                completed_audits.append(complete)
                soak_driver.append(directory/'qdrant-audits.jsonl',audit)
                sample['qdrant_audit'] = complete
                case = questions[question_ids[position%len(question_ids)]]
                beginning = time.monotonic()
                try:
                    reply = soak_driver.ask(http, config, case)
                    elapsed = round((time.monotonic()-beginning)*1000)
                    payload = dict(ok=True, question_id=case['id'], elapsed_ms=elapsed,
                        citation_status=reply['citation_status'], cache_hit=bool((reply.get('cache') or {}).get('hit')),
                        conversation_id=reply['conversation_id'])
                    latencies.append(payload)
                except Exception as error:
                    qa_failed += 1
                    payload = dict(ok=False, question_id=case['id'], error=type(error).__name__)
                sample['qa'] = payload
                next_audit = time.monotonic()+900

            if not sample['chroma_path_absent'] or sample.get('health_http_status') not in (None,200):
                errors += 1
            samples += 1
            soak_driver.append(directory/'samples.jsonl',sample)
            fit = soak_rss.regression(rss_by_process.get(sample.get('process_started'), []))
            finished = now() >= planned_end
            latest = dict(**baseline, status='completed' if finished else 'observing',
                captured_at=sample['captured_at'], samples=samples, monitor_errors=errors, max_sampling_gap_seconds=round(max_gap,3),
                full_audits=len(completed_audits), unhealthy_or_partial_qdrant_audits=unhealthy_audits,
                qdrant_transient_missing=sum(kind=='transient_missing' for kind in observed.values()),
                qdrant_persistent_missing=sum(kind=='persistent_missing' for kind in observed.values()),
                chroma_transient_missing=None, chroma_path_absent=sample['chroma_path_absent'],
                index_vector_missing=sample.get('index_vector_missing'), index_vector_mismatch=sample.get('index_vector_mismatch'),
                qa_completed=len(latencies), qa_failed=qa_failed, p95_ms=percentile95([row['elapsed_ms'] for row in latencies]),
                p95_uncached_ms=percentile95([row['elapsed_ms'] for row in latencies if not row['cache_hit']]),
                rss_bytes=sample.get('rss_bytes'), rss_regression=fit, process_identities=len(rss_by_process),
                last_qdrant_audit=completed_audits[-1] if completed_audits else None)
            write_json(directory/'latest.json',latest)
            if finished:
                write_json(directory/'final.json',latest)
                return
            elapsed = (now()-captured).total_seconds()
            time.sleep(max(1,min(60-elapsed,(planned_end-now()).total_seconds())))


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory',required=True,type=Path)
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--frozen',required=True,type=Path)
    args=parser.parse_args()
    collect(args.directory,args.config,args.frozen)

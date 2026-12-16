"""Read-only, retried integrity policy. v4 never changes historical v3 verdicts."""
from hashlib import sha256
from datetime import datetime, timezone
from copy import deepcopy
import json
from pathlib import Path
import time

from soak_missing_events import PERSISTENT, classify, missing_ids, replace_json
import vector_health as health


def qdrant_self_check(*, skip_documents=(), retry_subjects=(), sample_size=None):
    from qdrant_client import models

    skipped = set(skip_documents)
    subjects, verified = set(retry_subjects), set()
    checked, total, ignored, missing, errors = 0, 0, 0, [], []
    fields = ['document_id', 'physical_id', 'chunk_id', 'filename']
    with health.qdrant_connection.client(timeout=30) as client:
        def check(point):
            nonlocal checked
            checked += 1
            try:
                if not isinstance(point.vector, list) or not point.vector:
                    raise ValueError('missing_dense_vector')
                result = client.query_points(health.COLLECTION_NAME, query=point.vector,
                    query_filter=models.Filter(must=[models.HasIdCondition(has_id=[point.id])]),
                    limit=1, with_payload=False, with_vectors=False)
                payload = point.payload or {}
                if str(point.id) not in {str(row.id) for row in result.points}:
                    missing.append(dict(point_id=str(point.id), physical_id=payload.get('physical_id'),
                        chunk_id=payload.get('chunk_id'), filename=payload.get('filename')))
                elif payload.get('physical_id') in subjects:
                    verified.add(payload['physical_id'])
            except Exception as error:
                errors.append(dict(point_id=str(point.id), error=type(error).__name__ + ': ' + str(error)))

        offset = None
        candidates = []
        while True:
            points, offset = client.scroll(health.COLLECTION_NAME, offset=offset, limit=128,
                                           with_vectors=sample_size is None, with_payload=fields)
            for point in points:
                total += 1
                if (point.payload or {}).get('document_id') in skipped:
                    ignored += 1
                elif sample_size is None:
                    check(point)
                else:
                    candidates.append(point.id)
            if offset is None:
                break
        if sample_size is not None and candidates:
            chosen = sorted(candidates, key=lambda identity: sha256(str(identity).encode()).digest())[:sample_size]
            for start in range(0, len(chosen), 128):
                batch = chosen[start:start + 128]
                records = client.retrieve(health.COLLECTION_NAME, ids=batch, with_vectors=True, with_payload=fields)
                absent = set(batch) - {point.id for point in records}
                errors.extend(dict(point_id=str(identity), error='point_disappeared_during_check') for identity in absent)
                for point in records:
                    check(point)
    report = dict(ok=not missing and not errors, mode='full' if sample_size is None else 'sample',
        total_points=total, checked_points=checked, skipped_rebuild_points=ignored, coverage_complete=checked == total,
        eligible_coverage_complete=checked + ignored == total, unindexed_points=len(missing),
        missing=missing, query_errors=errors)
    if subjects:
        report['verified_retry_subjects'] = sorted(verified)
    return report


def integrity_ok(report):
    return report.get('qdrant_index_integrity', {}).get('ok') is True


def update_observations(path, report, persistent_events):
    path = Path(path)
    with health.vector_sync.mutation_lock():
        old = json.loads(path.read_bytes()) if path.exists() else {}
        binding = {'collection': health.COLLECTION_NAME, 'data_dir': str(health.db.DATA.resolve())}
        if old and any(old.get(key) != value for key, value in binding.items()):
            raise ValueError('persistent_evidence_collection_binding_mismatch')
        identities = set(old.get('persistent_missing_physical_ids', []))
        identities.update(event['physical_id'] for event in persistent_events)
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_json(path, dict(**binding, checked_at=report['checked_at'],
                               persistent_missing_physical_ids=sorted(identities)))
    return str(path)


def check_with_retries(*, since=None, rules_version='v4', delay_seconds=30,
                       observation_path=None, check=None, sleeper=None):
    if rules_version not in {'v3', 'v4'}:
        raise ValueError('unsupported_integrity_rules_version')
    if not 30 <= delay_seconds <= 60:
        raise ValueError('integrity_retry_interval_requires_30_to_60_seconds')
    sleeper = sleeper or time.sleep
    subjects = set()

    def once():
        # The check owns the mutation lock. The retry delay leaves it available.
        return health.check_health(since=since, retry_subjects=subjects)

    attempts = []
    check = check or once
    for number in range(1, 4):
        try:
            report = check()
        except Exception as error:
            report = dict(ok=False, checked_at=health.utc_text(datetime.now(timezone.utc)),
                error=type(error).__name__ + ': ' + str(error))
        attempts.append(dict(attempt=number, checked_at=health.utc_text(datetime.now(timezone.utc)),
                             integrity_ok=integrity_ok(report), report=report))
        if integrity_ok(report) or number == 3:
            break
        subjects.update(missing_ids(report, 'qdrant'))
        sleeper(delay_seconds)
    result = deepcopy(report)
    result['rules_version'] = rules_version
    events = classify(attempts)
    persistent_events = [event for event in events if event['classification'] == PERSISTENT]
    result['integrity_retry'] = dict(max_attempts=3, delay_seconds=delay_seconds,
        attempts=attempts, recovered_after_retry=len(attempts)>1 and integrity_ok(report),
        events=events, transient_missing=len(events) - len(persistent_events), persistent_missing=len(persistent_events))
    hard_failures=[]
    for attempt in attempts:
        metrics=attempt['report'].get('migration_metrics',{})
        if (metrics.get('mismatched_documents') or metrics.get('pending_sync_failures')
                or metrics.get('pending_retirements') or any(metrics.get('index_errors',{}).values())
                or metrics.get('invalid_qdrant_points')
                or metrics.get('cohort_purity_ok') is False):
            hard_failures.append(attempt['attempt'])
    if hard_failures:
        result['ok']=False
        if 'migration_metrics' in result:
            result['migration_metrics']['ok']=False
        result['integrity_retry']['hard_failure_attempts']=hard_failures
    if observation_path is not None and not report.get('error'):
        result['persistent_missing_file'] = update_observations(observation_path, report, persistent_events)
    return result

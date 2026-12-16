"""Classify and archive retried vector visibility events from soak probes."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean
from tempfile import NamedTemporaryFile
from urllib.parse import quote


TRANSIENT = 'transient_missing'
PERSISTENT = 'persistent_missing'


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def missing_ids(report, backend):
    if backend == 'chroma':
        return set(report.get('unindexed_ids', []))
    return {point['physical_id'] for point in report.get('qdrant_index_integrity', {}).get('missing', [])
            if point.get('physical_id')}


def fully_checked(report, backend, identity):
    if backend == 'qdrant':
        check = report.get('qdrant_index_integrity', {})
        targets = check.get('verified_retry_subjects')
        if targets is not None:
            return identity in targets
        return check.get('coverage_complete') is True and not check.get('query_errors')
    single = report.get('index_integrity', {})
    groups = report.get('duplicate_vector_groups', {})
    targets = report.get('checked_chroma_retry_subjects')
    covered = single.get('coverage_complete') is True and not groups.get('skipped_rebuild_points')
    if targets is not None:
        covered = identity in targets and single.get('eligible_coverage_complete') is True
    return (covered and bool(groups)
            and not single.get('query_errors') and not single.get('unexpected_results')
            and not groups.get('query_errors'))


def classify(attempts):
    """One event per backend and point in a probe; unknown checks cannot prove recovery."""
    if len(attempts) < 2:
        return []
    events = []
    for backend in ('chroma', 'qdrant'):
        missing = [missing_ids(attempt['report'], backend) for attempt in attempts]
        for identity in sorted(set().union(*missing)):
            observations = [index for index, ids in enumerate(missing) if identity in ids]
            first, last = observations[0], observations[-1]
            failed_at = attempts[first]['checked_at']
            recovered_at = None
            if last == len(attempts) - 1:
                classification = PERSISTENT
            else:
                recovered_at = next((attempt['checked_at'] for attempt in attempts[last + 1:]
                                     if fully_checked(attempt['report'], backend, identity)), None)
                if recovered_at is None:
                    continue
                classification = TRANSIENT
            events.append(dict(backend=backend, physical_id=identity, classification=classification,
                               first_failed_at=failed_at, recovered_at=recovered_at,
                               recovery_seconds=(instant(recovered_at) - instant(failed_at)).total_seconds()
                               if recovered_at else None, blocks_acceptance=classification == PERSISTENT))
    return events


def slug(value):
    return instant(value).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def replace_json(path, value):
    data = json_bytes(value)
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        temporary.write(data)
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def preserve(path, value, *, raw=False):
    if not path.exists():
        if not raw:
            value = json_bytes(value)
        with path.open('xb') as stream:
            stream.write(value)
    elif (path.read_bytes() if raw else json.loads(path.read_bytes())) != value:
        raise ValueError(f'evidence_conflict: {path}')
    return sha256(path.read_bytes()).hexdigest()


def archive_window(directory, *, until):
    directory = Path(directory).resolve()
    start_text = json.loads((directory / 'start.json').read_bytes())['started_at']
    started_at = instant(start_text)
    evidence = directory / 'evidence'
    evidence.mkdir(exist_ok=True)
    summary_path = evidence / 'event-classification-summary.json'
    previous = json.loads(summary_path.read_bytes()) if summary_path.exists() else {}
    metadata = {event.get('physical_id', event['chunk_id']): event for event in previous.get('events', [])}
    stale_path = directory / 'stale_missing.json'
    points = (json.loads(stale_path.read_bytes()).get('points', []) if stale_path.exists() else [])
    metadata.update({point['physical_id']: point.get('metadata') or {} for point in points})
    events, manifest = [], {}
    for source in sorted((directory / 'health-probes').glob('*.json')):
        raw = source.read_bytes()
        probe = json.loads(raw)
        if instant(probe['started_at']) < started_at or instant(probe['finished_at']) > until:
            continue
        retry = probe['report'].get('integrity_retry', {})
        attempts = retry.get('attempts', [])
        for attempt in attempts:
            report = attempt['report']
            metadata.update(report.get('chroma_unindexed_metadata', {}))
            metadata.update({point['physical_id']: point for point in
                report.get('qdrant_index_integrity', {}).get('missing', [])
                if point.get('physical_id') and point.get('chunk_id')})
        for event in classify(attempts):
            physical_id = event['physical_id']
            point = metadata.get(physical_id, {})
            chunk_id = point.get('chunk_id', physical_id)
            # Legacy stores use the same ID for both. Managed IDs can share a logical chunk.
            id_suffix = quote(chunk_id, safe='-_')
            if chunk_id != physical_id:
                id_suffix += f'-{sha256(physical_id.encode()).hexdigest()[:16]}'
            if event['backend'] == 'qdrant':
                id_suffix += '-qdrant'
            event_id = f"{slug(event['first_failed_at'])}-{id_suffix}"
            copy = evidence / f'{event_id}-source-probe.json'
            manifest[copy.name] = preserve(copy, raw, raw=True)
            artifacts = []
            for attempt in attempts:
                at = attempt['checked_at']
                if instant(at) < instant(event['first_failed_at']):
                    continue
                report = attempt['report']
                qdrant = report.get('qdrant_index_integrity')
                prefix = f'{slug(at)}-{id_suffix}'
                number = attempt['attempt']
                status = ('missing' if physical_id in missing_ids(report, event['backend'])
                          else 'recovered' if at == event['recovered_at'] else 'checked')
                full = evidence / f'{prefix}-attempt{number}-{status}.json'
                manifest[full.name] = preserve(full, attempt)
                self_check = None
                if qdrant is not None:
                    self_check = evidence / f'{prefix}-qdrant-self-check.json'
                    manifest[self_check.name] = preserve(self_check, dict(checked_at=at, chunk_id=chunk_id,
                        source_probe=str(source), qdrant_index_integrity=qdrant))
                artifacts.append(dict(attempt=number, checked_at=at, full_report=full.name,
                    qdrant_self_check=self_check.name if self_check else None, qdrant_ok=bool(qdrant and qdrant.get('ok')),
                    qdrant_checked_points=qdrant.get('checked_points') if qdrant else None,
                    qdrant_total_points=qdrant.get('total_points') if qdrant else None,
                    qdrant_full_coverage=bool(qdrant and qdrant.get('coverage_complete'))))
            events.append(dict(**event, event_id=event_id, chunk_id=chunk_id, filename=point.get('filename'),
                retry_delay_seconds=retry.get('delay_seconds'), qdrant_all_attempts_ok=all(
                    a['qdrant_ok'] and a['qdrant_full_coverage'] for a in artifacts), original_probe=f'health-probes/{source.name}',
                source_probe=copy.name, source_sha256=manifest[copy.name], artifacts=artifacts))
    events.sort(key=lambda event: instant(event['first_failed_at']))
    transient = [event for event in events if event['classification'] == TRANSIENT]
    elapsed = (until - started_at).total_seconds() / 3600
    local = timezone(timedelta(hours=8))
    hourly = Counter(instant(event['first_failed_at']).astimezone(local).strftime('%Y-%m-%d %H:00 %z')
                     for event in transient if event['backend'] == 'chroma')
    summary = dict(captured_at=until.isoformat(), started_at=start_text, unit='one backend/chunk/probe',
        transient_missing=len(transient), persistent_missing=len(events) - len(transient),
        mean_transient_recovery_seconds=mean([event['recovery_seconds'] for event in transient]) if transient else None,
        elapsed_hours=elapsed, transient_events_per_hour=len(transient) / elapsed if elapsed > 0 else None,
        chroma_transient_by_hour=dict(hourly), events=events,
        policy={TRANSIENT: 'record; nonblocking', PERSISTENT: 'record in collection-bound stale_missing.json; blocks acceptance'})
    for name in ('event-classification-summary.json', 'missing-events.json'):
        path = evidence / name
        replace_json(path, summary)
        manifest[name] = sha256(path.read_bytes()).hexdigest()
    replace_json(evidence / 'sha256-manifest.json', manifest)
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--until', required=True, type=instant)
    args = parser.parse_args()
    summary = archive_window(args.directory, until=args.until)
    print(json.dumps({key: value for key, value in summary.items() if key != 'events'}, ensure_ascii=False))

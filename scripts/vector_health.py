"""Read-only Qdrant patrol against SQL chunk counts, the ledger, and citation checks."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'backend'), str(ROOT / 'scripts')]

import db
import qdrant_connection
import vector_sync
from vector_sql import readonly_sql
from vector_store import COLLECTION_NAME

INDEX_ERRORS = ('index_vector_missing', 'index_vector_mismatch')
MODEL_QUALITY_REASONS = ('content_mismatch', 'missing_citation')


def model_quality(checks):
    """Raw observations, not defect rates or automatic attribution to the model."""
    rows = list(checks)
    answers = {(row['conversation_id'], row['message_id']) for row in rows}
    result = {}
    for reason in MODEL_QUALITY_REASONS:
        selected = [row for row in rows if row['reason'] == reason]
        affected = {(row['conversation_id'], row['message_id']) for row in selected}
        result[reason] = dict(events=len(selected), affected_answers=len(affected),
            affected_answer_rate=len(affected) / len(answers) if answers else None,
            events_per_answer=len(selected) / len(answers) if answers else None)
    return dict(completed_answers_with_checks=len(answers), reasons=result)


def utc_text(value):
    return value.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def parse_since(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('since_requires_timezone')
    return utc_text(parsed)


def rebuild_inflight(documents):
    return {identity for identity,row in documents.items()
            if row.get('status') in {'queued','indexing'} and row.get('index_generation')}


def sql_snapshot(*, since=None, now=None):
    instant = now or datetime.now(timezone.utc)
    last_day = utc_text(instant - timedelta(hours=24))
    with readonly_sql() as connection:
        if not db.mysql_enabled():
            connection.execute('BEGIN')
        documents = {row['id']: dict(row) for row in connection.execute(
            'SELECT id,kb_id,filename,status,source_indexed,version,index_generation,published_index_attempt_no FROM documents ORDER BY id')}
        chunk_counts = Counter({row['document_id']: row['parts'] for row in connection.execute(
            'SELECT document_id,count(*) AS parts FROM document_chunks GROUP BY document_id')})
        failures = [dict(row) for row in connection.execute('SELECT id,synced_at,created_at FROM vector_sync_failures')]
        pending_retirements = connection.execute('SELECT count(*) FROM vector_retirement_jobs WHERE finished_at IS NULL').fetchone()[0]
        def reasons(start):
            return {row['reason']: row['count'] for row in connection.execute('''
                SELECT reason,count(*) AS count FROM citation_checks
                WHERE created_at>=? AND reason IS NOT NULL GROUP BY reason ORDER BY reason
            ''', (start,))}
        recent = reasons(last_day)
        selected = reasons(since) if since else recent
        def quality(start):
            return model_quality(connection.execute('''
                SELECT c.conversation_id,c.message_id,c.reason FROM citation_checks c
                JOIN messages m ON m.id=c.message_id AND m.conversation_id=c.conversation_id
                    AND m.role='assistant' AND m.status='done'
                WHERE c.created_at>=?
            ''', (start,)))
        recent_quality = quality(last_day)
        selected_quality = quality(since) if since else recent_quality
    return dict(documents=documents, chunk_counts=chunk_counts, inflight_rebuilds=sorted(rebuild_inflight(documents)),
                pending_sync_failures=sum(row['synced_at'] is None for row in failures),
                failure_ids=[row['id'] for row in failures], citation_checks_24h=recent,
                failure_ids_since_window=[row['id'] for row in failures if since and row['created_at'] >= since],
                citation_window_start=since or last_day, citation_checks_selected_window=selected,
                index_errors={reason: selected.get(reason, 0) for reason in INDEX_ERRORS},
                model_quality_metrics=dict(label='model-side quality observations', participates_in_migration_acceptance=False,
                    last_24h=recent_quality, selected_window=selected_quality,
                    attribution_note='content_mismatch is overloaded: vector/SQL inconsistency must be investigated separately; the reason alone does not prove a model error.',
                    interpretation_note='missing_citation includes intentional empty-segment refusals. These are raw observations, not an unconditional defect rate.'),
                pending_retirements=pending_retirements)


def cohort_purity(points, documents, *, managed_mode):
    result = dict(total_points=0,legacy_points=0,managed_points=0,stale_generation_points=0,orphan_points=0,inflight_points=0)
    skipped=rebuild_inflight(documents)
    result['skipped_rebuild_points']=0
    for metadata in points:
        metadata = metadata if isinstance(metadata,dict) else {}
        result['total_points'] += 1
        if metadata.get('document_id') in skipped:
            result['skipped_rebuild_points']+=1
            continue
        managed = bool(metadata.get('operation_id')) and metadata.get('format') == 'v2'
        result['managed_points' if managed else 'legacy_points'] += 1
        document = documents.get(metadata.get('document_id'))
        if document is None:
            result['orphan_points'] += 1
        elif document.get('status') != 'ready' or not document.get('source_indexed'):
            result['inflight_points'] += 1
        elif (document.get('published_index_attempt_no') is not None and (
                metadata.get('operation_id') != document.get('index_generation')
                or metadata.get('attempt_no') != document.get('published_index_attempt_no')
                or metadata.get('version') != document.get('version'))):
            result['stale_generation_points'] += 1
        elif document.get('published_index_attempt_no') is None and managed:
            result['stale_generation_points'] += 1
    result['eligible_points']=result['total_points']-result['skipped_rebuild_points']
    result['legacy_ratio'] = result['legacy_points']/result['eligible_points'] if result['eligible_points'] else 0.
    result['enforced'] = managed_mode
    result['ok'] = not managed_mode or not (result['legacy_points'] or result['stale_generation_points'] or result['orphan_points'])
    return result


def inspect_cohorts(state):
    import index_runtime

    managed = index_runtime.mode_from_env() == 'new' or any(
        row.get('published_index_attempt_no') is not None for row in state['documents'].values())

    def payloads():
        offset = None
        with qdrant_connection.client(timeout=30) as client:
            while True:
                points, offset = client.scroll(COLLECTION_NAME, offset=offset, limit=512, with_vectors=False,
                    with_payload=['document_id', 'version', 'format', 'operation_id', 'attempt_no'])
                yield from (point.payload for point in points)
                if offset is None:
                    break

    qdrant = cohort_purity(payloads(), state['documents'], managed_mode=managed)
    return dict(managed_mode=managed, backends={'qdrant': qdrant}, ok=qdrant['ok'])


def qdrant_inventory():
    counts, invalid, offset = Counter(), [], None
    with qdrant_connection.client(timeout=30) as client:
        while True:
            points, offset = client.scroll(COLLECTION_NAME, offset=offset, limit=512,
                                           with_payload=['document_id'], with_vectors=False)
            for point in points:
                document = (point.payload or {}).get('document_id')
                if not isinstance(document, str) or not document:
                    invalid.append(str(point.id))
                else:
                    counts[document] += 1
            if offset is None:
                break
    return counts, invalid


def build_report(sql_chunks, qdrant, state, *, invalid_qdrant=(), index_integrity=None, purity=None):
    rows = []
    skipped = set(state.get('inflight_rebuilds', rebuild_inflight(state['documents'])))
    for document in sorted(sql_chunks.keys() | qdrant.keys() | state['documents'].keys()):
        source = state['documents'].get(document, {})
        expected, actual = sql_chunks.get(document, 0), qdrant.get(document, 0)
        rows.append(dict(document_id=document, filename=source.get('filename'), sql_status=source.get('status'),
                         sql_chunks=expected, qdrant=actual, difference=expected - actual))
    for row in rows:
        if row['document_id'] in skipped:
            row['comparison_status'] = 'skipped_rebuild_inflight'
    skipped_rows = [row for row in rows if row['document_id'] in skipped]
    mismatches = [row for row in rows if row['difference'] and row['document_id'] not in skipped]
    integrity = index_integrity or dict(mode='not_run', checked_points=0, coverage_complete=False,
                                        unindexed_points=0, ok=True, missing=[])
    purity = purity or dict(managed_mode=False, backends={}, ok=True)
    ok = not (mismatches or state['pending_sync_failures'] or any(state['index_errors'].values())
              or invalid_qdrant or not integrity['ok'] or not purity['ok'] or state.get('pending_retirements', 0))
    return dict(ok=ok, checked_at=utc_text(datetime.now(timezone.utc)),
                sql_chunks=sum(sql_chunks.values()), sql_documents=len(state['documents']),
                qdrant_points=sum(qdrant.values()) + len(invalid_qdrant), qdrant_documents=len(qdrant), documents=rows,
                mismatches=mismatches, mismatched_documents=len(mismatches), skipped_rebuild_inflight=skipped_rows,
                pending_sync_failures=state['pending_sync_failures'], failure_ids=state['failure_ids'],
                failure_ids_since_window=state.get('failure_ids_since_window', []),
                citation_checks_24h=state['citation_checks_24h'], citation_window_start=state['citation_window_start'],
                citation_checks_selected_window=state['citation_checks_selected_window'], index_errors=state['index_errors'],
                migration_metrics=dict(ok=ok, mismatched_documents=len(mismatches),
                    pending_sync_failures=state['pending_sync_failures'], index_errors=state['index_errors'],
                    unindexed_points=integrity['unindexed_points'], qdrant_index_integrity_ok=integrity['ok'],
                    cohort_purity_ok=purity['ok'], pending_retirements=state.get('pending_retirements', 0),
                    invalid_qdrant_points=len(invalid_qdrant)),
                qdrant_index_integrity=integrity, unindexed_points=integrity['unindexed_points'],
                cohort_purity=purity, pending_retirements=state.get('pending_retirements', 0),
                model_quality_metrics=state.get('model_quality_metrics', {}), invalid_qdrant_points=list(invalid_qdrant))


def check_health(*, since=None, integrity='full', sample_size=20, retry_subjects=()):
    from soak_integrity import qdrant_self_check

    if integrity not in {'full', 'sample'} or sample_size <= 0:
        raise ValueError('invalid_index_integrity_mode_or_sample_size')
    with vector_sync.mutation_lock():
        state = sql_snapshot(since=since)
        qdrant, invalid_qdrant = qdrant_inventory()
        purity = inspect_cohorts(state)
        audit = qdrant_self_check(skip_documents=state['inflight_rebuilds'], retry_subjects=retry_subjects,
                                  sample_size=sample_size if integrity == 'sample' else None)
        return build_report(state['chunk_counts'], qdrant, state, invalid_qdrant=invalid_qdrant,
                            purity=purity, index_integrity=audit)


def sampling_freshness(directory=None, *, max_age=180, now=None):
    """A live sampler heartbeat is not proof of a successful vector/SQL sample."""
    explicit = directory is not None
    if not explicit:
        active = ROOT / 'deploy/vector-soak/active.json'
        if not active.exists():
            return dict(ok=True,configured=False,reason='no_active_soak')
        try:
            source = json.loads(active.read_text(encoding='utf-8-sig'))
            if Path(source['data_dir']).resolve() != db.DATA.resolve():
                return dict(ok=True, configured=False, reason='active_soak_belongs_to_other_data_dir')
            directory = Path(source['directory'])
        except Exception as error:
            return dict(ok=False, configured=True, error='invalid_active_soak: '+str(error))
    try:
        from vector_soak_review import instant, read_jsonl
        rows, partial = read_jsonl(Path(directory)/'samples.jsonl')
        if not rows:
            raise ValueError('no_successful_sample')
        latest = rows[-1]
        captured = instant(latest['captured_at'])
        age = ((now or datetime.now(timezone.utc))-captured).total_seconds()
        return dict(ok=0<=age<=max_age, configured=True, directory=str(directory),
                    last_successful_sample_at=utc_text(captured), age_seconds=age, max_age_seconds=max_age,
                    partial_sample_tail=partial, reason=None if 0<=age<=max_age else 'sampling_stale_or_future')
    except Exception as error:
        return dict(ok=False, configured=True, directory=str(directory), error=type(error).__name__+': '+str(error))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--since', type=parse_since, help='Optional soak start (ISO8601 with timezone); still reports last 24h too')
    parser.add_argument('--report', type=Path, help='Optional JSON artifact; source SQL and vector stores remain read-only')
    parser.add_argument('--integrity', choices=['full', 'sample'], default='full', help='Self-vector single-ID audit on Qdrant; default full')
    parser.add_argument('--sample-size', type=int, default=20, help='Deterministic sample size when --integrity=sample')
    parser.add_argument('--soak-directory', type=Path, help='Explicit sampler evidence directory; otherwise uses active.json for this data source')
    parser.add_argument('--max-sample-age', type=int, default=180)
    parser.add_argument('--rules-version', choices=['v3','v4'],help='Retry integrity twice; v4 blocks persistent point failures')
    parser.add_argument('--persistent-missing', type=Path, help='Collection-bound persistent point evidence')
    args = parser.parse_args(argv)
    if args.rules_version is None:
        # Plain patrol follows the active v4 epoch only for this exact data source.
        active = ROOT/'deploy/vector-soak/active.json'
        if active.exists():
            source = json.loads(active.read_text(encoding='utf8'))
            if Path(source['data_dir']).resolve()==db.DATA.resolve():
                baseline = json.loads((Path(source['directory'])/'start.json').read_text(encoding='utf8'))
                if baseline.get('rules_version')=='v4':
                    args.rules_version='v4'
                    args.persistent_missing=args.persistent_missing or Path(source['directory'])/'persistent_missing.json'
    if args.max_sample_age <= 0:
        parser.error('--max-sample-age must be positive')
    try:
        if args.rules_version:
            if args.integrity!='full':
                parser.error('versioned soak requires full integrity checks')
            from soak_integrity import check_with_retries
            report = check_with_retries(since=args.since,rules_version=args.rules_version,observation_path=args.persistent_missing)
        else:
            report = check_health(since=args.since, integrity=args.integrity, sample_size=args.sample_size)
    except Exception as error:
        report = dict(ok=False, checked_at=utc_text(datetime.now(timezone.utc)),
                      error=type(error).__name__ + ': ' + str(error))
    freshness=sampling_freshness(args.soak_directory,max_age=args.max_sample_age)
    report['sampling_freshness']=freshness
    report['ok']=report['ok'] and freshness['ok']
    if freshness.get('configured'):
        try:
            directory=Path(freshness['directory'])
            baseline=json.loads((directory/'start.json').read_text(encoding='utf8'))
            if baseline.get('driver_required'):
                from soak_driver import driver_report
                traffic=driver_report(directory)
                report['soak_driver']=traffic
                report['ok']=report['ok'] and traffic['ok']
        except Exception as error:
            report.update(ok=False,soak_driver=dict(ok=False,error=str(error)))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

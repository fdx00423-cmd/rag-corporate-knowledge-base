"""Repeatable, read-only final review of all eight local soak conditions."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import vector_health as health
import switch_vector_read as service
import vector_soak as soak

MAX_SAMPLE_GAP_SECONDS = 180
MAX_HEALTH_AGE_SECONDS = 600
MIN_QA = 50
MIN_WRITES = 10


def instant(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp_requires_timezone')
    return parsed.astimezone(timezone.utc)


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def read_jsonl(path):
    """Read committed lines; a concurrent incomplete final write is not a sample."""
    if not path.exists():
        return [], False
    raw = path.read_bytes()
    partial = bool(raw and not raw.endswith(b'\n'))
    lines = raw.splitlines()
    if partial:
        lines = lines[:-1]
    return [json.loads(line) for line in lines if line.strip()], partial


def count_workload(since, until, activity):
    """Count proven completions, never admission/rebuild-request audit rows.

    Legacy SQL retains only the latest completed generation per surviving
    document. Its count is a conservative lower bound. Completion receipts can
    retain older successes; max(), rather than sum(), prevents double counting
    between independent evidence sources.
    """
    start, end = instant(since), instant(until)
    with health.readonly_sql() as sql:
        if not health.db.mysql_enabled():
            sql.execute('BEGIN')
        qa = sql.execute('''SELECT count(DISTINCT q.id) FROM messages a
            JOIN messages q ON q.id=(SELECT max(p.id) FROM messages p
                WHERE p.conversation_id=a.conversation_id AND p.role='user' AND p.id<a.id)
            WHERE a.role='assistant' AND a.status='done'
              AND coalesce(a.citation_status,'')<>'conversational'
              AND q.asked_at>? AND q.asked_at<=?''', (since, until)).fetchone()[0]
        published = [dict(row) for row in sql.execute('''
            SELECT t.operation_id,t.document_id,t.created_at,a.updated_at AS completed_at
            FROM document_index_tasks t JOIN document_index_attempts a
              ON a.operation_id=t.operation_id AND a.attempt_no=t.published_attempt_no
            WHERE t.state='published' AND a.state IN ('published','retired','cleaned')
              AND t.created_at>? AND t.created_at<=? AND a.updated_at<=?
        ''', (since, until, until))]
        legacy = [dict(row) for row in sql.execute('''
            SELECT d.id AS document_id,d.index_generation,min(c.indexed_at) AS first_chunk_at,
                   max(c.indexed_at) AS completed_at
            FROM documents d JOIN document_chunks c ON c.document_id=d.id AND c.version=d.version
            WHERE d.status='ready' AND d.source_indexed=1 AND d.published_index_attempt_no IS NULL
            GROUP BY d.id,d.index_generation
            HAVING min(c.indexed_at)>? AND max(c.indexed_at)<=?
        ''', (since, until))]
        if health.db.mysql_enabled():
            has_cutover = sql.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='index_cutover_state'").fetchone()[0]
        else:
            has_cutover = sql.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='index_cutover_state'").fetchone()[0]
        managed = bool(has_cutover and sql.execute('SELECT count(*) FROM index_cutover_state WHERE singleton=1').fetchone()[0])
        actions = ('删除知识库',) if managed else ('删除知识库', '删除文档')
        marks = ','.join('?' for _ in actions)
        deletes = [dict(row) for row in sql.execute(
            f'SELECT id,action,created_at FROM audit_events WHERE action IN ({marks}) AND created_at>? AND created_at<=?',
            (*actions, since, until))]
        removed = [dict(row) for row in sql.execute('''
            SELECT k.id,k.document_id,k.created_at FROM knowledge_changes k
            JOIN knowledge_bases b ON b.id=k.kb_id
            LEFT JOIN documents d ON d.id=k.document_id
            WHERE k.change_type='document_deleted' AND d.id IS NULL AND k.created_at>? AND k.created_at<=?
        ''', (since, until))] if managed else []
    db_keys = ({'publish:' + row['operation_id'] for row in published}
        | {'legacy:' + row['document_id'] + ':' + str(row['index_generation']) for row in legacy}
        | {'audit:' + str(row['id']) for row in deletes}
        | {'delete-document:' + row['document_id'] for row in removed})
    logs, partial = read_jsonl(activity)
    receipts, invalid, excluded = {}, [], dict(before_start=0, after_end=0, unsuccessful=0)
    for number, row in enumerate(logs, 1):
        try:
            at = instant(row['completed_at'])
            if at <= start:
                excluded['before_start'] += 1
                continue
            if at > end:
                excluded['after_end'] += 1
                continue
            if row.get('success') is not True:
                excluded['unsuccessful'] += 1
                continue
            operation = row['operation']
            if operation not in {'upload', 'rebuild', 'delete', 'delete_document', 'delete_kb'}:
                raise ValueError('unsupported_write_operation')
            owner = row.get('kb_id') if operation == 'delete_kb' else row.get('document_id')
            if not owner:
                raise ValueError('write_identity_required')
            expected_points = row.get('sql_chunks', row.get('chroma_points'))
            if (not integer(expected_points) or not integer(row.get('qdrant_points'))
                    or expected_points != row['qdrant_points'] or row.get('pending_sync_failures') != 0):
                raise ValueError('write_completion_vector_evidence_invalid')
            key = row.get('operation_id') or row.get('event_id')
            if not isinstance(key, str) or not key.strip():
                raise ValueError('write_operation_or_event_id_required')
            signature = (operation, owner, health.utc_text(at), expected_points, row['qdrant_points'])
            if key in receipts and receipts[key] != signature:
                raise ValueError('conflicting_duplicate_write_receipt')
            receipts[key] = signature
        except Exception as error:
            invalid.append(dict(line=number, error=type(error).__name__ + ': ' + str(error)))
    return dict(real_qa=qa, successful_writes=max(len(db_keys), len(receipts)),
        db_proven_successful_writes=len(db_keys), log_proven_successful_writes=len(receipts),
        count_is_conservative_lower_bound=True,
        method='distinct completed user asks; max(deduplicated DB completions, deduplicated successful completion receipts), never request audit counts',
        legacy_history_note='SQL retains only the latest surviving legacy generation; older rebuild/deletion history needs completion receipts. Missing history is never inferred as success.',
        db_evidence=dict(published_tasks=published, surviving_legacy_generations=legacy,
                         completed_delete_audits=deletes, completed_managed_deletes=removed),
        receipt_errors=invalid, receipt_excluded=excluded, partial_receipt_tail=partial)


def inspect_history(baseline, samples, latest, now):
    start = instant(baseline['started_at'])
    times, errors, violations = [start], [], set()
    rss = [baseline['rss_bytes']]
    connections = [baseline['qdrant_connections']['established_total']]
    for index, row in enumerate(samples, 1):
        try:
            at = instant(row['captured_at'])
            if instant(row['started_at']) != start or at <= times[-1] or at > now:
                raise ValueError('sample_epoch_or_time_order_invalid')
            if row.get('samples', index) != index:
                raise ValueError('sample_sequence_reset_or_gap')
            if not integer(row['rss_bytes'], 1) or not integer(row['qdrant_connections']['established_total']):
                raise ValueError('sample_memory_or_connections_missing')
            for key in ['pending_sync_failures', 'new_failure_records', 'mismatched_documents', 'qdrant_health_unavailable']:
                if not integer(row[key]):
                    raise ValueError('invalid_sample_counter: ' + key)
            if not all(integer(row['index_errors'][key]) for key in health.INDEX_ERRORS):
                raise ValueError('sample_index_errors_missing')
            checked = instant(row['vector_health_checked_at'])
            if checked > at or (at - checked).total_seconds() > MAX_HEALTH_AGE_SECONDS:
                raise ValueError('historical_vector_health_stale')
            times.append(at)
            rss.append(row['rss_bytes'])
            connections.append(row['qdrant_connections']['established_total'])
            violations.update(row.get('violations', []))
        except Exception as error:
            errors.append(dict(sample=index, error=type(error).__name__ + ': ' + str(error)))
    if latest.get('status') in {'failed', 'observation_error'}:
        errors.append(dict(error='observer_' + latest['status'], detail=latest.get('error', latest.get('violations'))))
    if len(times) <= 2:
        errors.append(dict(error='insufficient_historical_samples'))
    gaps = [dict(start=health.utc_text(a), end=health.utc_text(b), seconds=(b-a).total_seconds())
            for a,b in zip(times,times[1:]+[now]) if (b-a).total_seconds()>MAX_SAMPLE_GAP_SECONDS]
    if gaps:
        errors.append(dict(error='observation_gap', ranges=gaps))
    if violations:
        errors.append(dict(error='historical_violation', violations=sorted(violations)))
    return dict(ok=not errors, samples=len(samples), allowed_max_gap_seconds=MAX_SAMPLE_GAP_SECONDS,
        last_sample_at=health.utc_text(times[-1]), observed_hours=(times[-1]-start).total_seconds()/3600,
        errors=errors, violations=sorted(violations), rss=rss, connections=connections)


def inspect_log(baseline):
    path = Path(baseline['log_path'])
    offset = baseline['log_offset']
    if not integer(offset) or path.stat().st_size < offset:
        raise ValueError('soak_log_truncated')
    prefix = hashlib.sha256()
    needle = b'qdrant_health_unavailable'
    count, carry = 0, b''
    with path.open('rb') as handle:
        remaining = offset
        while remaining:
            block = handle.read(min(65536, remaining))
            if not block:
                raise ValueError('soak_log_truncated_during_read')
            prefix.update(block); remaining -= len(block)
        if baseline.get('log_prefix_sha256') and prefix.hexdigest() != baseline['log_prefix_sha256']:
            raise ValueError('soak_log_prefix_changed_or_rotated')
        end = path.stat().st_size
        remaining = end-offset
        while remaining:
            block = handle.read(min(65536, remaining))
            if not block:
                raise ValueError('soak_log_truncated_during_read')
            combined = carry+block
            count += combined.count(needle)
            carry = combined[-(len(needle)-1):]
            remaining -= len(block)
    return dict(ok=True, occurrences=count, path=str(path), start_offset=offset, end_offset=end,
        prefix_anchor='sha256' if baseline.get('log_prefix_sha256') else 'legacy_offset_and_continuous_observer',
        checked_at=health.utc_text(datetime.now(timezone.utc)))


def evaluate(baseline, samples, latest, evidence, now):
    """All eight verdicts are computed here; no manual verdict/override input."""
    start = instant(baseline['started_at'])
    history = inspect_history(baseline, samples, latest, now)
    source_ok = evidence.get('source_binding', {}).get('ok') is True
    continuous = history['ok'] and source_ok
    state = evidence.get('sql') or {}
    current = evidence.get('health') or {}
    load = evidence.get('workload') or {}
    process = evidence.get('process')
    connection = evidence.get('connections')
    logfile = evidence.get('log') or {}
    identity_ok = bool(process and process.get('started') == baseline['server']['started'])
    pending_new = set(state.get('failure_ids', []))-set(baseline['vector_health']['failure_ids'])
    history_pending = any(row.get('pending_sync_failures', 1) or row.get('new_failure_records', 1) for row in samples)
    history_drift = any(row.get('mismatched_documents', 1) for row in samples)
    history_index = any(any(row.get('index_errors', {}).get(key, 1) for key in health.INDEX_ERRORS) for row in samples)
    rss_end = process.get('rss_bytes') if process else None
    rss_values = history['rss']+([rss_end] if integer(rss_end,1) else [])
    conn_end = connection.get('established_total') if connection else None
    conn_values = history['connections']+([conn_end] if integer(conn_end) else [])
    rss_trend = soak.trend(rss_values)
    conn_trend = soak.trend(conn_values)
    rss_growth = (rss_end/baseline['rss_bytes']-1) if integer(rss_end,1) else None
    elapsed = (now-start).total_seconds()
    maximum_logged = max([row.get('qdrant_health_unavailable', 0) for row in samples] or [0])
    counts = current.get('mismatched_documents')
    conditions = {}
    def add(number, rule, passed, **measured):
        conditions[str(number)] = dict(rule=rule, passed=bool(passed), measured=measured)
    add(1, '时间跨度至少24小时', elapsed>=86400,
        started_at=health.utc_text(start), reviewed_at=health.utc_text(now), elapsed_hours=elapsed/3600, required_hours=24)
    add(2, '起点之后至少50次完成问答、10次有成功证据的写入',
        source_ok and load.get('real_qa',-1)>=MIN_QA and load.get('successful_writes',-1)>=MIN_WRITES
        and not load.get('receipt_errors') and not load.get('partial_receipt_tail',False),
        real_qa=load.get('real_qa'), successful_writes=load.get('successful_writes'),
        required_qa=MIN_QA, required_writes=MIN_WRITES, evidence=load)
    add(3, '待同步与待清退为0，期间没有新增失败记录（包括已补偿记录）',
        continuous and state.get('pending_sync_failures')==0 and state.get('pending_retirements')==0
        and current.get('pending_sync_failures')==0 and current.get('pending_retirements')==0
        and not (set(current.get('failure_ids', []))-set(baseline['vector_health']['failure_ids']))
        and not pending_new and not state.get('failure_ids_since_window') and not history_pending,
        pending_sync_failures=state.get('pending_sync_failures'),pending_retirements=state.get('pending_retirements'),
        vector_snapshot_pending=current.get('pending_sync_failures'),vector_snapshot_retirements=current.get('pending_retirements'),
        new_failure_ids=sorted(pending_new),historical_nonzero=history_pending,continuous_evidence=continuous)
    add(4, '逐文档两库点位数差异为0', continuous and current.get('mismatched_documents')==0
        and not current.get('invalid_chroma_points') and not current.get('invalid_qdrant_points') and not history_drift
        and not current.get('skipped_rebuild_inflight'),
        mismatched_documents=counts,mismatches=current.get('mismatches'),
        skipped_rebuild_inflight=current.get('skipped_rebuild_inflight',[]),
        historical_skipped_samples=[dict(captured_at=row['captured_at'],documents=row['skipped_rebuild_inflight'])
            for row in samples if row.get('skipped_rebuild_inflight')],
        documents=current.get('documents'),sql_chunks=current.get('sql_chunks'),qdrant_points=current.get('qdrant_points'),
        historical_drift=history_drift,continuous_evidence=continuous)
    add(5, '起点之后citation_checks索引类异常为0', continuous and bool(state.get('index_errors'))
        and not any(state['index_errors'].values()) and not history_index,
        index_errors=state.get('index_errors'),historical_index_error=history_index,continuous_evidence=continuous)
    if baseline.get('rules_version')=='v2':
        from soak_rss import verdict
        memory=verdict(baseline,samples,process,now)
        memory_passed=memory.pop('passed')
        add(6,'v2：相对预热中位数RSS增长<10%，且稳态斜率<2 MB/小时或R²<0.7',
            continuous and memory_passed,continuous_evidence=continuous,**memory)
    else:
        add(6, '已作废v1：冷启动RSS增长<10%，无单调上升（仅历史对照）',
            continuous and identity_ok and integer(rss_end,1) and rss_end*10<baseline['rss_bytes']*11
            and not rss_trend['nondecreasing_with_growth'],
            baseline_rss_bytes=baseline['rss_bytes'],current_rss_bytes=rss_end,growth_fraction=rss_growth,
            same_process=identity_ok,baseline_process=baseline['server'],current_process=process,
            trend=rss_trend,continuous_evidence=continuous)
    add(7, 'Qdrant连接数不单调增长', continuous and identity_ok and integer(conn_end)
        and not conn_trend['nondecreasing_with_growth'],current_connections=conn_end,trend=conn_trend,
        continuous_evidence=continuous)
    add(8, 'qdrant_health_unavailable出现0次',continuous and logfile.get('ok') and logfile.get('occurrences')==0
        and maximum_logged==0,full_log=logfile,historical_max_occurrences=maximum_logged,continuous_evidence=continuous)
    passed = all(row['passed'] for row in conditions.values())
    return dict(ok=passed,passed=passed,status='passed' if passed else 'not_passed',
        rules_version=baseline.get('rules_version','v1'),started_at=health.utc_text(start),reviewed_at=health.utc_text(now),conditions=conditions,
        failed_conditions=[key for key,value in conditions.items() if not value['passed']],
        evidence_integrity={key:value for key,value in history.items() if key not in {'rss','connections'}},
        source_binding=evidence.get('source_binding'),probe_errors=evidence.get('probe_errors',{}),
        manual_endpoint_review_required=False,criteria_waived=False,
        observation_note='Continuity is evaluated at the recorded sampling cadence; gaps over180s or a failed observer invalidate interval evidence. No epoch is reset by review.')


def review(directory):
    if (directory/'INVALIDATED.json').exists():
        raise ValueError('soak_epoch_invalidated; original evidence retained')
    baseline=json.loads((directory/'start.json').read_text(encoding='utf-8-sig'))
    if baseline.get('rules_version')!='v2':
        raise ValueError('obsolete_soak_rules_v1; condition_6_cold_baseline_retired')
    if not integer(baseline.get('rss_bytes'),1):
        raise ValueError('baseline_rss_required')
    instant(baseline['started_at'])
    errors={}
    def probe(name,call):
        try:return call()
        except Exception as error:
            errors[name]=type(error).__name__+': '+str(error)
            return None
    expected=Path(baseline.get('data_dir', service.ROOT/'backend/data')).resolve()
    binding=dict(ok=health.db.DATA.resolve()==expected,expected_data_dir=str(expected),actual_data_dir=str(health.db.DATA.resolve()),
        origin='captured' if baseline.get('data_dir') else 'legacy_native_controller_default')
    sql=probe('sql',lambda:health.sql_snapshot(since=baseline['started_at']))
    current=probe('health',lambda:health.check_health(since=baseline['started_at']))
    process=probe('process',lambda:service.process_info(baseline['server']['pid']))
    connection=probe('connections',lambda:soak.connections(baseline['container']))
    logfile=probe('log',lambda:inspect_log(baseline))
    until=health.utc_text(datetime.now(timezone.utc))
    workload=probe('workload',lambda:count_workload(baseline['started_at'],until,directory/'activity.jsonl'))
    if baseline.get('driver_required'):
        from soak_driver import driver_report
        driver=probe('driver',lambda:driver_report(directory))
        if workload is not None:
            workload['driver']=driver
            if not driver or not driver['ok']:
                workload.setdefault('receipt_errors',[]).append(dict(error='driver_failure_rate_nonzero_or_evidence_missing'))
    # A full inventory may take time; include observations committed while it ran.
    samples,partial=read_jsonl(directory/'samples.jsonl')
    latest=json.loads((directory/'latest.json').read_text(encoding='utf-8-sig'))
    for name in ['observation-errors.jsonl','resident-errors.jsonl']:
        if (directory/name).exists() and (directory/name).stat().st_size:
            latest=dict(status='observation_error',error=name+' retains historical failure')
    result=evaluate(baseline,samples,latest,dict(sql=sql,health=current,workload=workload,process=process,
        connections=connection,log=logfile,source_binding=binding,probe_errors=errors),datetime.now(timezone.utc))
    result.update(directory=str(directory.resolve()),partial_sample_tail=partial)
    return result


def failure_report(error):
    return dict(ok=False,passed=False,status='not_passed',conditions={str(i):dict(passed=False,
        rule='无法收集完整复核证据',measured={'error':type(error).__name__+': '+str(error)}) for i in range(1,9)},
        failed_conditions=[str(i) for i in range(1,9)],manual_endpoint_review_required=False,criteria_waived=False)


def conclusion(report):
    lines=['最终复核：'+('通过（8/8）' if report['passed'] else '未通过；未满足条件：'+','.join(report['failed_conditions']))]
    for key,row in report['conditions'].items():
        lines.append(f"{key}. {'通过' if row['passed'] else '未通过'} — {row['rule']}")
    if not report.get('evidence_integrity',{}).get('ok',True):
        lines.append('连续观测证据不完整或出现历史异常；不能用当前健康状态覆盖过去的缺口。')
    return '\n'.join(lines)

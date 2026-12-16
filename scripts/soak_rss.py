"""Versioned steady-state RSS rule. MB means 1,000,000 bytes."""
from datetime import datetime, timezone
import math
from statistics import median

RULE_VERSION = 'v2'
BASELINE_REASON = '修正基线时间点，不是放宽阈值；冷启动初始化阶跃不属于稳态泄漏。原相对冷启动<10%判据作废。'


def instant(value):
    result=datetime.fromisoformat(value.replace('Z','+00:00'))
    if result.tzinfo is None:
        raise ValueError('rss_timestamp_requires_timezone')
    return result.astimezone(timezone.utc)


def regression(points):
    """OLS in actual elapsed hours, not ordinal sample numbers."""
    if len(points)<2:
        return dict(available=False,samples=len(points),reason='at_least_two_distinct_timestamps_required')
    origin=instant(points[0]['captured_at'])
    xs=[(instant(row['captured_at'])-origin).total_seconds()/3600 for row in points]
    ys=[row['rss_bytes']/1_000_000 for row in points]
    if any(not math.isfinite(y) or y<=0 for y in ys) or any(a>=b for a,b in zip(xs,xs[1:])):
        raise ValueError('rss_values_or_time_order_invalid')
    xbar,ybar=sum(xs)/len(xs),sum(ys)/len(ys)
    xx=sum((x-xbar)**2 for x in xs)
    xy=sum((x-xbar)*(y-ybar) for x,y in zip(xs,ys))
    yy=sum((y-ybar)**2 for y in ys)
    slope=xy/xx
    r2=min(1.,max(0.,xy*xy/(xx*yy))) if yy else 0.
    return dict(available=True,samples=len(points),start=points[0]['captured_at'],end=points[-1]['captured_at'],
        span_hours=xs[-1],slope_MB_per_hour=slope,r_squared=r2,unit='MB=1000000 bytes')


def validate_warmup(warmup, server):
    if warmup.get('rules_version')!=RULE_VERSION:
        raise ValueError('rss_warmup_rules_version_mismatch')
    questions=warmup['questions']
    samples=warmup['samples']
    if len(questions)!=5 or len({row['conversation_id'] for row in questions})!=5 or any(row.get('success') is not True for row in questions):
        raise ValueError('five_successful_independent_warmup_answers_required')
    completed=max(instant(row['completed_at']) for row in questions)
    if len(samples)!=3:
        raise ValueError('three_post_warmup_rss_samples_required')
    previous=completed
    for row in samples:
        if instant(row['captured_at'])<=previous or type(row['rss_bytes']) is not int or row['rss_bytes']<=0:
            raise ValueError('warmup_sample_not_strictly_after_fifth_answer')
        if row['process_started']!=server['started'] or row['pid']!=server['pid']:
            raise ValueError('warmup_process_identity_changed')
        previous=instant(row['captured_at'])
    if warmup['baseline_rss_bytes']!=median(row['rss_bytes'] for row in samples):
        raise ValueError('warmup_baseline_must_be_three_sample_median')
    return warmup['baseline_rss_bytes']


def verdict(baseline,samples,process,now,*,include_endpoint=True):
    anchor=baseline['rss_warmup']
    amount=validate_warmup(anchor,baseline['server'])
    if baseline['rss_bytes']!=amount or instant(anchor['samples'][-1]['captured_at'])>=instant(baseline['started_at']):
        raise ValueError('epoch_requires_warm_baseline_from_before_start')
    same=bool(process and process.get('started')==baseline['server']['started'])
    end=process.get('rss_bytes') if process else None
    points=[dict(captured_at=row['captured_at'],rss_bytes=row['rss_bytes']) for row in samples
            if instant(row['captured_at'])>=instant(baseline['started_at'])]
    if include_endpoint and type(end) is int and end>0 and (not points or instant(points[-1]['captured_at'])<now):
        points.append(dict(captured_at=now.isoformat(),rss_bytes=end))
    fit=regression(points)
    growth=end/amount-1 if type(end) is int and end>0 else None
    under=type(end) is int and end>0 and end*10<amount*11
    trend_ok=fit['available'] and (fit['slope_MB_per_hour']<2.0 or fit['r_squared']<0.7)
    return dict(passed=bool(same and under and trend_ok),rules_version=RULE_VERSION,
        baseline_rss_bytes=amount,current_rss_bytes=end,growth_fraction=growth,growth_under_10_percent=under,
        trend_passed=trend_ok,steady_regression=fit,same_process=same,
        baseline_method='median of three samples after five completed independent Q&A',baseline_reason=BASELINE_REASON)


def analyze(directory):
    """Read a file snapshot only; never query processes or mutate the live run."""
    import hashlib
    import json
    from vector_soak_review import read_jsonl
    baseline=json.loads((directory/'start.json').read_text(encoding='utf8'))
    raw=(directory/'samples.jsonl').read_bytes()
    rows=[json.loads(line) for line in raw.splitlines() if line.strip()]
    calls,_=read_jsonl(directory/'driver-events.jsonl')
    qa=sorted((row for row in calls if row.get('operation')=='qa' and row.get('success') is True),key=lambda row:row['completed_at'])
    first=qa[0] if qa else None
    def point(row,index):
        stamp=row['captured_at']
        position='unknown'
        if first:
            position='before_first_question' if instant(stamp)<instant(first['started_at']) else (
                'during_first_question' if instant(stamp)<=instant(first['completed_at']) else 'after_first_question')
        return dict(sample_index=index,captured_at=stamp,rss_bytes=row['rss_bytes'],rss_MB=row['rss_bytes']/1_000_000,
                    first_question_position=position)
    series=[point(row,index) for index,row in enumerate(rows,1)]
    all_points=series
    if baseline.get('rules_version','v1')=='v1':
        all_points=[point(dict(captured_at=baseline['started_at'],rss_bytes=baseline['rss_bytes']),0)]+series
    after=[row for row in series if first and instant(row['captured_at'])>instant(first['completed_at'])]
    return dict(directory=str(directory),rules_version=baseline.get('rules_version','v1'),
        series=all_points,first_ten_samples=series[:10],available_samples=len(series),
        first_question=dict(started_at=first['started_at'],completed_at=first['completed_at'],conversation_id=first['conversation_id']) if first else None,
        all_segment=regression(all_points),after_first_completed=regression(after),
        snapshot_sha256=hashlib.sha256(raw).hexdigest(),note='Short segments describe initialization; they do not prove absence of long-term leaks.')


if __name__=='__main__':
    import argparse
    import json
    from pathlib import Path
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory',type=Path,required=True)
    parser.add_argument('--report',type=Path,required=True)
    args=parser.parse_args()
    result=analyze(args.directory)
    args.report.parent.mkdir(parents=True,exist_ok=True)
    args.report.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
    lines=['timestamp\trss_bytes\trss_MB\tfirst_question_position']
    lines.extend(f"{row['captured_at']}\t{row['rss_bytes']}\t{row['rss_MB']:.6f}\t{row['first_question_position']}" for row in result['series'])
    args.report.with_suffix('.txt').write_text('\n'.join(lines)+'\n',encoding='utf8')
    print('\n'.join(lines))
    print(json.dumps({key:value for key,value in result.items() if key!='series'},ensure_ascii=False))

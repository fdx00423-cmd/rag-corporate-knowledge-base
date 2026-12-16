"""Score the isolated HE-001 v4 temporal experiment."""
import argparse
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from statistics import median

from analyze_temporal_applicability import (
    evidence_for_citation, read, table, temporal_verdict, verify_request,
)
from collect_temporal_reference import matches_on_identical_index
from run_temporal_applicability import (
    PARAMETERS, REPO, V2_BASELINE, clean_head, decision_refs, dump, fixture, git, sha,
)
from temporal_pairing import pair_rows

TIMINGS = ('temporal_filter_ms', 'temporal_publication_ms')
COUNTS = ('generation_calls', 'embedding_calls', 'qdrant_calls')
HISTORY = REPO/'eval/baselines/temporal-he001-v3-1'


def number(value):
    return Decimal(str(value))


def describe(values, *, percentile=90):
    ordered = sorted(values)
    if not ordered:
        return dict(count=0, median=None, percentile=None, max=None)
    index = (percentile*len(ordered)+99)//100 - 1
    return dict(count=len(ordered), median=str(median(ordered)),
                percentile=str(ordered[index]), max=str(ordered[-1]))


def observed(arm, repeat, row, proofs):
    timing = row['trace']['timings_ms']
    elapsed = number(row['elapsed_ms'])
    n = len(proofs)
    counters = {}
    for field, duration in zip(COUNTS,('model_generation_total_ms','embedding_ms','qdrant_query_ms'),strict=True):
        count = timing.get(field,0)
        if type(count) is not int or count < 0 or bool(count) != (duration in timing):
            raise ValueError(f"Inconsistent timed call counter {field} in {arm}/{row['id']}")
        counters[field] = count
    if arm == 'T1' and ('temporal_filter_ms' not in timing or (n and 'temporal_publication_ms' not in timing)):
        raise ValueError(f"Missing temporal instrumentation in {arm}/{row['id']}")
    if arm == 'T0' and any(k in timing for k in TIMINGS):
        raise ValueError('Temporal instrumentation fired while disabled')
    stages = {name:number(timing.get(name,0)) for name in TIMINGS}
    return dict(
        arm=arm,repeat=repeat,id=row['id'],action=row['action'],complete_answer=row['complete_answer'],
        elapsed_ms=str(elapsed),published_citations=n,answer_characters=len(row['answer'].get('content') or ''),
        elapsed_per_citation_ms=str(elapsed/n) if n else None,
        generation_ms=str(number(timing.get('model_generation_total_ms',0))),
        temporal_overhead_ms=str(sum(stages.values())),**{k:str(v) for k,v in stages.items()},**counters,
        sse_sha256=row['sse_sha256'],
    )


def temporal_round(arm, repeat, directory, meta, dataset, rubric, conversations):
    from dataset_support import document_id

    folder = directory/arm/f'r{repeat}'
    result = read(folder/'results.json')
    assert result['dataset_sha256'] == sha(dataset.read_bytes())
    assert result['metrics']['errors'] == result['metrics']['pending'] == 0
    intervals = {document_id(rubric['fixture_kb_id'],Path(d['path']).name):d for d in rubric['additional_documents']}
    cases, ledger = [], []
    summary = {k:result['metrics'][k] for k in ('answered','complete_answers','citation_count')}
    summary.update(temporal_mismatches=0,unknown_intervals=0,historical_answered=0,current_old_source=0)
    uri = (Path(meta['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro'
    with closing(sqlite3.connect(uri,uri=True)) as sql:
        sql.row_factory = sqlite3.Row
        for row,case in zip(result['cases'],rubric['cases'],strict=True):
            assert row['id'] == case['id'] and row['question'] == case['question']
            assert row['conversation_id'] not in conversations
            conversations.add(row['conversation_id'])
            verify_request(folder,sql,row,datetime.fromisoformat(meta['started_at_utc']),arm=='T1')
            proofs = []
            for cite in row['citation_checks']:
                doc,_ = evidence_for_citation(sql,cite)
                proof = temporal_verdict(case,cite,doc,intervals.get(cite['document_id']),rubric['evaluation_date'])
                proofs.append(proof)
                ledger.append(dict(arm=arm,repeat=repeat,id=row['id'],document_id=cite['document_id'],
                                   locator=cite['locator'],quote=cite['excerpt'],source_sha256=sha(doc['content']),**proof))
            summary['temporal_mismatches'] += sum(p['interval_status']=='mismatch' for p in proofs)
            summary['unknown_intervals'] += sum(p['interval_status']=='unknown' for p in proofs)
            summary['current_old_source'] += sum(p['current_old_source'] for p in proofs)
            if case['time_anchor']=='explicit_historical' and row['action']=='answer' and row['complete_answer']:
                summary['historical_answered'] += bool(proofs) and all(
                    p['interval_status']=='valid' and p['is_old_version'] for p in proofs)
            cases.append(observed(arm,repeat,row,proofs))
    return result, cases, ledger, summary


def prior_proof():
    prior = read(HISTORY/'admission.json')
    base,_,_ = decision_refs(4)
    frozen_paths = ('backend/example_documents','eval/eval_cases.json','eval/cases',
                    HISTORY.relative_to(REPO).as_posix())
    assert not git('diff',base,'HEAD','--',*frozen_paths)
    return prior, [dict(
        repeat=check['repeat'],
        hard=check['gates']['hard_zero_difference'] and not check['h_differing_cases'],
        legacy=check['gates']['legacy'],
        explicit_false=all(check['explicit_false'].values()),
    ) for check in prior['checks']]


def score(directory):
    dataset,rubric = fixture('T0')
    baseline,prereg,rule = decision_refs(4)
    rule_bytes = git('show',prereg+':'+rule)
    old,reused = prior_proof()
    meta = {arm:read(directory/arm/'experiment.json') for arm in ('T0','T1')}
    assert meta['T0']['head'] == meta['T1']['head']
    assert meta['T0']['collection'] != meta['T1']['collection']
    assert meta['T0']['data_dir'] != meta['T1']['data_dir']
    assert meta['T0']['source_sha256'] == meta['T1']['source_sha256']
    for arm,data in meta.items():
        assert data['baseline']==baseline and data['preregistration_commit']==prereg
        assert data['preregistration_sha256']==sha(rule_bytes)
        assert (directory/arm/'preregistered_rules.md').read_bytes()==rule_bytes
        assert (directory/arm/'dataset.json').read_bytes()==dataset.read_bytes()
        assert data['git_status_before']==data['git_status_after']==[]
        assert data['latency_clock']=='perf_counter_ns'
        assert data['temperature']==0 and data['worker_count']==1
        assert data['local_model_digests']==old['model_digests']
        assert data['settings']==dict(PARAMETERS,KB_TEMPORAL_APPLICABILITY_ENABLED=str(arm=='T1').lower())
    preflight=read(directory/'preflight.json')
    assert preflight['head']==meta['T0']['head'] and preflight['git_status']==[]
    assert not any(preflight[k] for k in ('ollama_loaded_models','active_gpu_compute_engines','parallel_model_or_test_processes'))
    assert not any(r['compute'] for r in read(directory/'preflight-gpu-samples.json'))
    closing = read(directory/f'{V2_BASELINE}-identical-index/T0/comparison.json')
    assert closing['baseline']==git('rev-parse',V2_BASELINE).decode().strip()
    assert closing['explicit_flag']=='false' and closing['collection']==meta['T0']['collection']
    assert closing['dataset_sha256']==sha(dataset.read_bytes())
    assert closing['local_model_digests']==meta['T0']['local_model_digests']

    checks, all_cases, citations, pairs, monitor = [], [], [], [], []
    conversations = set()
    for repeat in (1,2):
        old_gate=reused[repeat-1]
        ref=closing['rounds'][repeat-1]
        assert old_gate['repeat']==ref['repeat']==repeat and ref['scored_cases']==len(rubric['cases'])
        off, on = [temporal_round(arm,repeat,directory,meta[arm],dataset,rubric,conversations) for arm in ('T0','T1')]
        before, after = off[3], on[3]
        all_cases.extend(off[1]+on[1])
        citations.extend(off[2]+on[2])
        increases = []
        elapsed_deltas, normalized_deltas, generation_deltas = [], [], []
        for pair,left,right in zip(pair_rows('T0->T1',repeat,off[0],on[0],include_latency=True),off[1],on[1],strict=True):
            assert left['id']==right['id']==pair['case_id']
            elapsed_delta=number(pair['delta_ms'])
            elapsed_deltas.append(elapsed_delta)
            generation_delta=number(right['generation_ms'])-number(left['generation_ms'])
            generation_deltas.append(generation_delta)
            a,b=left['elapsed_per_citation_ms'],right['elapsed_per_citation_ms']
            normalized = number(b)-number(a) if a is not None and b is not None else None
            if normalized is not None:
                normalized_deltas.append(normalized)
            calls={k:right[k]-left[k] for k in COUNTS}
            if any(n>0 for n in calls.values()):
                increases.append(dict(id=left['id'],delta=calls))
            pairs.append(dict(**pair,off_citation_count=left['published_citations'],on_citation_count=right['published_citations'],
                              off_ms_per_citation=a,on_ms_per_citation=b,
                              per_citation_delta_ms=str(normalized) if normalized is not None else None,
                              generation_delta_ms=str(generation_delta),**{k+'_delta':v for k,v in calls.items()}))
        overhead = describe([number(row['temporal_overhead_ms']) for row in on[1]],percentile=95)
        functional = dict(complete=after['complete_answers']>=18, answered=after['answered']>=18,
                          mismatches=after['temporal_mismatches']==0, historical=after['historical_answered']>=4,
                          current=after['current_old_source']==0)
        gates = dict(hard=old_gate['hard'], legacy=old_gate['legacy'], temporal=all(functional.values()),
                     explicit_false=old_gate['explicit_false'] and not ref['published_differences'],
                     overhead=number(overhead['percentile'])<=50 and not increases)
        checks.append(dict(repeat=repeat,gates=gates,passed=all(gates.values()),functional=functional,T0=before,T1=after,
                           overhead_ms=overhead,extra_calls=increases,
                           off_calls={k:sum(r[k] for r in off[1]) for k in COUNTS},
                           on_calls={k:sum(r[k] for r in on[1]) for k in COUNTS}))
        def distributions(rows):
            return dict(elapsed_ms=describe([number(r['elapsed_ms']) for r in rows]),
                        normalized_ms=describe([number(r['elapsed_per_citation_ms']) for r in rows
                                                if r['elapsed_per_citation_ms'] is not None]),
                        zero_citation_requests=sum(not r['published_citations'] for r in rows),
                        answer_characters=sum(r['answer_characters'] for r in rows))
        monitor.append(dict(repeat=repeat,off=distributions(off[1]),on=distributions(on[1]),
                            elapsed_delta_ms=describe(elapsed_deltas), normalized_delta_ms=describe(normalized_deltas),
                            generation_delta_ms=describe(generation_deltas),
                            remaining_delta_ms=describe([a-b for a,b in zip(elapsed_deltas,generation_deltas,strict=True)])))
    table(directory/'requests.csv',all_cases)
    table(directory/'paired-cases.csv',pairs)
    table(directory/'citation-audit.csv',citations)
    dump(directory/'monitoring.json',monitor)
    answer=dict(batch=meta['T0']['batch'],head=meta['T0']['head'],preregistration=prereg,checks=checks,
                all_admission_gates_pass=all(r['passed'] for r in checks))
    dump(directory/'admission.json',answer)
    return answer


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    parser.add_argument('--phase',choices=('score','baseline','rollback'),required=True)
    parser.add_argument('--env-file',type=Path,default=REPO/'.env')
    args=parser.parse_args()
    directory=REPO/'work'/f'temporal-{args.batch}'
    if args.phase=='score':
        print(json.dumps(score(directory),ensure_ascii=False,indent=2))
    else:
        options = dict(evidence=directory, env_file=args.env_file)
        if args.phase=='rollback':
            options.update(revision=clean_head(), repeat_override=(1,), ref_label='post-default-explicit-false')
        matches_on_identical_index(args.batch,'T0',decision_v2=True,**options)

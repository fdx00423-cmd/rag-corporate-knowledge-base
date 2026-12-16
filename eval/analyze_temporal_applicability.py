"""Score the preregistered HE-001 experiment from the frozen rubric, SSE and SQL.

The answer service's interpretation of a date is a diagnostic only. The temporal
correctness oracle is the fixture annotation checked against the original source.
"""
import argparse
from contextlib import closing
import csv
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import sqlite3

from dataset_support import document_id
import hard_metrics
from run import metrics as legacy_metrics, parse_stream
from run_temporal_applicability import (
    BASELINE, GROUPS, PARAMETERS, REPO, V2_BASELINE, decision_refs, dump, fixture, git, sha,
)
from subject_binding_metrics import citation_key, old_gate
import sources
from temporal_pairing import pair_rows, v2_round, v3_round


def read(path):
    return json.loads(path.read_text(encoding='utf8'))


def table(path, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                             for k,v in row.items()})


def published(row):
    return dict(action=row['action'], content=row['answer'].get('content'), citations=row['citation_checks'])


def details(row):
    return {**published(row), 'confidence':row.get('confidence_event', {}).get('signals'),
            **{k:row[k] for k in ('complete_answer','recall_at_5','recall_at_8','gold_in_model','answer_point_coverage') if k in row}}


def compare(label, left, right):
    before = {row['id']:row for row in left['cases']}
    if set(before) != {r['id'] for r in right['cases']}:
        raise ValueError('Comparison cases differ')
    changes = []
    for row in right['cases']:
        a,b = details(before[row['id']]),details(row)
        # Historical temporal reference used cd2dea2's original evaluator, which
        # did not measure fragment fields for this new dataset. Compare shared fields.
        fields = [k for k in a if k in b and a[k] != b[k]]
        if fields:
            changes.append(dict(comparison=label, id=row['id'], question=row['question'],fields=fields,
                                published_changed=published(before[row['id']]) != published(row),
                                before_action=a['action'], after_action=b['action'],
                                before={k:a[k] for k in fields}, after={k:b[k] for k in fields}))
    return changes


def verify_request(folder, connection, turn, started_at, enabled):
    blob=(folder/'sse'/f"{turn['id']}.sse").read_bytes()
    result=parse_stream(blob)
    if sha(blob)!=turn['sse_sha256'] or any(result[k]!=turn[k] for k in result):
        raise ValueError(f"SSE mismatch: {folder.name}/{turn['id']}")
    trace=connection.execute('SELECT trace FROM retrieval_traces WHERE conversation_id=? AND answer_message_id=?',
                             (turn['conversation_id'],turn['answer_id'])).fetchone()
    if trace is None or json.loads(trace['trace'])!=turn['trace']:
        raise ValueError('Missing or mismatched SQL retrieval trace')
    if datetime.fromisoformat(turn['trace']['captured_at']) < started_at:
        raise ValueError('Trace predates batch start')
    confidence = connection.execute('SELECT * FROM confidence_events WHERE conversation_id=? AND message_id=?',
                                    (turn['conversation_id'],turn['answer_id'])).fetchone()
    if confidence is None or turn['http_status'] != 200:
        raise ValueError(f"Missing request or SQL confidence event: {folder.name}/{turn['id']}")
    confidence = dict(confidence)
    for field in ('signals','reason_codes','thresholds'):
        confidence[field] = json.loads(confidence[field])
    expected_version = confidence['rule_version'] == 'confidence-v14-temporal-applicability'
    anchored = bool(confidence['thresholds'].get('temporal_anchor'))
    if confidence != turn['confidence_event'] or expected_version != enabled or anchored != enabled:
        raise ValueError(f"SQL confidence event or effective flag differs: {folder.name}/{turn['id']}")


def evidence_for_citation(connection, cite):
    doc=connection.execute('SELECT filename,content FROM documents WHERE id=?',(cite['document_id'],)).fetchone()
    if not doc or not cite['verified']:
        raise ValueError('Unverified published reference')
    context=sources.source_context(doc['filename'],doc['content'],cite['locator'],cite['excerpt'])
    if not context or context['match'] != cite['excerpt']:
        raise ValueError('Published quote does not match SQL source/locator')
    return doc, context


def temporal_verdict(case, cite, doc, interval, reference_date):
    point=case['expected_time_point']
    if interval:
        if sha(doc['content']) != interval['source_sha256']:
            raise ValueError('SQL source differs from frozen interval rubric')
        start,end=interval['valid_from'],interval['valid_until']
        status='valid' if start<=point<=end else 'mismatch'
        declaration=[s for s in doc['content'].decode('utf8').splitlines()
                     if s.startswith(('生效日期：','有效期至：','版本状态：','制度名称：'))]
        # validate_dataset verified these dates and family against source bytes.
        old=end<reference_date
    else:
        status='unknown'
        start=end=None
        old=False
        declaration=[]
        # The 111 background documents have no frozen interval rubric. Fail
        # closed if one contains a date declaration requiring human annotation.
        preamble=doc['content'].decode('utf-8-sig').split('\n## ',1)[0]
        if any(line.startswith(('生效日期','有效期至','失效日期','废止日期','版本状态','Effective from','Valid until'))
               for line in preamble.splitlines()):
            raise ValueError('Missing independent interval annotation for '+doc['filename'])
    return dict(time_anchor=case['time_anchor'], target_date=point,valid_from=start,valid_until=end,
                declaration=declaration, interval_status=status, is_old_version=old,
                source_family=interval['policy_family'] if interval else None,
                current_old_source=old and case['time_anchor']=='current',
                none_old_source=old and case['time_anchor']=='none')


def strict_hard_gate(m):
    answered=m['answered']
    checks=dict(subject_mismatches_zero=m['subject_mismatches']==0, near_miss_wrong_answers_zero=m['near_miss_wrong_answers']==0,
                versions_five=m['versions_answered']==5, answered_at_least_twelve=answered>=12,
                errors_per_answer_within_bound=answered>0 and Fraction(m['citation_errors'],answered)<=Fraction('0.1538'))
    return {**checks,'passed':all(checks.values())}


def analyze(batch, extra_audit=None, *, version=1):
    directory=REPO/'eval/baselines'/f'temporal-{batch}'
    paired = version >= 2
    known={} if paired else read(REPO/'eval/baselines/subject-binding-citation-audit.json')['citations']
    if extra_audit:
        if paired:
            raise ValueError('Paired decisions use published case pairs without historical subject labels')
        additions=read(extra_audit)['citations']
        if set(known)&set(additions):
            raise ValueError('Supplemental audit may only add previously unseen source identities')
        known.update(additions)
    rounds,totals,cases,ledger,drift={},{},[],[],[]
    model_hashes=[]
    runtime_hashes=[]
    collections=set()
    conversations=set()
    anchors=0
    baseline, rule_commit, rule_path = decision_refs(version)
    prereg=git('show',rule_commit+':'+rule_path)
    for group in GROUPS:
        folder=directory/group
        path,data=fixture(group)
        meta=read(folder/'experiment.json')
        assert meta['preregistration_commit']==rule_commit and meta['preregistration_sha256']==sha(prereg)
        assert (folder/'preregistered_rules.md').read_bytes()==prereg
        assert path.read_bytes()==(folder/'dataset.json').read_bytes() and meta['dataset_sha256']==sha(path.read_bytes())
        assert meta['baseline']==baseline and meta['settings']==dict(PARAMETERS,KB_TEMPORAL_APPLICABILITY_ENABLED=str(group.endswith('1')).lower())
        assert meta['temperature']==0 and meta['worker_count']==1
        if version == 3:
            assert meta['latency_clock'] == 'perf_counter_ns'
        model_hashes.append(meta['local_model_digests'])
        runtime_hashes.append(meta['source_sha256'])
        collections.add(meta['collection'])
        annotations={c['id']:c for c in data['cases']}
        intervals={document_id(data['fixture_kb_id'],Path(d['path']).name):d for d in data.get('additional_documents',[])}
        db_uri=(Path(meta['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro'
        for repeat in (1,2):
            run_dir=folder/f'r{repeat}'
            result=read(run_dir/'results.json')
            rows=result['cases']
            assert [r['id'] for r in rows]==[c['id'] for c in data['cases']] and result['dataset_sha256']==meta['dataset_sha256']
            computed=legacy_metrics(rows) if group.startswith('O') else hard_metrics.summary(rows,legacy_metrics)
            assert computed==result['metrics'] and computed['errors']==computed['pending']==0
            rounds[group,repeat]=result
            m=dict(group=group,repeat=repeat,answered=computed['answered'],refused=computed['refused'],
                   complete_answers=computed.get('complete_answers'),p95_ms=computed['p95_ms'],
                   citation_count=computed['citation_count'],correct_citations=computed['correct_citations'],
                   citation_accuracy=computed['citation_accuracy'],citation_errors=computed['citation_count']-computed['correct_citations'])
            m['errors_per_answer']=m['citation_errors']/m['answered'] if m['answered'] else None
            if group.startswith('T'):
                m.update(temporal_mismatches=0,unknown_intervals=0,historical_answered=0,historical_refused=0,
                         current_old_source=0,none_old_source=0,current_correct_answers=0)
                if paired:
                    m['citation_accuracy']=None
            elif not paired:
                m.update(subject_mismatches=0,near_miss_wrong_answers=computed.get('out_of_scope_wrong_answers'),
                         versions_answered=sum(r['action']=='answer' for r in rows if r['id'] in ('V01','V02','V03','V04','V05')),
                         correct_out_of_scope_refusals=computed['expected_refusals'])
            with closing(sqlite3.connect(db_uri,uri=True)) as connection:
                connection.row_factory=sqlite3.Row
                started=datetime.fromisoformat(meta['started_at_utc'])
                for row in rows:
                    case=annotations[row['id']]
                    verify_request(run_dir,connection,row,started,group.endswith('1'))
                    if row['conversation_id'] in conversations:
                        raise ValueError('Conversation reused across scored cases or rounds')
                    conversations.add(row['conversation_id'])
                    if row.get('anchor'):
                        verify_request(run_dir,connection,row['anchor'],started,group.endswith('1'))
                        anchors+=1
                    snapshot=row['confidence_event']['thresholds']
                    entry=dict(group=group,repeat=repeat,id=row['id'],question=row['question'],action=row['action'],
                               category=case['category'],complete_answer=row.get('complete_answer'),elapsed_ms=row['elapsed_ms'],
                               citation_count=len(row['citation_checks']),citation_errors=sum(not c['correct'] for c in row['citation_checks']),
                               expected_time_anchor=case.get('time_anchor'),expected_point=case.get('expected_time_point'),
                               actual_anchor=snapshot.get('temporal_anchor'),
                               published_doc_ids=[c['document_id'] for c in row['citation_checks']],sse_sha256=row['sse_sha256'])
                    proofs=[]
                    for cite in row['citation_checks']:
                        doc,context=evidence_for_citation(connection,cite)
                        proof=dict(group=group,repeat=repeat,case_id=row['id'],question=row['question'],number=cite['number'],
                                   document_id=cite['document_id'],filename=doc['filename'],source_sha256=sha(doc['content']),
                                   locator=cite['locator'],quote=cite['excerpt'],gold_correct=cite['correct'])
                        if group.startswith('T'):
                            proof.update(temporal_verdict(case,cite,doc,intervals.get(cite['document_id']),data['evaluation_date']))
                            m['temporal_mismatches']+=proof['interval_status']=='mismatch'
                            m['unknown_intervals']+=proof['interval_status']=='unknown'
                            m['current_old_source']+=proof['current_old_source']
                            m['none_old_source']+=proof['none_old_source']
                        elif not paired:
                            key=citation_key(result['dataset'],row['id'],cite)
                            original=known[key]
                            assert original['source_sha256']==proof['source_sha256'] and original['locator']==cite['locator']
                            assert original['quote']==cite['excerpt'] and original['original_citation_correct']==cite['correct']
                            assert context['before']==original['source_before'] and context['previous']==original['previous_section']
                            proof.update(audit_key=key,subject_mismatch=original['subject_mismatch'],subject_evidence=original['evidence'])
                            m['subject_mismatches']+=proof['subject_mismatch']
                        proofs.append(proof)
                    if group.startswith('T'):
                        valid_answer=row['action']=='answer' and row['complete_answer'] and all(p['interval_status']=='valid' for p in proofs)
                        historical=case['time_anchor']=='explicit_historical'
                        m['historical_answered']+=historical and valid_answer and all(p['is_old_version'] for p in proofs)
                        m['historical_refused']+=historical and row['action']=='refuse'
                        m['current_correct_answers']+=case['time_anchor']=='current' and valid_answer
                        entry.update(temporal_mismatches=sum(p['interval_status']=='mismatch' for p in proofs),
                                     unknown_intervals=sum(p['interval_status']=='unknown' for p in proofs))
                    elif not paired:
                        entry['subject_mismatches']=sum(p['subject_mismatch'] for p in proofs)
                    ledger.extend(proofs)
                    cases.append(entry)
            totals[group,repeat]=m
    assert len(collections)==6 and all(d==model_hashes[0] for d in model_hashes)
    assert all(d==runtime_hashes[0] for d in runtime_hashes)
    if paired:
        return report_paired(batch, directory, rounds, totals, cases, ledger, anchors, collections, model_hashes[0], version)
    reference_meta=read(REPO/'eval/baselines/he001-cd2dea2-reference/metadata.json')
    assert reference_meta['baseline']==git('rev-parse',BASELINE).decode().strip()
    assert reference_meta['backend_tree']==git('rev-parse',BASELINE+':backend').decode().strip()
    assert reference_meta['models']==model_hashes[0] and reference_meta['collection'] not in collections
    assert all(reference_meta['settings'][k]==v for k,v in PARAMETERS.items())
    checks=[]
    off_exact=True
    for repeat in (1,2):
        for code in ('T','H','O'):
            off,on=code+'0',code+'1'
            a,b=rounds[off,repeat],rounds[on,repeat]
            drift.extend(compare(f'{off}->{on}-r{repeat}',a,b))
            if code=='T':
                reference=REPO/'eval/baselines/he001-cd2dea2-reference'/f'r{repeat}/results.json'
            else:
                refgroup='C1' if code=='H' else 'O1'
                reference=REPO/'eval/baselines'/f'subject-binding-20261202-default-on-{refgroup}-r{repeat}/results.json'
            previous=read(reference)
            assert previous['dataset_sha256']==a['dataset_sha256']
            if code!='T':
                assert read(reference.parent/'experiment.json')['local_model_digests']==model_hashes[0]
            changes=compare(f'cd2dea2->{off}-r{repeat}',previous,a)
            off_exact=off_exact and not changes
            drift.extend(changes)
        m=totals['T1',repeat]
        delta=Decimal(str(m['p95_ms']))-Decimal(str(totals['T0',repeat]['p95_ms']))
        historical_actions=[r['action'] for r in rounds['T1',repeat]['cases'] if r['category']=='explicit_historical']
        temporal=dict(mismatches_zero=m['temporal_mismatches']==0,historical_answered_at_least_four=m['historical_answered']>=4,
                      current_old_source_zero=m['current_old_source']==0,historical_five_answered=historical_actions==['answer']*5,
                      answered_at_least_sixteen=m['answered']>=16,p95_delta_within_300=delta<=300,
                      current_and_historical_sources_demonstrated=m['current_correct_answers']>0 and m['historical_answered']>0)
        hard=strict_hard_gate(totals['H1',repeat])
        legacy=old_gate(rounds['O0',repeat]['cases'],rounds['O1',repeat]['cases'],totals['O1',repeat])
        checks.append(dict(repeat=repeat,temporal=temporal,hard=hard,legacy=legacy,p95_delta_ms=str(delta),
                           passed=all(temporal.values()) and hard['passed'] and legacy['passed']))
    for group in GROUPS:
        drift.extend(compare(group+'-r1->r2',rounds[group,1],rounds[group,2]))
    table(directory/'summary.csv',list(totals.values()))
    table(directory/'cases.csv',cases)
    table(directory/'citation-audit.csv',ledger)
    table(directory/'case-differences.csv',[{k:v for k,v in row.items() if k not in ('before','after')} for row in drift])
    dump(directory/'differences.json',drift)
    result=dict(batch=batch,checks=checks,all_admission_gates_pass=all(c['passed'] for c in checks),
                off_all_shared_fields_identical=off_exact,scored_cases=len(cases),anchor_requests=anchors,
                audited_citations=len(ledger),source_collections=sorted(collections),model_digests=model_hashes[0])
    dump(directory/'admission.json',result)
    return result


def report_paired(batch, directory, rounds, totals, cases, ledger, anchors, collections, models, version):
    refs = {}
    for arm in ('T0','H0','O0'):
        reference = read(directory/f'{V2_BASELINE}-identical-index'/arm/'comparison.json')
        off_meta = read(directory/arm/'experiment.json')
        assert reference['baseline'] == git('rev-parse',V2_BASELINE).decode().strip()
        assert reference['local_model_digests'] == models
        assert reference['collection'] == off_meta['collection']
        assert reference['dataset_sha256'] == off_meta['dataset_sha256']
        assert reference['explicit_flag'] == 'false'
        assert [r['repeat'] for r in reference['rounds']] == [1,2]
        assert all(r['scored_cases'] == len(rounds[arm, r['repeat']]['cases']) for r in reference['rounds'])
        refs[arm] = reference
    pairs = [
        row for repeat in (1,2) for group in ('T','H','O')
        for row in pair_rows(f'{group}0->{group}1', repeat, rounds[group+'0',repeat], rounds[group+'1',repeat],
                             include_latency=version==3)
    ]
    score = v3_round if version==3 else v2_round
    checks = [score(rounds,totals,repeat,pairs,refs) for repeat in (1,2)]
    if version==3:
        latency_pairs = [row for check in checks for row in check['paired_latency']]
        table(directory/'paired-latency-summary.csv',latency_pairs)
    else:
        table(directory/'paired-p95.csv',p95_pairs(checks,rounds,totals))
    table(directory/'summary.csv',list(totals.values()))
    table(directory/'cases.csv',cases)
    table(directory/'citation-audit.csv',ledger)
    table(directory/'paired-cases.csv',pairs)
    result = dict(batch=batch,preregistration_commit=decision_refs(version)[1],checks=checks,
                  all_admission_gates_pass=all(c['passed'] for c in checks),scored_cases=len(cases),
                  anchor_requests=anchors,audited_citations=len(ledger),source_collections=sorted(collections),
                  model_digests=models)
    dump(directory/'admission.json',result)
    return result


def p95_pairs(checks,rounds,totals):
    latency_pairs = []
    for check in checks:
        repeat = check['repeat']
        for group, delta in check['p95_delta_ms'].items():
            row = dict(group=group,repeat=repeat,delta_ms=delta,passed=abs(Decimal(delta))<=300)
            for flag, label in (('0','off'),('1','on')):
                arm = group+flag, repeat
                p95 = totals[arm]['p95_ms']
                row[label+'_p95_ms'] = p95
                row[label+'_p95_cases'] = [c['id'] for c in rounds[arm]['cases'] if c['elapsed_ms']==p95]
            latency_pairs.append(row)
    return latency_pairs


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--batch',required=True)
    parser.add_argument('--extra-audit',type=Path)
    decision=parser.add_mutually_exclusive_group()
    decision.add_argument('--decision-v2',action='store_const',dest='version',const=2)
    decision.add_argument('--decision-v3',action='store_const',dest='version',const=3)
    parser.set_defaults(version=1)
    args=parser.parse_args()
    print(json.dumps(analyze(args.batch,args.extra_audit,version=args.version),ensure_ascii=False,indent=2))

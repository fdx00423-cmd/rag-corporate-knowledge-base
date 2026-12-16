"""Verify rollout scores from frozen sources, fresh SSE and SQL confidence events."""
import argparse
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from analyze_field_applicability import field_proof, metrics_for
from analyze_temporal_applicability import evidence_for_citation, read, table
from run import parse_stream, metrics as legacy_metrics
import hard_metrics
from run_field_applicability import frozen_set
from run_field_rollout import compare, feature_switch, signature
from run_temporal_applicability import REPO, dump, sha
from subject_binding_metrics import citation_key


def verify(root):
    meta=read(root/'batch.json')
    assert meta.get('completed') and meta['git_status']==[] and meta['worker_count']==1
    audit={}
    for file in ('subject-binding-citation-audit.json','temporal-he001-3/supplemental-citation-audit.json',
                 'field-v2/supplemental-subject-audit.json'):
        audit.update(read(REPO/'eval/baselines'/file)['citations'])
    checks,summary,drift,events,quotes,gaps=[],[],[],[],[],[]
    conversations=set()
    for runtime in meta['runs']:
        group,mode,repeat=runtime['group'],runtime['mode'],runtime['repeat']
        enabled=mode=='default'
        expected_flags={} if enabled else {'KB_FIELD_BINDING_ENABLED':'false'}
        assert runtime['feature_environment']==expected_flags
        assert {k:v for k,v in runtime['settings'].items() if feature_switch(k)}==expected_flags
        path=root/runtime['path']
        run=path/'r1'
        result=read(run/'results.json')
        dataset,rubric=frozen_set(group)
        assert sha(dataset.read_bytes())==runtime['dataset_sha256']==result['dataset_sha256']
        assert [c['id'] for c in rubric['cases']]==[c['id'] for c in result['cases']]
        specs={c['id']:c for c in rubric['cases']}
        docs={Path(d['path']).name:d for d in rubric.get('additional_documents',[])}
        calculated=legacy_metrics(result['cases']) if group=='O' else hard_metrics.summary(result['cases'],legacy_metrics)
        assert calculated==result['metrics'] and calculated['errors']==calculated.get('pending',0)==0
        previous=read(REPO/'eval/baselines/field-order-v2'/f'{group}{int(enabled)}'/f'r{repeat}'/'results.json')
        entries,costs=[],[]
        with closing(sqlite3.connect((Path(runtime['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as sql:
            sql.row_factory=sqlite3.Row
            for row,prior in zip(result['cases'],previous['cases'],strict=True):
                assert row['id']==prior['id'] and row['conversation_id']!=prior['conversation_id']
                for turn in [row]+([row['anchor']] if row.get('anchor') else []):
                    assert turn['conversation_id'] not in conversations or turn is not row
                    conversations.add(turn['conversation_id'])
                    raw=(run/'sse'/f"{turn['id']}.sse").read_bytes()
                    assert sha(raw)==turn['sse_sha256']
                    assert all(turn[k]==v for k,v in parse_stream(raw).items())
                    stored=sql.execute('SELECT * FROM confidence_events WHERE conversation_id=? AND message_id=?',
                                       (turn['conversation_id'],turn['answer_id'])).fetchone()
                    assert stored and turn['http_status']==200
                    event=dict(stored)
                    for key in ('signals','thresholds','reason_codes'):
                        event[key]=json.loads(event[key])
                    assert event==turn['confidence_event']
                    assert event['rule_version']==('confidence-v15-field-binding' if enabled else 'confidence-v14-temporal-applicability')
                    required={'subject_binding','temporal_applicability'}|({'field_binding'} if enabled else set())
                    assert required<=event['signals'].keys()
                    assert bool(event['thresholds'].get('field_binding_enabled'))==enabled
                    stored_trace=sql.execute('SELECT trace FROM retrieval_traces WHERE conversation_id=? AND answer_message_id=?',
                                             (turn['conversation_id'],turn['answer_id'])).fetchone()
                    assert stored_trace and json.loads(stored_trace['trace'])==turn['trace']
                    assert datetime.fromisoformat(turn['trace']['captured_at'])>=datetime.fromisoformat(runtime['started'])
                    events.append(dict(run=runtime['path'],id=turn['id'],conversation_id=turn['conversation_id'],
                                       message_id=turn['answer_id'],rule_version=event['rule_version'],
                                       signals=event['signals'],thresholds=event['thresholds'],
                                       sql_table='confidence_events',database=runtime['data_dir']+'/app.sqlite3'))
                proofs=[]
                for cite in row['citation_checks']:
                    doc,context=evidence_for_citation(sql,cite)
                    proof=dict(run=runtime['path'],id=row['id'],document_id=cite['document_id'],quote=cite['excerpt'],
                               locator=cite['locator'],source_sha256=sha(doc['content']),gold_correct=cite['correct'])
                    if group=='F':
                        proof.update(field_proof(specs[row['id']],cite,doc,docs[doc['filename']]))
                    if group=='H':
                        annotation=audit.get(citation_key(result['dataset'],row['id'],cite))
                        if annotation:
                            assert annotation['source_sha256']==proof['source_sha256']
                            assert annotation['quote']==cite['excerpt'] and annotation['locator']==cite['locator']
                            assert annotation['source_before']==context['before'] and annotation['previous_section']==context['previous']
                            proof['subject_mismatch']=annotation['subject_mismatch']
                        else:
                            proof['subject_mismatch']=None
                            gaps.append(proof)
                    proofs.append(proof)
                quotes.extend(proofs)
                cost=row['trace']['timings_ms'].get('field_binding_ms')
                if enabled:
                    assert cost is not None, (runtime['path'],row['id'],'field timing missing / cache hit')
                    costs.append(Decimal(str(cost)))
                else:
                    assert cost is None
                entry=dict(id=row['id'],category=row['category'],action=row['action'],complete=row.get('complete_answer'))
                if group=='F':
                    case=specs[row['id']]
                    covered={p['actual_field'] for p in proofs if p['answers_field']}
                    entry.update(complete=(row['action']=='refuse' and not proofs) if case['expected_action']=='refuse' else (
                        row['action']=='answer' and covered==set(case['asked_fields']) and all(p['status']=='matched' for p in proofs)),
                        field_mismatches=sum(p['status']=='mismatch' for p in proofs),unknown_fields=sum(p['status']=='unknown' for p in proofs))
                if group=='H':
                    entry.update(subject_mismatches=sum(p['subject_mismatch'] is True for p in proofs),
                                 subject_audit_pending=sum(p['subject_mismatch'] is None for p in proofs))
                entries.append(entry)
                if signature(row)!=signature(prior):
                    drift.append(dict(run=runtime['path'],id=row['id'],before=signature(prior),after=signature(row)))
        measured=metrics_for(group,result['metrics'],entries,costs)
        summary.append(dict(run=runtime['path'],group=group,mode=mode,repeat=repeat,**measured))
        if enabled:
            if group=='F':
                gates=dict(complete_19=measured['field_set_complete']==19,field_mismatches_zero=measured['field_mismatches']==0,
                           missing_refused_5=measured['missing_refusals']==5,multi_field_complete_5=measured['multi_field_complete']==5,
                           feature_p95=Decimal(measured['feature_overhead_p95_ms'])<=50)
            elif group=='H':
                gates=dict(answered_13=measured['answered']==13,subject_mismatches_zero=measured['subject_mismatches']==0,
                           audited=measured['subject_audit_pending']==0,complete_9=measured['complete']==9,citation_errors_2=measured['citation_errors']==2)
            else:
                gates=dict(answered_25=measured['answered']==25,citations_38_of_39=measured['correct_citations']==38 and measured['citation_count']==39,
                           five_correct_refusals=measured['expected_refusals']==5,
                           no_new_refusals=not any(a['action']=='answer' and b['action']!='answer' for a,b in zip(previous['cases'],result['cases'],strict=True)))
            regression=read(REPO/'eval/baselines/field-order-diagnosis/diagnosis.json')['cases']
            for row in result['cases']:
                if (group=='O' and row['id'] in {'S03','F05'}) or (group=='H' and row['id']=='V02'):
                    evidence=next(r['frozen_source_comparison'] for r in regression if r['id']==row['id'])
                    gates[row['id']+'_correct']=row['action']=='answer' and all(c['correct'] for c in row['citation_checks']) and all(
                        any(c['document_id']==g['document_id'] and g['quote'] in c['excerpt'] for c in row['citation_checks']) for g in evidence)
                if group=='O' and row['id']=='F04':
                    gates['F04_correct_and_answered']=row['action']=='answer' and bool(row['citation_checks']) and all(c['correct'] for c in row['citation_checks'])
        else:
            rollback=read(path/'rollback.json')
            baseline=read(root/rollback['reference']['path']/'r1/results.json')
            assert compare(baseline,result)==rollback['differences']
            gates=dict(exact_vs_9868ef9=not rollback['differences'])
        checks.append(dict(run=runtime['path'],gates=gates,passed=all(gates.values())))
    expected=1 if meta['smoke'] else 9
    assert len(checks)==expected
    table(root/'summary.csv',summary)
    dump(root/'runtime-confidence-events.json',dict(source='direct SELECT from confidence_events, matched to fresh requests',events=events))
    dump(root/'citation-audit.json',quotes)
    dump(root/'subject-audit-gaps.json',gaps)
    dump(root/'drift.json',drift)
    outcome=dict(head=meta['head'],passed=all(c['passed'] for c in checks) and not gaps,
                 checks=checks,changed_cases=[dict(run=r['run'],id=r['id']) for r in drift],
                 verified_sql_events=len(events),audited_citations=len(quotes),subject_audit_pending=len(gaps))
    dump(root/'validation.json',outcome)
    print(json.dumps(outcome,ensure_ascii=False,indent=2))
    return outcome


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    args=parser.parse_args()
    raise SystemExit(0 if verify(REPO/'work'/f'field-{args.batch}')['passed'] else 1)

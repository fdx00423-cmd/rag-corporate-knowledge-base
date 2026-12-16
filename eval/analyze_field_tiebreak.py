"""Audit the alternating experiment; classify only preregistered occurrence counts."""
import argparse
from contextlib import closing
from datetime import datetime
from fractions import Fraction
import json
from pathlib import Path
import sqlite3

from analyze_temporal_applicability import evidence_for_citation, read, table
from run import parse_stream, metrics as legacy_metrics
import hard_metrics
from run_field_applicability import frozen_set
from run_field_rollout import signature
from run_field_tiebreak import PLANS, RULE_COMMIT, RULE
from run_temporal_applicability import REPO, dump, git, sha
from subject_binding_metrics import citation_key

D01_SENTENCE='资料缺失时在系统中明确退回原因及补充清单；'


def classify(on,off):
    if on and off:
        return 'existing_drift_unrelated_to_field'
    if off==0:
        return 'real_field_regression' if on>=2 else 'model_drift_no_feature_regression'
    return 'off_only_not_covered_by_three_rules'


def analyze(root,supplemental=()):
    meta=read(root/'batch.json')
    assert meta.get('completed') and meta['plans']==PLANS and meta['preregistration_commit']==RULE_COMMIT
    assert sha((root/'preregistered_rules.md').read_bytes())==meta['preregistration_sha256']
    assert git('show',RULE_COMMIT+':'+RULE)==(root/'preregistered_rules.md').read_bytes()
    assert git('diff','ad36029','HEAD','--','backend','.env.example','eval/cases','eval/eval_cases.json')==b''
    known={}
    for path in [REPO/'eval/baselines'/p for p in ('subject-binding-citation-audit.json',
            'temporal-he001-3/supplemental-citation-audit.json','field-v2/supplemental-subject-audit.json')]+list(supplemental):
        known.update(read(path)['citations'])
    summaries,all_cases,all_quotes,targets,events,gaps=[],[],[],[],[],{}
    collections,directories,identities=set(),set(),set()
    for sequence,name in enumerate(PLANS,1):
        attempts=[s for s in meta['attempts'] if s['name']==name]
        assert len(attempts) in (1,2)
        valid=[s for s in attempts if s['valid']]
        if not valid:
            continue
        assert len(valid)==1
        state=valid[0]
        group,enabled=state['group'],state['enabled']
        assert state['sequence']==sequence and state['head']==meta['head']
        assert state['models_before']==state['models_after']==meta['models']
        assert state['settings']['KB_CACHE_ENABLED']==state['settings']['KB_DEDUP_ENABLED']=='false'
        assert state['collection'] not in collections and state['data_dir'] not in directories
        collections.add(state['collection']);directories.add(state['data_dir'])
        dataset,rubric=frozen_set(group)
        assert state['dataset_sha256']==sha(dataset.read_bytes())
        folder=root/state['path']
        run=folder/'results'
        result=read(run/'results.json')
        assert result['dataset_sha256']==state['dataset_sha256']
        assert [c['id'] for c in result['cases']]==[c['id'] for c in rubric['cases']]
        measured=legacy_metrics(result['cases']) if group=='O' else hard_metrics.summary(result['cases'],legacy_metrics)
        assert measured==result['metrics'] and measured['errors']==measured.get('pending',0)==0
        mismatches=[]
        pending=0
        case_mismatches={}
        with closing(sqlite3.connect((Path(state['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as sql:
            sql.row_factory=sqlite3.Row
            for row in result['cases']:
                assert row['conversation_id'] not in identities
                identities.add(row['conversation_id'])
                for turn in [row]+([row['anchor']] if row.get('anchor') else []):
                    raw=(run/'sse'/f"{turn['id']}.sse").read_bytes()
                    assert sha(raw)==turn['sse_sha256'] and all(turn[k]==v for k,v in parse_stream(raw).items())
                    stored=sql.execute('SELECT * FROM confidence_events WHERE conversation_id=? AND message_id=?',
                                       (turn['conversation_id'],turn['answer_id'])).fetchone()
                    assert stored and turn['http_status']==200
                    event=dict(stored)
                    for key in ('signals','thresholds','reason_codes'):
                        event[key]=json.loads(event[key])
                    assert event==turn['confidence_event']
                    assert event['rule_version']==('confidence-v15-field-binding' if enabled else 'confidence-v14-temporal-applicability')
                    assert bool(event['thresholds'].get('field_binding_enabled'))==enabled
                    assert {'subject_binding','temporal_applicability'}|({'field_binding'} if enabled else set())<=event['signals'].keys()
                    trace=sql.execute('SELECT trace FROM retrieval_traces WHERE conversation_id=? AND answer_message_id=?',
                                      (turn['conversation_id'],turn['answer_id'])).fetchone()
                    assert trace and json.loads(trace['trace'])==turn['trace']
                    assert datetime.fromisoformat(turn['trace']['captured_at'])>=datetime.fromisoformat(state['request_started'])
                    assert not turn['answer'].get('cache')
                    events.append(dict(round=name,id=turn['id'],rule_version=event['rule_version'],sql_event=event))
                proofs=[]
                case_pending=False
                for cite in row['citation_checks']:
                    doc,context=evidence_for_citation(sql,cite)
                    key=citation_key(result['dataset'],row['id'],cite)
                    annotation=known.get(key)
                    proof=dict(round=name,id=row['id'],question=row['question'],number=cite['number'],
                        document_id=cite['document_id'],filename=doc['filename'],locator=cite['locator'],quote=cite['excerpt'],
                        source_sha256=sha(doc['content']),source_before=context['before'],previous_section=context['previous'],
                        original_citation_correct=cite['correct'],audit_key=key)
                    if annotation:
                        assert annotation['quote']==proof['quote'] and annotation['locator']==proof['locator']
                        assert annotation['source_sha256']==proof['source_sha256']
                        assert annotation['source_before']==context['before'] and annotation['previous_section']==context['previous']
                        assert annotation.get('original_citation_correct',cite['correct'])==cite['correct']
                        proof.update(subject_mismatch=annotation['subject_mismatch'],subject_basis=annotation['evidence'])
                        if annotation['subject_mismatch']:
                            mismatches.append(proof)
                    else:
                        proof.update(subject_mismatch=None,subject_basis='pending independent source audit')
                        gaps[key]=dict(dataset=result['dataset'],case_id=row['id'],**proof)
                        pending+=1
                        case_pending=True
                    proofs.append(proof)
                    all_quotes.append(proof)
                case_mismatches[row['id']]=None if case_pending else sum(p['subject_mismatch'] is True for p in proofs)
                published=signature(row)
                all_cases.append(dict(round=name,group=group,enabled=enabled,id=row['id'],question=row['question'],
                    action=row['action'],complete_answer=row.get('complete_answer'),signature=published,
                    signature_sha256=sha(json.dumps(published,ensure_ascii=False,sort_keys=True).encode()),
                    subject_mismatches=case_mismatches[row['id']]))
                if (group=='H' and row['id']=='C01') or (group=='O' and row['id']=='D01'):
                    occurrence=(None if case_pending else bool(case_mismatches[row['id']])) if group=='H' else any(
                        D01_SENTENCE in p['quote'] for p in proofs)
                    targets.append(dict(round=name,group=group,enabled=enabled,repeat=int(name[-1]),case_id=row['id'],
                        action=row['action'],answer=row['answer']['content'],occurrence=occurrence,
                        criterion='subject_mismatch' if group=='H' else D01_SENTENCE,citations=proofs))
        target=targets[-1]
        assert target['round']==name
        model_calls=[json.loads(line) for line in (folder/'target-model-calls.jsonl').read_text(encoding='utf8').splitlines()]
        assert model_calls and all(c['case_id']==target['case_id'] and c['inputs']['stream_usage'] is False for c in model_calls)
        for call in model_calls:
            assert sha(json.dumps(call['inputs'],ensure_ascii=False).encode())==call['input_sha256']
        summaries.append(dict(sequence=sequence,round=name,group=group,enabled=enabled,repeat=int(name[-1]),attempt=state['attempt'],
            answered=measured['answered'],complete_answers=measured.get('complete_answers'),citation_count=measured['citation_count'],
            correct_citations=measured['correct_citations'],citation_fraction=f"{measured['correct_citations']}/{measured['citation_count']}",
            citation_accuracy=measured['citation_accuracy'],subject_mismatches=len(mismatches),subject_audit_pending=pending,
            target_case=target['case_id'],target_occurrence=target['occurrence'],p95_ms=measured['p95_ms'],
            environment_valid=True,environment_external_observations=len(state['external_work'])))
    table(root/'rounds.csv',summaries)
    table(root/'cases.csv',all_cases)
    dump(root/'cases.json',all_cases)
    dump(root/'target-evidence.json',targets)
    dump(root/'citation-audit.json',all_quotes)
    dump(root/'subject-audit-gaps.json',gaps)
    dump(root/'runtime-confidence-events.json',events)
    verdicts=[]
    for case,group in (('C01','H'),('D01','O')):
        rows=[t for t in targets if t['case_id']==case]
        complete=len(rows)==6 and all(r['occurrence'] is not None for r in rows)
        on=sum(r['occurrence'] is True for r in rows if r['enabled'])
        off=sum(r['occurrence'] is True for r in rows if not r['enabled'])
        verdicts.append(dict(case=case,on_occurrences=on,off_occurrences=off,rounds_per_state=3,
                             complete=complete,classification=classify(on,off) if complete else 'insufficient_valid_audited_rounds',
                             not_reproduced=complete and on==off==0))
    ready=len(summaries)==12 and not gaps and all(v['complete'] for v in verdicts)
    outcome=dict(head=meta['head'],analysis_complete=ready,preregistration_commit=RULE_COMMIT,verdicts=verdicts,
        true_regression=any(v['classification']=='real_field_regression' for v in verdicts) if ready else None,
        valid_rounds=len(summaries),attempts=len(meta['attempts']),verified_sql_events=len(events),audited_citations=len(all_quotes),
        subject_audit_pending=len(gaps),collections=len(collections),data_directories=len(directories),
        note='Classification uses only the preregistered target frequencies. Single-round metrics are descriptive; no implementation/default changes or release authorization.')
    dump(root/'decision.json',outcome)
    print(json.dumps(outcome,ensure_ascii=False,indent=2))
    return outcome


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    parser.add_argument('--supplemental',nargs='*',type=Path,default=[])
    args=parser.parse_args()
    raise SystemExit(0 if analyze(REPO/'work'/f'field-{args.batch}',args.supplemental)['analysis_complete'] else 1)

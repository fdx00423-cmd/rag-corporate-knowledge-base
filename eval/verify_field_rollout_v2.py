"""Revised rollout policy; preserve raw scores and separately disclose registered exceptions."""
import argparse
from contextlib import closing, redirect_stdout
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

REPO=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(REPO/'eval'),str(REPO/'backend')]
from verify_field_rollout import verify as verify_original
from run_temporal_applicability import dump, sha, git, PARAMETERS
from analyze_temporal_applicability import evidence_for_citation, table, read
from run_field_rollout import signature
from subject_binding_metrics import citation_key
import citations,confidence,main,sources,subject_binding,field_binding

DECISION='9126ba08df3f74296d2fc7e70e55ff15c8a2a31c'


def reconstructed(folder,case_id):
    result=read(folder/'results.json')
    metadata=read(folder.parent/'experiment.json')
    row=next(c for c in result['cases'] if c['id']==case_id)
    with patch.dict(os.environ,dict(PARAMETERS,KB_FIELD_BINDING_ENABLED='true')):
        with closing(sqlite3.connect((Path(metadata['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as sql:
            sql.row_factory=sqlite3.Row
            ordered=sorted([c for c in row['trace']['recalled'] if c.get('rerank_rank') is not None],key=lambda c:c['rerank_rank'])
            pool={}
            for number,item in enumerate(ordered,1):
                source=citations.chunk(sql,item['chunk_id'])
                context=citations.context(sql,source,json.loads(source['locator']),source['excerpt'])
                pool[number]=dict(sources.public_citation(source,number),choices=sources.quote_choices(source['excerpt'],context),
                    distance=item['distance'],rerank=item['rerank_score'],retrieval=confidence.retrieval_component(item,.75))
            pool=field_binding.attach_context(sql,subject_binding.attach_context(sql,pool))
            selected=main.prepare_generation_evidence(confidence.select_evidence(pool,confidence.evidence_budget(row['question']),question=row['question']),row['question'],field_pool=pool)
            assert {c['chunk_id'] for c in selected.values()}=={c['chunk_id'] for c in ordered if c.get('in_model')}
        spans=field_binding.preferred_spans(selected)
        prioritized=field_binding.rank_candidates(selected,spans,field_binding.competing_spans(selected)) if field_binding.needs_context(selected,spans) else selected
        payload=dict(prompt=main.answer_prompt(row['question'],selected),response_format=main.evidence_response_format(prioritized))
    return json.loads(json.dumps(payload,ensure_ascii=False)),row


def target_proof(root,runtime,case_id):
    folder=root/runtime['path']
    current,current_row=reconstructed(folder/'r1',case_id)
    reference,reference_row=reconstructed(REPO/'eval/baselines/field-rollout-20261203'/f"{runtime['group']}-default-r1"/'r1',case_id)
    calls=[json.loads(line) for line in (folder/'target-model-calls.jsonl').read_text(encoding='utf8').splitlines()]
    captured=[{k:c['inputs'][k] for k in ('prompt','response_format')} for c in calls]
    same=bool(calls) and all(c==current==reference for c in captured)
    return dict(case=case_id,run=runtime['path'],prompt_schema_identical=same,
        retrieval_identical=current_row['trace']['recalled']==reference_row['trace']['recalled'],
        matches_registered_publication=signature(current_row)==signature(reference_row),
        current_prompt_schema_sha256=sha(json.dumps(current,ensure_ascii=False,sort_keys=True).encode()),
        historical_prompt_schema_sha256=sha(json.dumps(reference,ensure_ascii=False,sort_keys=True).encode()),
        actual_stream_usage=[c['inputs']['stream_usage'] for c in calls],
        note='Current inputs are captured at the actual model-call boundary; historical prompt/schema reconstructed read-only. This is not a claim that historical full HTTP requests were captured.',
        before=signature(reference_row),after=signature(current_row))


def verify(root, supplemental=()):
    meta=read(root/'batch.json')
    assert meta['rollout_v2'] and meta['rollout_decision_commit']==DECISION
    decision=git('show',DECISION+':docs/field-applicability-rollout-v2.md')
    assert (root/'rollout_decision.md').read_bytes()==decision
    assert sha(decision)==meta['rollout_decision_sha256']
    assert meta['models']==read(REPO/'eval/baselines/field-tiebreak-20261203/batch.json')['models']
    with redirect_stdout(io.StringIO()):
        original=verify_original(root)
    dump(root/'v1-policy-diagnostic.json',original)
    audit={}
    for path in [REPO/'eval/baselines'/p for p in ('subject-binding-citation-audit.json',
        'temporal-he001-3/supplemental-citation-audit.json','field-v2/supplemental-subject-audit.json',
        'field-tiebreak-20261203/supplemental-subject-audit.json')]+list(supplemental):
        audit.update(read(path)['citations'])
    events=read(root/'runtime-confidence-events.json')['events']
    for event in events:
        if '-default-' in event['run']:
            assert event['rule_version']=='confidence-v15-field-binding'
            assert {'field_binding','subject_binding','temporal_applicability','temporal_guard'}<=event['signals'].keys()
    summaries=__import__('csv').DictReader((root/'summary.csv').open(encoding='utf-8-sig'))
    measured={row['run']:row for row in summaries}
    checks,exceptions,proofs,subject_proofs,gaps=[],[],[],[],{}
    for runtime in meta['runs']:
        name,group=runtime['path'],runtime['group']
        if runtime['mode']=='false':
            check=next(c for c in original['checks'] if c['run']==name)
            checks.append(dict(run=name,raw_gates=check['gates'],raw_passed=check['passed'],accepted=check['passed'],exceptions=[]))
            measured[name].update(accepted=check['passed'],raw_passed=check['passed'],registered_exceptions=[])
            continue
        result=read(root/name/'r1/results.json')
        m=result['metrics'];cases=result['cases']
        if group in ('H','O'):
            historical_wrong=set()
            for historical_repeat in (1,2):
                historical_result=read(REPO/'eval/baselines/field-rollout-20261203'/f'{group}-default-r{historical_repeat}'/'r1/results.json')
                historical_wrong.update(citation_key(historical_result['dataset'],r['id'],c) for r in historical_result['cases'] for c in r['citation_checks'] if not c['correct'])
            current_wrong={citation_key(result['dataset'],r['id'],c) for r in cases for c in r['citation_checks'] if not c['correct']}
            no_new_wrong=current_wrong<=historical_wrong
        mismatches=[];pending=0
        with closing(sqlite3.connect((Path(runtime['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as sql:
            sql.row_factory=sqlite3.Row
            if group in ('H','O'):
                for row in cases:
                    for cite in row['citation_checks']:
                        doc,context=evidence_for_citation(sql,cite)
                        key=citation_key(result['dataset'],row['id'],cite)
                        proof=dict(run=name,case_id=row['id'],dataset=result['dataset'],document_id=cite['document_id'],
                            filename=doc['filename'],quote=cite['excerpt'],locator=cite['locator'],source_sha256=sha(doc['content']),
                            source_before=context['before'],previous_section=context['previous'],original_citation_correct=cite['correct'])
                        annotation=audit.get(key)
                        if annotation:
                            assert annotation['source_sha256']==proof['source_sha256'] and annotation['quote']==proof['quote'] and annotation['locator']==proof['locator']
                            assert annotation['source_before']==context['before'] and annotation['previous_section']==context['previous']
                            proof.update(subject_mismatch=annotation['subject_mismatch'],basis=annotation['evidence'])
                            if annotation['subject_mismatch']:
                                mismatches.append(proof)
                        else:
                            proof.update(subject_mismatch=None,basis='pending independent original-source audit')
                            gaps[key]=proof;pending+=1
                        subject_proofs.append(proof)
        raw={};used=[]
        old_check=next(c for c in original['checks'] if c['run']==name)
        if group=='F':
            raw=old_check['gates']
        elif group=='H':
            raw=dict(answered_13=m['answered']==13,subject_mismatches_zero=not mismatches,subject_audited=pending==0,
                     V02_correct=old_check['gates']['V02_correct'],no_new_wrong_citations=no_new_wrong)
            previous_h=read(REPO/'eval/baselines/field-order-v2/H1'/f"r{runtime['repeat']}"/'results.json')
            raw['no_new_answer_to_refuse']=not any(a['action']=='answer' and b['action']=='refuse' for a,b in zip(previous_h['cases'],cases,strict=True))
            current_h04,current_h04_row=reconstructed(root/name/'r1','H04')
            h04_matches=[]
            for historical_repeat in (1,2):
                old_h04,old_h04_row=reconstructed(REPO/'eval/baselines/field-rollout-20261203'/f'H-default-r{historical_repeat}'/'r1','H04')
                if signature(current_h04_row)==signature(old_h04_row):
                    h04_matches.append(dict(historical_repeat=historical_repeat,prompt_schema_identical=current_h04==old_h04,
                        retrieval_identical=current_h04_row['trace']['recalled']==old_h04_row['trace']['recalled']))
            raw['H04_within_registered_selection']=any(p['prompt_schema_identical'] and p['retrieval_identical'] for p in h04_matches)
            proofs.append(dict(case='H04',run=name,matching_registered_variants=h04_matches,
                note='Both historical variants are preserved; reconstructed inputs only, no new model requests.'))
            proof=target_proof(root,runtime,'C01');proofs.append(proof)
            if mismatches and all(p['case_id']=='C01' for p in mismatches) and proof['prompt_schema_identical'] and proof['retrieval_identical'] and proof['matches_registered_publication']:
                used.append('C01_registered_subject_selection_drift')
        else:
            ratio=Fraction(m['correct_citations'],m['citation_count'])
            previous=read(REPO/'eval/baselines/field-tiebreak-20261203'/f"O-on{min(runtime['repeat'],3)}"/'results/results.json')
            raw=dict(answered_25=m['answered']==25,citation_accuracy_at_least_37_of_38=ratio>=Fraction(37,38),
                no_new_answer_to_refuse=not any(a['action']=='answer' and b['action']=='refuse' for a,b in zip(previous['cases'],cases,strict=True)),
                F04_correct_and_answered=old_check['gates']['F04_correct_and_answered'],five_correct_refusals=m['expected_refusals']==5,
                S03_correct=old_check['gates']['S03_correct'],F05_correct=old_check['gates']['F05_correct'],
                subject_mismatches_zero=not mismatches,subject_audited=pending==0,no_new_wrong_citations=no_new_wrong)
            proof=target_proof(root,runtime,'D01');proofs.append(proof)
            historical=read(REPO/'eval/baselines/field-rollout-20261203/O-default-r1/r1/results.json')
            historical_wrong={citation_key(historical['dataset'],r['id'],c) for r in historical['cases'] for c in r['citation_checks'] if not c['correct']}
            current_wrong={citation_key(result['dataset'],r['id'],c) for r in cases for c in r['citation_checks'] if not c['correct']}
            if not raw['citation_accuracy_at_least_37_of_38'] and m['correct_citations']==37 and m['citation_count']==39 and current_wrong<=historical_wrong and proof['prompt_schema_identical'] and proof['retrieval_identical'] and proof['matches_registered_publication']:
                used.append('D01_registered_extra_citation_drift')
        failing=[k for k,v in raw.items() if not v]
        covered=set()
        if 'C01_registered_subject_selection_drift' in used:
            covered.add('subject_mismatches_zero')
        if 'D01_registered_extra_citation_drift' in used:
            covered.add('citation_accuracy_at_least_37_of_38')
        accepted=all(k in covered for k in failing) and pending==0
        checks.append(dict(run=name,raw_gates=raw,raw_passed=not failing,accepted=accepted,exceptions=used,
                          raw_failed_gates=failing,subject_mismatches=len(mismatches),subject_audit_pending=pending,
                          correct_citations=m['correct_citations'],citation_count=m['citation_count'],answered=m['answered']))
        if used:
            exceptions.append(dict(run=name,exceptions=used,raw_failed_gates=failing,proof=proof,
                                   note='Raw scores and frozen correctness labels are unchanged; no synthetic corrected score is used.'))
        measured[name].update(subject_mismatches=len(mismatches),subject_audit_pending=pending,accepted=accepted,
                              raw_passed=not failing,registered_exceptions=used)
    table(root/'summary-v2.csv',list(measured.values()))
    dump(root/'registered-drift-proof.json',proofs)
    dump(root/'subject-audit-v2.json',subject_proofs)
    dump(root/'subject-audit-gaps-v2.json',gaps)
    outcome=dict(head=meta['head'],decision_commit=DECISION,passed=all(c['accepted'] for c in checks) and not gaps,
        raw_all_passed=all(c['raw_passed'] for c in checks),accepted_with_registered_drift=bool(exceptions),checks=checks,
        registered_exceptions=exceptions,verified_sql_events=len(events),default_sql_events=sum('-default-' in e['run'] for e in events),
        audited_citations=original['audited_citations'],subject_audit_pending=len(gaps),
        four_required_signals=['field_binding','subject_binding','temporal_applicability','temporal_guard'])
    dump(root/'validation-v2.json',outcome)
    print(json.dumps(outcome,ensure_ascii=False,indent=2))
    return outcome


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    parser.add_argument('--supplemental',nargs='*',type=Path,default=[])
    args=parser.parse_args()
    raise SystemExit(0 if verify(REPO/'work'/f'field-{args.batch}',args.supplemental)['passed'] else 1)

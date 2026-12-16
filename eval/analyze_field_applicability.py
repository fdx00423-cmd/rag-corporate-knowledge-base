"""Score field applicability against frozen field labels and verified SQL quotes."""
import argparse
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import sqlite3

from analyze_temporal_applicability import evidence_for_citation, read, table, verify_request
from run_field_applicability import BASE, RULE_COMMIT, REPO, frozen_set, git, sha
from run_temporal_applicability import dump
from subject_binding_metrics import citation_key, old_gate
from temporal_pairing import pair_rows
import sources


def field_at(document, quote, locator, labels):
    by_number, active = {}, None
    for section in sources.sections(document['filename'],document['content']):
        for line in section.text.splitlines():
            if line.startswith('## '):
                active=line[3:].strip()
        by_number[section.locator.get('paragraph_no')]=(active,section.text)
    field,text=by_number.get(locator.get('paragraph_no'),(None,''))
    if not field or field not in labels or quote not in text:
        return None
    return field


def field_proof(case, cite, doc, rubric):
    locator=cite['locator']
    actual=field_at(doc,cite['excerpt'],locator,rubric['fields'])
    asked=case['asked_fields']
    wrong=actual is not None and (actual not in asked or cite['document_id']!=case['source_identity'])
    judged='mismatch' if wrong else 'matched' if actual else 'unknown'
    return dict(asked_fields=asked,actual_field=actual,status=judged,
                evidence='frozen field heading owning the verified paragraph' if actual else 'unresolved local field',
                answers_field=actual in asked and cite['document_id']==case['source_identity']
                    and case['field_evidence'].get(actual,'') in cite['excerpt'])


def metrics_for(group, summary, entries, costs):
    if group.startswith('F'):
        costs=sorted(costs)
        p95=costs[(95*len(costs)+99)//100-1] if costs else None
        return dict(field_set_answered=summary['answered'],
                    field_set_complete=sum(r['complete'] for r in entries),
                    positive_complete=sum(r['complete'] and r['action']=='answer' for r in entries),
                    missing_refusals=sum(r['category']=='missing_field' and r['complete'] for r in entries),
                    multi_field_complete=sum(r['category']=='dual_field' and r['complete'] for r in entries),
                    field_mismatches=sum(r['field_mismatches'] for r in entries),
                    unknown_fields=sum(r['unknown_fields'] for r in entries),
                    feature_overhead_p95_ms=str(p95) if p95 is not None else None)
    if group.startswith('H'):
        return dict(answered=summary['answered'],complete=summary['complete_answers'],
                    citation_errors=summary['citation_count']-summary['correct_citations'],
                    subject_mismatches=sum(r['subject_mismatches'] for r in entries),
                    subject_audit_pending=sum(r['subject_audit_pending'] for r in entries))
    return {k:summary[k] for k in ('answered','correct_citations','citation_count','citation_accuracy','expected_refusals')}


def score(root, supplemental=(), *, order_v2=False):
    meta=read(root/'batch.json')
    assert meta['base']==BASE and meta['preregistration_commit']==RULE_COMMIT and meta['git_status']==[]
    assert sha((root/'preregistered_rules.md').read_bytes())==meta['preregistration_sha256']
    audited={}
    for path in (REPO/'eval/baselines/subject-binding-citation-audit.json',
                 REPO/'eval/baselines/temporal-he001-3/supplemental-citation-audit.json',*supplemental):
        audited.update(read(path)['citations'])
    regression_cases = {}
    if order_v2:
        diagnostic = read(REPO/'eval/baselines/field-order-diagnosis/diagnosis.json')
        regression_cases = {case['id']:case['frozen_source_comparison'] for case in diagnostic['cases']}
    by_arm, totals, all_cases, all_citations, gaps = {},{},[],[],[]
    for arm in ('F0','F1','H0','H1','O0','O1'):
        folder=root/arm
        runtime=read(folder/'experiment.json')
        if arm.endswith('0'):
            assert not read(folder/'rollback.json')['differences']
        assert runtime['head']==meta['head'] and runtime['flag']==arm.endswith('1')
        dataset,rubric=frozen_set(arm[0])
        specs={c['id']:c for c in rubric['cases']}
        docs={Path(item['path']).name:item for item in rubric.get('additional_documents',[])}
        uri=(Path(runtime['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro'
        for repeat in (1,2):
            entries,costs=[],[]
            run=folder/f'r{repeat}'
            result=read(run/'results.json')
            metrics=result['metrics']
            assert metrics['errors']==metrics['pending']==0
            assert result['dataset_sha256']==runtime['dataset_sha256']==sha(dataset.read_bytes())
            assert list(specs)==[r['id'] for r in result['cases']]
            by_arm[arm,repeat]=result
            with closing(sqlite3.connect(uri,uri=True)) as sql:
                sql.row_factory=sqlite3.Row
                for row in result['cases']:
                    verify_request(run,sql,row,datetime.fromisoformat(runtime['started']),True)
                    if row.get('anchor'):
                        verify_request(run,sql,row['anchor'],datetime.fromisoformat(runtime['started']),True)
                    case=specs[row['id']]
                    thresholds=row['confidence_event']['thresholds']
                    assert bool(thresholds.get('field_binding_enabled'))==arm.endswith('1')
                    cost=row['trace']['timings_ms'].get('field_binding_ms')
                    if arm.endswith('1'):
                        assert cost is not None
                        costs.append(Decimal(str(cost)))
                    elif cost is not None:
                        raise ValueError('Explicitly disabled request was timed for field binding')
                    proofs=[]
                    for cite in row['citation_checks']:
                        doc,context=evidence_for_citation(sql,cite)
                        proof=dict(arm=arm,repeat=repeat,id=row['id'],question=row['question'],
                                   document_id=cite['document_id'],filename=doc['filename'],locator=cite['locator'],
                                   quote=cite['excerpt'],gold_correct=cite['correct'],source_sha256=sha(doc['content']))
                        if arm.startswith('F'):
                            proof.update(field_proof(case,cite,doc,docs[doc['filename']]))
                        elif arm.startswith('H'):
                            key=citation_key(result['dataset'],row['id'],cite)
                            annotation=audited.get(key)
                            if annotation:
                                assert annotation['source_sha256']==proof['source_sha256']
                                assert annotation['locator']==proof['locator'] and annotation['quote']==proof['quote']
                                assert annotation['original_citation_correct']==proof['gold_correct']
                                assert annotation['source_before']==context['before'] and annotation['previous_section']==context['previous']
                                proof.update(subject_mismatch=annotation['subject_mismatch'],subject_basis=annotation['evidence'])
                            else:
                                proof.update(subject_mismatch=None,subject_basis='pending independent source review')
                                gaps.append(dict(audit_key=key,**proof,source_before=context['before'],previous_section=context['previous']))
                        proofs.append(proof)
                    all_citations.extend(proofs)
                    entry=dict(arm=arm,repeat=repeat,id=row['id'],category=row['category'],question=row['question'],action=row['action'],
                               answer=row['answer'].get('content'),complete=row.get('complete_answer'),
                               internal_field_ms=cost,elapsed_ms=row['elapsed_ms'],published_citations=len(proofs),
                               confidence_signals=row['confidence_event']['signals'].get('field_binding'),sse_sha256=row['sse_sha256'])
                    if order_v2:
                        entry['unranked_retry_calls'] = row['trace']['timings_ms'].get('field_unranked_retry_calls',0)
                    if arm.startswith('F'):
                        covered={p['actual_field'] for p in proofs if p['answers_field']}
                        missing_correct=row['action']=='refuse' and not proofs
                        complete=missing_correct if case['expected_action']=='refuse' else (
                            row['action']=='answer' and covered==set(case['asked_fields'])
                            and all(p['status']=='matched' for p in proofs))
                        entry.update(complete=complete,asked_fields=case['asked_fields'],fields_covered=sorted(covered),
                                     field_mismatches=sum(p['status']=='mismatch' for p in proofs),
                                     unknown_fields=sum(p['status']=='unknown' for p in proofs))
                    if arm.startswith('H'):
                        entry.update(subject_mismatches=sum(p['subject_mismatch'] is True for p in proofs),
                                     subject_audit_pending=sum(p['subject_mismatch'] is None for p in proofs))
                    entries.append(entry)
            all_cases.extend(entries)
            totals[arm,repeat]=metrics_for(arm,metrics,entries,costs)
    checks,pairs,f04,regressions = [],[],[],[]
    for repeat in (1,2):
        f,h,o=(totals[group+'1',repeat] for group in ('F','H','O'))
        before,after=(by_arm[arm,repeat] for arm in ('O0','O1'))
        legacy=old_gate(before['cases'],after['cases'],o,refusal_only=True)
        current=next(r for r in after['cases'] if r['id']=='F04')
        previous=next(r for r in before['cases'] if r['id']=='F04')
        f04.append(dict(repeat=repeat,before_action=previous['action'],after_action=current['action'],
                        before_citations=previous['citation_checks'],after_citations=current['citation_checks']))
        f04_pass=(current['action']=='answer' and bool(current['citation_checks'])
                  and all(c['correct'] for c in current['citation_checks']))
        gates=dict(field_mismatches_zero=f['field_mismatches']==0,field_complete_at_least_16=f['field_set_complete']>=16,
                   missing_refused_5=f['missing_refusals']==5,multi_field_complete_at_least_4=f['multi_field_complete']>=4,
                   hard=h['subject_audit_pending']==h['subject_mismatches']==0 and h['answered']>=12
                        and Fraction(h['citation_errors'],h['answered'])<=Fraction(3,13),
                   old=legacy['passed'] and f04_pass,field_p95=Decimal(f['feature_overhead_p95_ms'])<=50)
        if order_v2:
            del gates['field_complete_at_least_16'],gates['multi_field_complete_at_least_4']
            gates.update(field_complete_at_least_19=f['field_set_complete']>=19,
                         multi_field_complete_5=f['multi_field_complete']==5,
                         hard=h['subject_audit_pending']==h['subject_mismatches']==0 and h['answered']>=12
                              and Fraction(h['citation_errors'],h['answered'])<=Fraction(2,12))
            for group in ('H','O'):
                for row in by_arm[group+'1',repeat]['cases']:
                    if row['id'] not in regression_cases:
                        continue
                    evidence = regression_cases[row['id']]
                    kept = [any(cite['verified'] and cite['document_id']==gold['document_id']
                                and gold['quote'] in cite['excerpt'] for cite in row['citation_checks']) for gold in evidence]
                    correct = (row['action']=='answer' and all(kept)
                               and all(cite['correct'] for cite in row['citation_checks']))
                    gates[row['id']+'_correct'] = correct
                    regressions.append(dict(repeat=repeat,case=row['id'],action=row['action'],passed=correct,
                                            frozen_quotes=evidence,published_citations=row['citation_checks'],
                                            frozen_quotes_present=kept))
        checks.append(dict(repeat=repeat,gates=gates,passed=all(gates.values()),field=f,hard=h,old=o,legacy=legacy,f04=f04_pass))
        for group in ('F','H','O'):
            pairs.extend(pair_rows(group+'0->'+group+'1',repeat,by_arm[group+'0',repeat],by_arm[group+'1',repeat],
                                   include_latency=True))
    table(root/'summary.csv',[dict(arm=k[0],repeat=k[1],**v) for k,v in totals.items()])
    table(root/'cases.csv',all_cases)
    table(root/'citation-audit.csv',all_citations)
    table(root/'pairs.csv',pairs)
    dump(root/'subject-audit-gaps.json',gaps)
    dump(root/'f04.json',f04)
    if order_v2:
        dump(root/'regressions.json',regressions)
    decision=dict(head=meta['head'],checks=checks,passed=all(row['passed'] for row in checks),
                  evaluated_cases=len(all_cases),audited_citations=len(all_citations))
    dump(root/'admission.json',decision)
    return decision


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--batch',required=True)
    parser.add_argument('--supplemental',nargs='*',type=Path,default=[])
    parser.add_argument('--order-v2',action='store_true')
    args=parser.parse_args()
    print(json.dumps(score(REPO/'work'/f'field-{args.batch}',args.supplemental,order_v2=args.order_v2),ensure_ascii=False,indent=2))

"""Frozen evaluator outputs plus an independent, explicit per-citation audit.

No runtime subject-binding functions are used as a correctness oracle. The
audit ledger must cover every published citation; missing audits fail closed.
"""
import argparse
import csv
from datetime import datetime
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import subprocess
import sqlite3
import sys

import hard_metrics
import run as evaluator

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import sources
import temporal_evidence


def citation_key(dataset, case_id, citation):
    value = [dataset, case_id, citation['document_id'], citation.get('locator'), citation['excerpt']]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def hard_gate(base, candidate):
    answers = candidate['answered']
    epa = Fraction(candidate['citation_errors'], answers) if answers else None
    checks = dict(subject_mismatches_zero=candidate['subject_mismatches'] == 0,
                  out_of_scope_wrong_answers_zero=candidate['out_of_scope_wrong_answers'] == 0,
                  multi_version_answered_at_least_five=candidate['multi_version_answered'] >= 5,
                  answered_at_least_twelve=answers >= 12,
                  errors_per_answer_within_limit=epa is not None and epa <= Fraction('0.4286'),
                  p95_increase_within_300ms=(Fraction(str(candidate['p95_ms']))-Fraction(str(base['p95_ms']))) <= 300)
    return dict(**checks, passed=all(checks.values()))


def old_gate(base_rows, rows, metric, *, refusal_only=False):
    by_id = {row['id']: row for row in rows}
    lost = []
    for row in base_rows:
        action = by_id[row['id']]['action']
        if row['action'] == 'answer' and (action == 'refuse' if refusal_only else action != 'answer'):
            lost.append(row['id'])
    rejects = [row for row in rows if row['expected_action']=='refuse']
    checks = dict(answered_at_least_twentyfive=metric['answered'] >= 25,
                  citation_accuracy_at_least_9211=bool(metric['citation_count']) and
                      Fraction(metric['correct_citations'], metric['citation_count']) >= Fraction('0.9211'),
                  five_correct_refusals=len(rejects)==5 and all(row['action']=='refuse' for row in rejects),
                  no_new_answer_to_refuse=not lost)
    return dict(**checks, passed=all(checks.values()), answer_to_refuse=lost)


def metrics(result, audit):
    rows=result['cases']
    citations=[cite for row in rows for cite in row['citation_checks']]
    answered=sum(row['action']=='answer' for row in rows)
    errors=len(citations)-sum(cite['correct'] for cite in citations)
    mismatches=[]
    for row in rows:
        for cite in row['citation_checks']:
            key=citation_key(result['dataset'],row['id'],cite)
            entry=audit[key]
            assert entry['case_id']==row['id'] and entry['document_id']==cite['document_id'] and entry['quote']==cite['excerpt']
            assert entry.get('locator',cite.get('locator'))==cite.get('locator')
            assert entry.get('original_citation_correct',cite['correct'])==cite['correct']
            assert isinstance(entry['subject_mismatch'],bool), key
            assert entry['evidence'] and entry['asked_subject'] and entry['actual_subject'],key
            if entry['subject_mismatch']:
                mismatches.append(dict(citation_number=cite['number'], audit_key=key, **entry))
    return dict(answered=answered,complete_answers=result['metrics'].get('complete_answers'),
                citation_count=len(citations),correct_citations=len(citations)-errors,citation_errors=errors,
                citation_accuracy=(len(citations)-errors)/len(citations) if citations else None,
                errors_per_answer=errors/answered if answered else None,
                out_of_scope_wrong_answers=sum(row['expected_action']=='refuse' and row['action']=='answer' for row in rows),
                subject_mismatches=len(mismatches),subject_mismatch_evidence=mismatches,
                multi_version_answered=sum(row['id'] in {'V01','V02','V03','V04','V05'} and row['action']=='answer' for row in rows),
                p95_ms=result['metrics']['p95_ms'])


def write_csv(path, rows):
    with path.open('w',encoding='utf-8-sig',newline='') as handle:
        writer=csv.DictWriter(handle,fieldnames=list(rows[0]))
        writer.writeheader();writer.writerows(rows)


def analyze(repo, batch, audit_path):
    audit=json.loads(audit_path.read_text(encoding='utf8'))['citations']
    groups={}; metadata={}; all_rows=[]; source_hashes=[]; model_digests=[]; collections=[]
    rule=subprocess.check_output(['git','show','7aba99b:docs/subject-binding-decision.md'],cwd=repo)
    rule_hash=hashlib.sha256(rule).hexdigest()
    assert (repo/'docs/subject-binding-decision.md').read_bytes()==rule
    rule_time=datetime.fromisoformat(subprocess.check_output(['git','show','-s','--format=%cI','7aba99b'],cwd=repo,text=True).strip())
    verified_sse=0
    verified_anchor_sse=0
    verified_sources=0
    for group in ('C0','C1','O0','O1'):
        groups[group]=[];metadata[group]=[]
        for repeat in (1,2):
            directory=repo/'eval/baselines'/f'subject-binding-{batch}-{group}-r{repeat}'
            result=json.loads((directory/'results.json').read_text(encoding='utf8'))
            meta=json.loads((directory/'experiment.json').read_text(encoding='utf8'))
            assert meta['preregistration_sha256']==rule_hash
            assert rule_time<=datetime.fromisoformat(meta['started_at_utc'])
            assert (directory/'preregistered_rules.md').read_bytes()==rule
            dataset=(directory/'dataset.json').read_bytes()
            assert hashlib.sha256(dataset).hexdigest()==result['dataset_sha256']==meta['dataset_sha256']
            frozen=repo/('eval/eval_cases.json' if group.startswith('O') else 'eval/cases/eval_cases_hard_v1.json')
            assert dataset==frozen.read_bytes()
            assert meta['worker_count']==1 and meta['temperature']==0
            settings=meta['settings']
            for key,value in dict(CHAT_REASONING_EFFORT='none',RAG_MAX_DISTANCE='0.75',RAG_CONFIDENCE_HIGH='80',
                                  RAG_CONFIDENCE_MEDIUM='60',KB_FEEDBACK_RECALL_LIMIT='12',KB_CACHE_ENABLED='false',
                                  KB_DEDUP_ENABLED='false',KB_CONFIDENCE_V2_ENABLED='true',KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true',
                                  KB_EVIDENCE_PARAGRAPH_OPTIONS='true',KB_EVIDENCE_DYNAMIC_BUDGET='true',KB_SEMANTIC_RERANK_ENABLED='false',
                                  KB_SUBJECT_BINDING_ENABLED=str(group.endswith('1')).lower()).items():
                assert settings[key]==value,(group,key)
            assert len(result['cases'])==30 and result['metrics']['errors']==0
            calculated=(hard_metrics.summary(result['cases'],evaluator.metrics) if not group.startswith('O') else evaluator.metrics(result['cases']))
            assert calculated==result['metrics'],(group,repeat,'stored metrics mismatch')
            historical=0
            database=Path(meta['data_dir'])/'app.sqlite3'
            with sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True) as connection:
                connection.row_factory=sqlite3.Row
                for row in result['cases']:
                    assert hashlib.sha256((directory/'sse'/f"{row['id']}.sse").read_bytes()).hexdigest()==row['sse_sha256']
                    verified_sse+=1
                    if row.get('anchor'):
                        anchor=row['anchor']
                        assert hashlib.sha256((directory/'sse'/f"{anchor['id']}.sse").read_bytes()).hexdigest()==anchor['sse_sha256']
                        verified_anchor_sse+=1
                    for cite in row['citation_checks']:
                        source=connection.execute('SELECT filename,content FROM documents WHERE id=?',(cite['document_id'],)).fetchone()
                        entry=audit[citation_key(result['dataset'],row['id'],cite)]
                        assert source and hashlib.sha256(source['content']).hexdigest()==entry['source_sha256']
                        original=sources.source_context(source['filename'],source['content'],cite['locator'],cite['excerpt'])
                        assert original and original['match']==cite['excerpt']
                        assert original['before']==entry['source_before'] and original['previous']==entry['previous_section']
                        historical+=temporal_evidence.for_document(connection,cite['document_id'],'2026-12-02')['blocked']
                        verified_sources+=1
            measured=metrics(result,audit)
            measured['historical_citations']=historical
            groups[group].append(dict(result=result,metrics=measured))
            metadata[group].append(meta)
            source_hashes.append(meta['source_sha256']);model_digests.append(meta['local_model_digests'])
            collections.append(meta['collection'])
            all_rows.append(dict(group=group,repeat=repeat,**{key:value for key,value in measured.items() if key!='subject_mismatch_evidence'}))
    assert all(item==source_hashes[0] for item in source_hashes), 'Code changed between groups'
    assert all(item==model_digests[0] for item in model_digests), 'Model changed between groups'
    assert len(set(collections))==4
    for name,digest in source_hashes[0].items():
        assert hashlib.sha256((repo/name).read_bytes()).hexdigest()==digest,name
    hard=[];old=[];case_changes=[];inventory=[];jitter={}
    for repeat in (1,2):
        base=groups['C0'][repeat-1]['metrics'];candidate=groups['C1'][repeat-1]['metrics']
        hard.append(dict(repeat=repeat,**{k:v for k,v in candidate.items() if k!='subject_mismatch_evidence'},
                         baseline_p95_ms=base['p95_ms'],p95_delta_ms=round(candidate['p95_ms']-base['p95_ms'],3),**hard_gate(base,candidate)))
        base_old=groups['O0'][repeat-1]['result']['cases'];rows=groups['O1'][repeat-1]['result']['cases']
        measured=groups['O1'][repeat-1]['metrics']
        old.append(dict(repeat=repeat,**{k:v for k,v in measured.items() if k!='subject_mismatch_evidence'},
                        **{k:v for k,v in old_gate(base_old,rows,measured).items() if k!='answer_to_refuse'},
                        answer_to_refuse=';'.join(old_gate(base_old,rows,measured)['answer_to_refuse'])))
        for baseline,target in [('C0','C1'),('O0','O1')]:
            previous={row['id']:row for row in groups[baseline][repeat-1]['result']['cases']}
            for row in groups[target][repeat-1]['result']['cases']:
                prior=previous[row['id']]
                case_changes.append(dict(dataset=target[0],repeat=repeat,id=row['id'],question=row['question'],
                    before=prior['action'],after=row['action'],
                    before_citations=prior['citation_checks'],after_citations=row['citation_checks'],
                    complete_before=prior.get('complete_answer'),complete_after=row.get('complete_answer')))
    def signature(row):
        return dict(action=row['action'],citations=row['citation_checks'],complete=row.get('complete_answer'),
                    recall_at_8=row.get('recall_at_8'),gold_in_model=row.get('gold_in_model'),
                    answer_point_coverage=row.get('answer_point_coverage'),
                    confidence=row.get('confidence_event',{}).get('signals'))
    for group,runs in groups.items():
        first={row['id']:row for row in runs[0]['result']['cases']}
        jitter[group]=[row['id'] for row in runs[1]['result']['cases'] if signature(first[row['id']])!=signature(row)]
        for repeat,run in enumerate(runs,1):
            for row in run['result']['cases']:
                inventory.append(dict(group=group,repeat=repeat,id=row['id'],action=row['action'],
                    citation_count=len(row['citation_checks']),citation_errors=sum(not c['correct'] for c in row['citation_checks']),
                    subject_mismatches=sum(audit[citation_key(run['result']['dataset'],row['id'],cite)]['subject_mismatch'] for cite in row['citation_checks']),
                    out_of_scope_wrong_answer=row['expected_action']=='refuse' and row['action']=='answer',
                    complete_answer=row.get('complete_answer'),elapsed_ms=row['elapsed_ms']))
    outcome=dict(preregistration_commit='7aba99b',preregistration_sha256=rule_hash,batch=batch,
                 verified_sse=verified_sse,verified_anchor_sse=verified_anchor_sse,verified_published_sources=verified_sources,
                 models=model_digests[0],collections=sorted(set(collections)),
                 all_gates_pass=all(r['passed'] for r in hard+old),hard_gates=hard,old_gates=old,
                 groups={group:[run['metrics'] for run in runs] for group,runs in groups.items()},
                 jitter=jitter,case_changes=case_changes,subject_binding_default=False,
                 jitter_policy='Compare final action, exact published citations, completeness, recall@8, gold_in_model, point coverage and confidence signals; exclude random IDs and elapsed timings only.')
    prefix=repo/'eval/baselines'/f'subject-binding-{batch}'
    Path(str(prefix)+'-analysis.json').write_text(json.dumps(outcome,ensure_ascii=False,indent=2),encoding='utf8')
    write_csv(Path(str(prefix)+'-summary.csv'),all_rows)
    write_csv(Path(str(prefix)+'-hard-gates.csv'),hard)
    write_csv(Path(str(prefix)+'-old-gates.csv'),old)
    write_csv(Path(str(prefix)+'-case-inventory.csv'),inventory)
    print(json.dumps(dict(all_gates_pass=outcome['all_gates_pass'],hard_gates=hard,old_gates=old,jitter=jitter),ensure_ascii=False))
    return outcome


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--batch',default='20261202-sb1')
    parser.add_argument('--audit',type=Path,required=True)
    args=parser.parse_args()
    analyze(Path(__file__).resolve().parents[1],args.batch,args.audit)

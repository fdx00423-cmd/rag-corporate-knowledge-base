"""Check fresh paired publication and subject evidence against the frozen gates."""

from argparse import ArgumentParser
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys

REPO=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(REPO/'eval'))
from analyze_temporal_applicability import evidence_for_citation, read, table
import hard_metrics
from run import metrics, parse_stream
from run_field_applicability import frozen_set
from run_temporal_applicability import dump, sha
from subject_binding_metrics import citation_key
from temporal_pairing import publication

OLD_C01='紧急出差可先留存负责人书面同意，并在返回后2个工作日内补齐申请。'
AUDIT_FILES=('subject-binding-citation-audit.json','temporal-he001-3/supplemental-citation-audit.json',
             'field-v2/supplemental-subject-audit.json','field-tiebreak-20261203/supplemental-subject-audit.json',
             'field-merge-v2-20261203/supplemental-subject-audit.json')


def citation_set(row):
    return {json.dumps(c,ensure_ascii=False,sort_keys=True) for c in publication(row)['citations']}


def verify_turn(sql,turn,folder,started):
    payload=(folder/'sse'/f"{turn['id']}.sse").read_bytes()
    assert sha(payload)==turn['sse_sha256'] and all(turn[k]==v for k,v in parse_stream(payload).items())
    assert turn['http_status']==200
    params=(turn['conversation_id'],turn['answer_id'])
    event=dict(sql.execute('SELECT * FROM confidence_events WHERE conversation_id=? AND message_id=?',params).fetchone())
    for k in ('signals','thresholds','reason_codes'):
        event[k]=json.loads(event[k])
    assert event==turn['confidence_event'] and event['rule_version']=='confidence-v15-field-binding'
    assert {'field_binding','subject_binding','temporal_applicability','temporal_guard'}<=event['signals'].keys()
    trace=sql.execute('SELECT trace FROM retrieval_traces WHERE conversation_id=? AND answer_message_id=?',params).fetchone()
    assert trace and json.loads(trace['trace'])==turn['trace']
    if 'captured_at' in turn['trace']:
        assert datetime.fromisoformat(turn['trace']['captured_at'])>=datetime.fromisoformat(started)


def verify(root,supplemental):
    meta=read(root/'batch.json')
    assert meta['completed'] and [p['group'] for p in meta['pairs']]==['O','H']
    known={}
    for path in [REPO/'eval/baselines'/name for name in AUDIT_FILES]+supplemental:
        known.update(read(path)['citations'])
    reports,changes,subject_issues,checks=[],[],[],[]
    gaps={}
    requests=0
    for pair in meta['pairs']:
        group=pair['group']
        dataset,rubric=frozen_set(group)
        assert sha(dataset.read_bytes())==pair['dataset_sha256']
        arms={}
        source_indexes=[]
        for arm in ('baseline','candidate'):
            spec=pair[arm]
            with closing(sqlite3.connect((Path(spec['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as sql:
                sql.row_factory=sqlite3.Row
                docs=[(r['id'],r['filename'],r['version'],sha(r['content']),r['index_generation']) for r in sql.execute(
                    'SELECT id,filename,version,content,index_generation FROM documents ORDER BY id')]
                chunks=[tuple(r) for r in sql.execute('SELECT * FROM document_chunks ORDER BY chunk_id')]
                source_indexes.append(sha(json.dumps([docs,chunks],ensure_ascii=False).encode()))
                for repeat in (1,2):
                    folder=root/spec['path']/f'r{repeat}'
                    result=read(folder/'results.json')
                    assert result['dataset_sha256']==pair['dataset_sha256']
                    assert [r['id'] for r in result['cases']]==[r['id'] for r in rubric['cases']]
                    m=hard_metrics.summary(result['cases'],metrics) if group=='H' else metrics(result['cases'])
                    assert m==result['metrics'] and m['errors']==m['pending']==0
                    arms[arm,repeat]=result
                    mismatches=[]
                    pending=0
                    for row in result['cases']:
                        for turn in [row]+([row['anchor']] if row.get('anchor') else []):
                            verify_turn(sql,turn,folder,spec['started'])
                            requests+=1
                        for cite in row['citation_checks']:
                            doc,context=evidence_for_citation(sql,cite)
                            if group!='H':
                                continue
                            key=citation_key(result['dataset'],row['id'],cite)
                            proof=dict(case_id=row['id'],dataset=result['dataset'],question=row['question'],
                                document_id=cite['document_id'],filename=doc['filename'],quote=cite['excerpt'],locator=cite['locator'],
                                source_sha256=sha(doc['content']),source_before=context['before'],previous_section=context['previous'],
                                original_citation_correct=cite['correct'])
                            audit=known.get(key)
                            if audit is None:
                                gaps[key]=proof
                                pending+=1
                            else:
                                assert all(proof[k]==audit[k] for k in ('source_sha256','quote','locator','source_before','previous_section'))
                                if audit['subject_mismatch']:
                                    mismatches.append(dict(arm=arm,repeat=repeat,**proof,basis=audit['evidence']))
                    subject_issues.extend(mismatches)
                    reports.append(dict(group=group,arm=arm,repeat=repeat,answered=m['answered'],refused=m['refused'],
                        complete=m.get('complete_answers'),correct_citations=m['correct_citations'],citations=m['citation_count'],
                        citation_accuracy=m['citation_accuracy'],p95_ms=m['p95_ms'],
                        subject_mismatches=len(mismatches) if group=='H' else None,subject_audit_pending=pending if group=='H' else None))
                    if group=='H':
                        passed=not pending and m['answered']>=13 and len(mismatches)<=1 and all(
                            row['case_id']=='C01' and row['quote']==OLD_C01 and row['document_id']=='0bc93a09bc65c6dc8ddd8a409b427bd2'
                            for row in mismatches)
                        checks.append(dict(group=group,arm=arm,repeat=repeat,passed=passed))
        assert source_indexes[0]==source_indexes[1]
        pair['verified_source_index_sha256']=source_indexes[0]
        for repeat in (1,2):
            changed=0
            for before,after in zip(arms['baseline',repeat]['cases'],arms['candidate',repeat]['cases'],strict=True):
                assert before['id']==after['id'] and before['conversation_id']!=after['conversation_id']
                assert bool(before.get('anchor'))==bool(after.get('anchor'))
                if before.get('anchor'):
                    assert before['anchor']['conversation_id']!=after['anchor']['conversation_id']
                different=before['action']!=after['action'] or citation_set(before)!=citation_set(after)
                changed+=different
                if publication(before)!=publication(after) or before.get('complete_answer')!=after.get('complete_answer'):
                    changes.append(dict(group=group,repeat=repeat,case_id=before['id'],gate_difference=different,
                        recalled_identical=before['trace']['recalled']==after['trace']['recalled'],
                        before=publication(before),after=publication(after),
                        before_complete=before.get('complete_answer'),after_complete=after.get('complete_answer')))
            if group=='O':
                checks.append(dict(group=group,repeat=repeat,passed=changed==0,cases_with_action_or_citation_difference=changed))
    table(root/'end-to-end.csv',reports)
    table(root/'behavior-changes.csv',changes)
    dump(root/'behavior-changes.json',changes)
    dump(root/'subject-mismatches.json',subject_issues)
    dump(root/'subject-audit-gaps.json',gaps)
    verdict=dict(passed=not gaps and all(c['passed'] for c in checks),head=meta['head'],base=meta['base'],checks=checks,
                 verified_requests=requests,subject_audit_pending=len(gaps),pairs=meta['pairs'])
    dump(root/'behavior-decision.json',verdict)
    print(json.dumps(verdict,ensure_ascii=False,indent=2))
    return verdict['passed']


if __name__=='__main__':
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    parser.add_argument('--supplemental',nargs='*',type=Path,default=[])
    args=parser.parse_args()
    raise SystemExit(0 if verify(REPO/'work'/f'perf-{args.batch}',args.supplemental) else 1)

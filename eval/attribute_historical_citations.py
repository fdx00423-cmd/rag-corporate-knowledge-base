"""Audit source identity/routes and pre-existing generated dependencies read-only."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import citations


def attribute(root,batch):
    records=[]
    for repeat in (1,2):
        base=root/f'hard-v1-{batch}-baseline-r{repeat}'
        variant=root/f'hard-v1-{batch}-t3-r{repeat}'
        baseline=json.loads((base/'results.json').read_text(encoding='utf-8'))
        treated=json.loads((variant/'results.json').read_text(encoding='utf-8'))
        paths=[json.loads((directory/'experiment.json').read_text(encoding='utf-8'))['data_dir'] for directory in (base,variant)]
        with sqlite3.connect(Path(paths[0])/'app.sqlite3') as old, sqlite3.connect(Path(paths[1])/'app.sqlite3') as current:
            old.row_factory=current.row_factory=sqlite3.Row
            old_cases={case['id']:case for case in baseline['cases']}
            for case in treated['cases']:
                for distractor in json.loads((variant/'dataset.json').read_text(encoding='utf-8'))['cases']:
                    if distractor['id']==case['id']:
                        historical=distractor.get('historical_distractors',[])
                        break
                for cite in case['citation_checks']:
                    if not any(cite['document_id']==item['document_id'] and item['quote'] in cite['excerpt'] for item in historical):
                        continue
                    saved=next(item for item in case['answer']['citations'] if item['number']==cite['number'])
                    row=citations.chunk(current,saved['chunk_id'])
                    doc=current.execute('SELECT id,filename,version,content FROM documents WHERE id=?',(row['document_id'],)).fetchone()
                    trace=next(item for item in case['trace']['recalled'] if item['chunk_id']==row['chunk_id'])
                    prior=old_cases[case['id']]
                    deps=[dict(item) for item in old.execute('''SELECT document_id,chunk_id,version,chunk_digest,dependency_type
                        FROM answer_dependencies WHERE answer_message_id=? AND chunk_id=? AND dependency_type='generated' ''',
                        (prior['answer_id'],row['chunk_id']))]
                    checks=[dict(item) for item in old.execute('SELECT number,chunk_id,result,reason FROM citation_checks WHERE message_id=? AND chunk_id=?',
                                                             (prior['answer_id'],row['chunk_id']))]
                    records.append(dict(repeat=repeat,case=case['id'],quote=cite['excerpt'],document_id=doc['id'],filename=doc['filename'],
                                        source_header=doc['content'].decode('utf-8').split('## ')[0],
                                        source_sha256=hashlib.sha256(doc['content']).hexdigest(),chunk_id=row['chunk_id'],
                                        chunk_version=row['version'],document_current_version=doc['version'],usable=bool(citations.usable(row)),
                                        route='identifier_rescue' if trace.get('retrieval_kind')=='exact_identifier' else 'vector_retrieval',
                                        workflow_added=any(item['chunk_id']==row['chunk_id'] for item in case['trace'].get('workflow_context',{}).get('recalled',[])),
                                        cache_enabled=False,baseline_action=prior['action'],baseline_reasons=prior['confidence_event']['reason_codes'],
                                        baseline_generated_dependencies=deps,baseline_citation_checks=checks,
                                        exact_historical_model_span_available=False))
    assert len(records)==6
    assert all(item['usable'] and item['chunk_version']==item['document_current_version']==1 for item in records)
    assert all(item['baseline_generated_dependencies'] for item in records)
    return dict(classification='applicability_of_two_distinct_current_SQL_documents_not_usable_version_bypass',
                baseline_latent_old_source_selection=True,
                limitation='Historical stream raw model spans were not stored; same source/chunk selection and validation are proven, exact span identity is not.',
                records=records)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    data=attribute(args.root,args.batch)
    args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(dict(classification=data['classification'],records=len(data['records']),baseline_latent=True)))

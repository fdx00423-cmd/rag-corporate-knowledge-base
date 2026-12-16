"""Read-only measurement sidecar. Original results.json/SSE are never rewritten."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import citations
import confidence
import main
import rag_features
import sources
import temporal_evidence


def counts(rows,historical):
    citations_list=[cite for row in rows for cite in row['citation_checks']]
    answered=sum(row['action']=='answer' for row in rows)
    correct=sum(cite['correct'] for cite in citations_list)
    errors=len(citations_list)-correct
    return dict(answered=answered,citation_count=len(citations_list),correct_citations=correct,citation_errors=errors,
                errors_per_answer=errors/answered if answered else None,
                complete_answers=sum(row['complete_answer'] for row in rows),
                historical_citations=sum(historical[row['id']] for row in rows),
                out_of_scope_wrong_answers=sum(row['expected_action']=='refuse' and row['action']=='answer' for row in rows))


def enrich(directory,database):
    result_path=directory/'results.json'
    original_hash=hashlib.sha256(result_path.read_bytes()).hexdigest()
    data=json.loads(result_path.read_text(encoding='utf-8'))
    dataset=json.loads((directory/'dataset.json').read_text(encoding='utf-8'))
    metadata=json.loads((directory/'experiment.json').read_text(encoding='utf-8'))
    for name,value in rag_features.evidence_flags().items():
        assert str(value).lower()==metadata['settings'][name]
    per_case=[]
    historical={}
    with sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True) as connection:
        connection.row_factory=sqlite3.Row
        for row in data['cases']:
            retired=[]
            for cite in row['citation_checks']:
                proof=temporal_evidence.for_document(connection,cite['document_id'],dataset['evaluation_date'])
                if proof['blocked']:
                    retired.append(dict(citation=cite,proof=proof))
            historical[row['id']]=len(retired)
            ranked=sorted([item for item in [*row['trace'].get('recalled',[]),*row['trace'].get('workflow_context',{}).get('recalled',[])]
                           if item.get('rerank_rank') is not None],key=lambda item:item['rerank_rank'])
            pool={}
            for number,item in enumerate(ranked,1):
                source=citations.chunk(connection,item['chunk_id'])
                context=citations.context(connection,source,json.loads(source['locator']),source['excerpt'])
                pool[number]=dict(sources.public_citation(source,number),choices=sources.quote_choices(source['excerpt'],context),
                                  distance=item['distance'],rerank=item['rerank_score'],retrieval=confidence.retrieval_component(item,.75))
            selected=main.prepare_generation_evidence(confidence.select_evidence(pool,confidence.evidence_budget(row['question'])),row['question'])
            selected=main.generation_evidence(selected)
            assert {item['chunk_id'] for item in selected.values()}=={item['chunk_id'] for item in ranked if item.get('in_model')},row['id']
            allowed=[dict(number=number,chunk_id=item['chunk_id'],document_id=item['document_id'],
                          spans=[dict(span=span,text=choice['text']) for span,choice in item['choices'].items()])
                     for number,item in selected.items()]
            foreign=[]
            if row['category']=='temporal_version':
                for other in dataset['cases']:
                    if other['category']!='temporal_version' or other['id']==row['id']:
                        continue
                    for gold in other['gold_evidence']:
                        for quote in gold['supporting_quotes']:
                            for cite in row['citation_checks']:
                                if cite['document_id']==gold['document_id'] and quote in cite['excerpt']:
                                    foreign.append(dict(citation=cite['number'],quote=quote,belongs_to_case=other['id'],document_id=cite['document_id']))
            signature=dict(action=row['action'],citations=[{key:cite[key] for key in ['document_id','excerpt','locator','correct']} for cite in row['citation_checks']],
                           complete_answer=row['complete_answer'],recall_at_8=row['recall_at_8'],gold_in_model=row['gold_in_model'],
                           answer_point_coverage=row['answer_point_coverage'],historical_citations=len(retired),subject_mismatches=foreign)
            per_case.append(dict(id=row['id'],category=row['category'],metrics=counts([row],historical),signature=signature,
                                 historical_sources=retired,subject_mismatches=foreign,allowed_spans=allowed,
                                 recognized_slots=len(confidence.requested_slots(row['question'])),evidence_budget=confidence.evidence_budget(row['question'])))
    categories={category:dict(data['metrics']['by_category'][category],**counts([row for row in data['cases'] if row['category']==category],historical))
                for category in data['metrics']['by_category']}
    result=dict(phase=data['phase'],dataset_sha256=data['dataset_sha256'],results_sha256=original_hash,
                preregistration_commit=metadata['preregistration_commit'],metrics=dict(data['metrics'],**counts(data['cases'],historical)),
                by_category=categories,cases=per_case)
    (directory/'decision_metrics.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    assert hashlib.sha256(result_path.read_bytes()).hexdigest()==original_hash
    print(json.dumps(dict(phase=data['phase'],answered=result['metrics']['answered'],errors_per_answer=result['metrics']['errors_per_answer'],
                         historical_citations=result['metrics']['historical_citations']),ensure_ascii=False),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--run',type=Path,required=True)
    parser.add_argument('--db',type=Path,required=True)
    args=parser.parse_args()
    enrich(args.run,args.db)

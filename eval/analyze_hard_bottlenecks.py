"""Offline context-budget ablation over saved, already-authorized fixture traces.

No model call and no authorization decisions. This does not substitute for the
online answer A/B and is excluded from the preregistered retention gates.
"""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import citations
import confidence
import main
import sources


def analyze(root,batch):
    records=[]
    for repeat in (1,2):
        directory=root/f'hard-v1-{batch}-baseline-r{repeat}'
        data=json.loads((directory/'results.json').read_text(encoding='utf-8'))
        experiment=json.loads((directory/'experiment.json').read_text(encoding='utf-8'))
        with sqlite3.connect((Path(experiment['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True) as connection:
            connection.row_factory=sqlite3.Row
            for case in data['cases']:
                if case['expected_action']!='answer':
                    continue
                ranked=sorted([item for item in case['trace']['recalled'] if item.get('rerank_rank') is not None],
                              key=lambda item:item['rerank_rank'])
                pool={item['chunk_id'] for item in ranked}
                gold=case['gold_fragment_checks']
                record=dict(repeat=repeat,id=case['id'],category=case['category'],
                            pool_gold_recall=sum(bool(pool & set(unit['chunk_ids'])) for unit in gold)/len(gold),
                            top8_gold_recall=case['recall_at_8'],actual_model_gold_recall=case['gold_in_model'],
                            actual_model_count=sum(bool(item.get('in_model')) for item in ranked),
                            recognized_slots=len(confidence.requested_slots(case['question'])),
                            actual_budget=confidence.evidence_budget(case['question']),
                            workflow_context_additions=len(case['trace'].get('workflow_context',{}).get('recalled',[])))
                if case['category']=='long_document':
                    candidates={}
                    for number,item in enumerate(ranked,1):
                        row=citations.chunk(connection,item['chunk_id'])
                        original=citations.context(connection,row,json.loads(row['locator']),row['excerpt'])
                        candidates[number]={**sources.public_citation(row,number),
                                            'choices':sources.quote_choices(row['excerpt'],original),
                                            'distance':item['distance'],'rerank':item['rerank_score'],
                                            'retrieval':confidence.retrieval_component(item,.75)}
                    for limit in (8,12):
                        selected=main.prepare_generation_evidence(confidence.select_evidence(candidates,limit),case['question'])
                        selected_ids={item['chunk_id'] for item in selected.values()}
                        record[f'budget_{limit}_count']=len(selected_ids)
                        record[f'budget_{limit}_gold_recall']=sum(bool(selected_ids & set(unit['chunk_ids'])) for unit in gold)/len(gold)
                    actual=main.prepare_generation_evidence(confidence.select_evidence(
                        candidates,record['actual_budget']),case['question'])
                    assert {item['chunk_id'] for item in actual.values()}=={item['chunk_id'] for item in ranked if item.get('in_model')}, case['id']
                records.append(record)
    semantic=[]
    equal=0
    for repeat in (1,2):
        a=json.loads((root/f'hard-v1-{batch}-baseline-r{repeat}/results.json').read_text(encoding='utf-8'))
        b=json.loads((root/f'hard-v1-{batch}-t2-r{repeat}/results.json').read_text(encoding='utf-8'))
        for before,after in zip(a['cases'],b['cases']):
            signature=lambda row:[(item['chunk_id'],item.get('rerank_rank'),item.get('rerank_score')) for item in row['trace']['recalled']]
            equal+=signature(before)==signature(after)
            semantic.append(after['trace']['timings_ms']['semantic_rerank_ms'])
    ordered=sorted(semantic)
    return dict(disclaimer='Offline evidence selection only; no new model answers; not a retention criterion.',
                context_budget_records=records,unchanged_t2_rerank_cases=equal,t2_cases=len(semantic),
                semantic_ms_min=min(semantic),semantic_ms_median=(ordered[29]+ordered[30])/2,semantic_ms_max=max(semantic))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    data=analyze(args.root,args.batch)
    args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({key:value for key,value in data.items() if key!='context_budget_records'},ensure_ascii=False))

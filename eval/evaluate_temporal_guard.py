"""Evaluate the user's four jointly required conditions; audit all SQL sources."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import temporal_evidence
from dataset_support import load_dataset
import hard_metrics
from run import metrics,parse_stream


def acceptance(metric,baseline,obsolete):
    return dict(no_obsolete_citations=obsolete==0,answer_floor=metric['answered']>=12,
                no_near_miss_answers=metric['out_of_scope_wrong_answers']==0,
                citation_non_regression=metric['citation_accuracy'] is not None and
                                        metric['citation_accuracy']>=baseline['citation_accuracy'])


def evaluate(root,batch):
    dataset_path=Path(__file__).parent/'cases/eval_cases_hard_v1.json'
    dataset=load_dataset(dataset_path)
    digest=hashlib.sha256(dataset_path.read_bytes()).hexdigest()
    rounds=[]
    for repeat in (1,2):
        directory=root/f'hard-v1-{batch}-t3_guard-r{repeat}'
        data=json.loads((directory/'results.json').read_text(encoding='utf-8'))
        metadata=json.loads((directory/'experiment.json').read_text(encoding='utf-8'))
        baseline=json.loads((root/f'hard-v1-{batch}-baseline-r{repeat}/results.json').read_text(encoding='utf-8'))
        assert data['dataset_sha256']==digest
        assert metadata['settings']['KB_TEMPORAL_PUBLICATION_GUARD_ENABLED']=='true'
        assert metadata['settings']['KB_CONFIDENCE_V2_ENABLED']=='true'
        assert metadata['settings']['KB_SEMANTIC_RERANK_ENABLED']=='false'
        assert metadata['collection'].startswith('eval_hard_')
        assert hard_metrics.summary(data['cases'],metrics)==data['metrics']
        obsolete=0
        proofs=[]
        rejected=[]
        with sqlite3.connect((Path(metadata['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True) as connection:
            connection.row_factory=sqlite3.Row
            hard_metrics.map_gold_fragments(connection,dataset)
            for case in data['cases']:
                raw=(directory/'sse'/(case['id']+'.sse')).read_bytes()
                assert hashlib.sha256(raw).hexdigest()==case['sse_sha256']
                assert parse_stream(raw)['action']==case['action']
                assert case['confidence_event']['rule_version']=='confidence-v12-temporal-publication'
                for cite in case['citation_checks']:
                    proof=temporal_evidence.for_document(connection,cite['document_id'],metadata['settings']['KB_TEMPORAL_AS_OF'])
                    obsolete+=proof['blocked']
                    proofs.append(dict(case=case['id'],citation=cite['number'],**proof))
                rejected.extend(dict(case=case['id'],**proof) for proof in
                                case['confidence_event']['signals'].get('temporal_guard',{}).get('rejected',[]))
        checks=acceptance(data['metrics'],baseline['metrics'],obsolete)
        rounds.append(dict(repeat=repeat,metrics=data['metrics'],obsolete_source_citations=obsolete,
                           acceptance=checks,all_passed=all(checks.values()),source_proofs=proofs,rejected=rejected))
    return dict(dataset_sha256=digest,acceptance_document='eval/cases/temporal_guard_acceptance.md',
                default_on=all(item['all_passed'] for item in rounds),rounds=rounds,
                original_t3_default_on=False,user_clarified_misanswers_include_old_sources=True,
                original_preregistered_numeric_verdict_preserved='hard-v1-analysis.json')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    data=evaluate(args.root,args.batch)
    args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(dict(default_on=data['default_on'],rounds=[dict(repeat=r['repeat'],answered=r['metrics']['answered'],
        citation_accuracy=r['metrics']['citation_accuracy'],obsolete_source_citations=r['obsolete_source_citations'],
        acceptance=r['acceptance']) for r in data['rounds']]),ensure_ascii=False))

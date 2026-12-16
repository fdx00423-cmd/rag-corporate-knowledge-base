"""Recompute saved hard metrics, source mappings and SSE hashes; no service writes."""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess

from dataset_support import load_dataset
import hard_metrics
from judgement import citation_match
from run import metrics, parse_stream


def verify(root, batch):
    repo = Path(__file__).resolve().parents[1]
    path = repo / 'eval/cases/eval_cases_hard_v1.json'
    data = load_dataset(path)
    expected = {case['id']: case for case in data['cases']}
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    registered = subprocess.check_output(['git','show','910d41b:eval/cases/README.md'],cwd=repo)
    registration_digest = hashlib.sha256(registered).hexdigest()
    collections, streams, results = {}, 0, []
    for group in ('baseline','t2','t3'):
        for repeat in (1,2):
            directory = root / f'hard-v1-{batch}-{group}-r{repeat}'
            run = json.loads((directory/'results.json').read_text(encoding='utf-8'))
            experiment = json.loads((directory/'experiment.json').read_text(encoding='utf-8'))
            assert run['dataset_sha256'] == digest == experiment['dataset_sha256']
            assert hashlib.sha256((directory/'dataset.json').read_bytes()).hexdigest() == digest
            assert experiment['preregistration_sha256'] == registration_digest
            assert hashlib.sha256((directory/'preregistered_rules.md').read_bytes()).hexdigest() == registration_digest
            collection = experiment['collection']
            assert collection.startswith('eval_hard_') and collection != 'enterprise_documents_v2'
            if group in collections:
                assert collections[group] == collection
            collections[group] = collection
            settings = experiment['settings']
            assert settings['KB_SEMANTIC_RERANK_ENABLED'] == str(group=='t2').lower()
            assert settings['KB_CONFIDENCE_V2_ENABLED'] == str(group=='t3').lower()
            assert settings['KB_CACHE_ENABLED'] == settings['KB_DEDUP_ENABLED'] == 'false'
            assert settings['CHAT_REASONING_EFFORT'] == 'none' and settings['KB_FEEDBACK_RECALL_LIMIT'] == '12'
            assert settings['RAG_MAX_DISTANCE'] == '0.75'
            assert settings['RAG_CONFIDENCE_HIGH'] == '80' and settings['RAG_CONFIDENCE_MEDIUM'] == '60'
            assert experiment['temperature'] == 0 and experiment['worker_count'] == 1 and experiment['ready_documents'] == 113
            with sqlite3.connect((Path(experiment['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True) as connection:
                connection.row_factory=sqlite3.Row
                fragments=hard_metrics.map_gold_fragments(connection,data)
            assert len(run['cases']) == 30
            for case in run['cases']:
                gold = expected[case['id']]
                for key in ('question','category','expected_action','expected_doc_ids','expected_answer_points'):
                    assert case[key] == gold[key], (group, repeat, case['id'], key)
                raw=(directory/'sse'/(case['id']+'.sse')).read_bytes()
                assert hashlib.sha256(raw).hexdigest() == case['sse_sha256']
                assert parse_stream(raw)['action'] == case['action']
                assert case['trace']['recall_limit'] == 12
                event=case['confidence_event']
                assert event['thresholds']['high'] == 80 and event['thresholds']['medium'] == 60
                assert event['rule_version'] == ('confidence-v11-tiered-evidence-mean' if group=='t3' else 'confidence-v10-contextual-coverage')
                replay=hard_metrics.annotate(copy.deepcopy(case),gold,fragments[case['id']])
                for key in ('gold_fragment_checks','recall_at_8','gold_in_model','answer_point_coverage','complete_answer','historical_citation_count'):
                    assert replay[key] == case[key]
                for cite in case['citation_checks']:
                    relevant, points=citation_match(gold,cite['document_id'],cite['excerpt'])
                    assert cite['gold_match'] == relevant and cite['correct'] == (cite['verified'] and relevant)
                streams += 1
            assert hard_metrics.summary(run['cases'],metrics) == run['metrics']
            results.append(dict(group=group,repeat=repeat,metrics_recomputed=True,source_mapping_verified=True))
    assert len(set(collections.values())) == 3
    old = root / f'hard-v1-{batch}-compat-r1' / 'results.json'
    compat=json.loads(old.read_text(encoding='utf-8'))
    assert compat['dataset_sha256'] == hashlib.sha256((repo/'eval/eval_cases.json').read_bytes()).hexdigest()
    assert metrics(compat['cases']) == compat['metrics']
    assert abs(compat['metrics']['answered']-25) <= 1
    compat_streams=0
    for case in compat['cases']:
        for turn in [case]+([case['anchor']] if case['anchor'] else []):
            raw=(old.parent/'sse'/(turn['id']+'.sse')).read_bytes()
            assert hashlib.sha256(raw).hexdigest()==turn['sse_sha256']
            assert parse_stream(raw)['action']==turn['action']
            compat_streams+=1
    return dict(dataset_sha256=digest,preregistration_sha256=registration_digest,preregistration_commit='910d41b',
                hard_runs_verified=len(results),hard_sse_hashes_verified=streams,collections=collections,
                old_compatibility_metrics=compat['metrics'],compat_sse_hashes_verified=compat_streams,hard_results=results)


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    data=verify(args.root,args.batch)
    args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(data,ensure_ascii=False))

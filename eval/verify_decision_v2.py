"""Audit frozen inputs, preregistration order, profiles, sidecars and raw streams."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import temporal_evidence
from dataset_support import load_dataset
from enrich_decision_v2 import counts
from decision_v2 import GROUPS
import hard_metrics
from run import metrics,parse_stream


def verify(root,batch):
    repo=Path(__file__).resolve().parents[1]
    dataset_path=repo/'eval/cases/eval_cases_hard_v1.json'
    data=load_dataset(dataset_path);gold={case['id']:case for case in data['cases']}
    frozen='b05a1def9cebc9f2833364c2656634710276a226b08954395ae2940416c463d5'
    assert hashlib.sha256(dataset_path.read_bytes()).hexdigest()==frozen
    rule=subprocess.check_output(['git','show','be5c82c:docs/hard-eval-decision-v2.md'],cwd=repo)
    rule_hash=hashlib.sha256(rule).hexdigest()
    assert (repo/'docs/hard-eval-decision-v2.md').read_bytes()==rule
    registration_time=int(subprocess.check_output(['git','show','-s','--format=%ct','be5c82c'],cwd=repo))
    collections={};models=set();streams=0
    for group in GROUPS:
        for repeat in (1,2):
            directory=root/f'decision-v2-{batch}-{group}-r{repeat}'
            result=json.loads((directory/'results.json').read_text(encoding='utf-8'))
            side=json.loads((directory/'decision_metrics.json').read_text(encoding='utf-8'))
            meta=json.loads((directory/'experiment.json').read_text(encoding='utf-8'))
            assert meta['preregistration_commit']=='be5c82c' and meta['preregistration_sha256']==rule_hash
            assert (directory/'preregistered_rules.md').read_bytes()==rule
            assert registration_time<=datetime.fromisoformat(meta['started_at_utc']).timestamp()
            assert meta['dataset_sha256']==result['dataset_sha256']==side['dataset_sha256']==frozen
            assert hashlib.sha256((directory/'dataset.json').read_bytes()).hexdigest()==frozen
            assert hashlib.sha256((directory/'results.json').read_bytes()).hexdigest()==side['results_sha256']
            assert meta['ready_documents']==113 and meta['worker_count']==1 and meta['temperature']==0
            for name,expected_hash in meta['source_sha256'].items():
                source=(repo/name).read_bytes()
                if hashlib.sha256(source).hexdigest()!=expected_hash:
                    # The only post-run implementation delta is the qualified
                    # default pair; all experiment profiles explicitly set it.
                    text=source.decode('utf-8')
                    if name=='backend/rag_features.py':
                        text=text.replace('# Qualified together under the committed decision-v2 paired criterion.\n','')
                        text=text.replace('DEFAULT_CONFIDENCE_V2 = True','DEFAULT_CONFIDENCE_V2 = False')
                        text=text.replace('DEFAULT_TEMPORAL_GUARD = True','DEFAULT_TEMPORAL_GUARD = False')
                    elif name=='backend/confidence.py':
                        text=text.replace('    # Missing keys in historical checkpoints retain their original policy.\n','')
                        text=text.replace('    # Newly started requests obtain the qualified defaults through from_env().\n','')
                    assert hashlib.sha256(text.encode('utf-8')).hexdigest()==expected_hash,name
            flags=meta['settings']
            expected=dict(KB_CONFIDENCE_V2_ENABLED=str(group=='A_GUARD').lower(),
                          KB_TEMPORAL_PUBLICATION_GUARD_ENABLED=str(group=='A_GUARD').lower(),
                          KB_EVIDENCE_PARAGRAPH_OPTIONS=str(group not in {'G0','G2'}).lower(),
                          KB_EVIDENCE_DYNAMIC_BUDGET=str(group not in {'G0','G1'}).lower(),
                          KB_SEMANTIC_RERANK_ENABLED='false',KB_CACHE_ENABLED='false',KB_DEDUP_ENABLED='false',
                          CHAT_REASONING_EFFORT='none',KB_FEEDBACK_RECALL_LIMIT='12',RAG_MAX_DISTANCE='0.75',
                          RAG_CONFIDENCE_HIGH='80',RAG_CONFIDENCE_MEDIUM='60',KB_TEMPORAL_AS_OF='2026-12-02')
            assert all(flags[key]==value for key,value in expected.items()),group
            models.add(json.dumps(meta['local_model_digests'],sort_keys=True))
            if group in collections:assert collections[group]==meta['collection']
            collections[group]=meta['collection']
            assert meta['collection'].startswith('eval_hard_decision_v2_')
            with sqlite3.connect((Path(meta['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro',uri=True) as connection:
                connection.row_factory=sqlite3.Row
                fragments=hard_metrics.map_gold_fragments(connection,data)
                retired={}
                side_cases={case['id']:case for case in side['cases']}
                for case in result['cases']:
                    expected_case=gold[case['id']]
                    for field in ('question','category','expected_action','expected_doc_ids','expected_answer_points'):
                        assert case[field]==expected_case[field]
                    raw=(directory/'sse'/(case['id']+'.sse')).read_bytes()
                    assert hashlib.sha256(raw).hexdigest()==case['sse_sha256']
                    assert parse_stream(raw)['action']==case['action']
                    assert case['trace']['recall_limit']==12
                    replay=hard_metrics.annotate(dict(case),expected_case,fragments[case['id']])
                    for field in ['gold_fragment_checks','recall_at_8','gold_in_model','complete_answer']:
                        assert replay[field]==case[field]
                    retired[case['id']]=sum(temporal_evidence.for_document(connection,cite['document_id'],'2026-12-02')['blocked']
                                           for cite in case['citation_checks'])
                    assert side_cases[case['id']]['metrics']==counts([case],retired)
                    for selected in side_cases[case['id']]['allowed_spans']:
                        text=connection.execute('SELECT excerpt FROM document_chunks WHERE chunk_id=?',(selected['chunk_id'],)).fetchone()['excerpt']
                        assert all(span['text'] in text for span in selected['spans'])
                    streams+=1
                assert hard_metrics.summary(result['cases'],metrics)==result['metrics']
                assert counts(result['cases'],retired)=={key:side['metrics'][key] for key in counts(result['cases'],retired)}
    assert len(set(collections.values()))==6 and len(models)==1 and streams==360
    return dict(preregistration_commit='be5c82c',preregistration_sha256=rule_hash,preregistration_precedes_all_runs=True,
                dataset_sha256=frozen,runs=12,verified_sse=streams,distinct_collections=collections,
                model_fingerprints_equal=True,raw_results_and_frozen_metrics_recomputed=True,
                implementation_unchanged_except_qualified_defaults=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202');parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();data=verify(args.root,args.batch)
    args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8');print(json.dumps(data))

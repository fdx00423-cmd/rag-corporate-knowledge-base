"""Decision-v2 groups, always with explicit flags and a fresh isolated fixture."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time
import uuid

from dotenv import load_dotenv
import requests

from dataset_support import load_dataset


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('group', choices=['A_BASE', 'A_GUARD', 'G0', 'G1', 'G2', 'G3'])
    parser.add_argument('--dataset', type=Path, default=Path(__file__).parent / 'cases/eval_cases_hard_v1.json')
    parser.add_argument('--repeats', type=int, default=2)
    parser.add_argument('--batch', default='20261202')
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    load_dotenv(repo / '.env')
    data = load_dataset(args.dataset, repo)
    root = repo / 'work' / f'decision-v2-{args.batch}-{args.group}'
    root.mkdir(parents=True, exist_ok=False)
    temporary = root / 'temp'
    temporary.mkdir()
    collection = f'eval_hard_decision_v2_{args.batch}_{args.group.lower()}_{uuid.uuid4().hex[:10]}'
    env = dict(os.environ, KB_DATA_DIR=str(root / 'data'),
               QDRANT_URL=os.getenv('QDRANT_URL', 'http://127.0.0.1:6333'), QDRANT_COLLECTION_NAME=collection,
               EVAL_PASSWORD=secrets.token_urlsafe(24), KB_CACHE_ENABLED='false', KB_DEDUP_ENABLED='false',
               KB_FEEDBACK_RECALL_LIMIT='12', CHAT_REASONING_EFFORT='none', RAG_MAX_DISTANCE='0.75',
               RAG_CONFIDENCE_HIGH='80', RAG_CONFIDENCE_MEDIUM='60',
               KB_SEMANTIC_RERANK_ENABLED='false',
               KB_CONFIDENCE_V2_ENABLED=str(args.group=='A_GUARD').lower(),
               KB_TEMPORAL_PUBLICATION_GUARD_ENABLED=str(args.group=='A_GUARD').lower(),
               KB_EVIDENCE_PARAGRAPH_OPTIONS=str(args.group not in {'G0','G2'}).lower(),
               KB_EVIDENCE_DYNAMIC_BUDGET=str(args.group not in {'G0','G1'}).lower(),
               KB_TEMPORAL_AS_OF=data.get('evaluation_date','2026-12-02'),
               PYTHONUTF8='1', TEMP=str(temporary), TMP=str(temporary))
    python = str(repo / '.venv/Scripts/python.exe')
    rule = repo / 'docs/hard-eval-decision-v2.md'
    frozen_rule = subprocess.check_output(['git','show','be5c82c:docs/hard-eval-decision-v2.md'],cwd=repo)
    assert rule.read_bytes() == frozen_rule, 'Preregistration changed'
    dataset_hash = hashlib.sha256(args.dataset.read_bytes()).hexdigest()
    assert dataset_hash == 'b05a1def9cebc9f2833364c2656634710276a226b08954395ae2940416c463d5'
    metadata = dict(group=args.group, dataset=data['id'], dataset_sha256=dataset_hash,
                    started_at_utc=datetime.now(timezone.utc).isoformat(),
                    preregistration_commit='be5c82c', preregistration_sha256=hashlib.sha256(rule.read_bytes()).hexdigest(),
                    head=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                    collection=collection, data_dir=str(root / 'data'), worker_count=1,
                    settings={key: env.get(key) for key in ['CHAT_MODEL', 'EMBED_MODEL', 'MODEL_BASE_URL',
                        'CHAT_REASONING_EFFORT', 'RAG_MAX_DISTANCE', 'RAG_CONFIDENCE_HIGH', 'RAG_CONFIDENCE_MEDIUM',
                        'KB_CACHE_ENABLED', 'KB_DEDUP_ENABLED', 'KB_FEEDBACK_RECALL_LIMIT',
                        'KB_SEMANTIC_RERANK_ENABLED', 'KB_CONFIDENCE_V2_ENABLED',
                        'KB_TEMPORAL_PUBLICATION_GUARD_ENABLED','KB_TEMPORAL_AS_OF',
                        'KB_EVIDENCE_PARAGRAPH_OPTIONS','KB_EVIDENCE_DYNAMIC_BUDGET']}, temperature=0,
                    source_sha256={name: hashlib.sha256((repo / name).read_bytes()).hexdigest() for name in
                                   ['backend/main.py', 'backend/confidence.py', 'backend/semantic_rerank.py','backend/rag_features.py',
                                    'backend/temporal_evidence.py','backend/citations.py','backend/semantic_cache.py',
                                    'backend/vector_store.py', 'eval/prepare.py', 'eval/run.py', 'eval/hard_metrics.py']})
    base = env.get('MODEL_BASE_URL', '')
    if base.startswith('http://127.0.0.1:11434'):
        catalog = requests.get('http://127.0.0.1:11434/api/tags', timeout=5).json()['models']
        metadata['local_model_digests'] = {item['name']: item['digest'] for item in catalog
                                         if item['name'] in {env.get('CHAT_MODEL'), env.get('EMBED_MODEL')}}
    def run(arguments, **kwargs):
        subprocess.run([python, '-B', *arguments], cwd=repo, env=env, check=True, **kwargs)
    run(['eval/prepare.py', '--dataset', str(args.dataset.resolve())])
    with (root / 'server.log').open('w', encoding='utf-8') as log:
        server = subprocess.Popen([python, '-B', '-m', 'uvicorn', 'main:app', '--app-dir', 'backend',
                                   '--host', '127.0.0.1', '--port', '18095'], cwd=repo, env=env,
                                  stdout=log, stderr=subprocess.STDOUT)
        try:
            expected = 111 + len(data.get('additional_documents', []))
            for attempt in range(900):
                if server.poll() is not None:
                    raise RuntimeError('Server exited; inspect ' + str(root / 'server.log'))
                with sqlite3.connect(root / 'data/app.sqlite3') as connection:
                    states = dict(connection.execute('SELECT status,count(*) FROM documents GROUP BY status'))
                if attempt % 10 == 0:
                    print(args.group, collection, states, flush=True)
                if states.get('failed'):
                    raise RuntimeError('Index failed')
                if states.get('ready') == expected:
                    metadata['ready_documents'] = expected
                    break
                time.sleep(2)
            else:
                raise RuntimeError('Readiness timeout')
            for repeat in range(1, args.repeats + 1):
                assert hashlib.sha256(args.dataset.read_bytes()).hexdigest() == dataset_hash
                output = repo / 'eval/baselines' / f'decision-v2-{args.batch}-{args.group}-r{repeat}'
                if output.exists():
                    raise RuntimeError('Refusing existing output')
                with (root/f'round-{repeat}.log').open('w',encoding='utf-8') as round_log:
                    run(['eval/run.py', '--url', 'http://127.0.0.1:18095', '--db', str(root / 'data/app.sqlite3'),
                         '--dataset', str(args.dataset.resolve()), '--output', str(output), '--phase', f'{args.group}-r{repeat}'],
                        stdout=round_log,stderr=subprocess.STDOUT)
                (output / 'dataset.json').write_bytes(args.dataset.read_bytes())
                (output / 'preregistered_rules.md').write_bytes(rule.read_bytes())
                (output / 'experiment.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
                run(['eval/enrich_decision_v2.py','--run',str(output),'--db',str(root/'data/app.sqlite3')])
                measured=json.loads((output/'results.json').read_text(encoding='utf-8'))['metrics']
                print(args.group,repeat,{key:measured[key] for key in ['answered','correct_citations','citation_count','complete_answers','p95_ms']},flush=True)
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == '__main__':
    main()

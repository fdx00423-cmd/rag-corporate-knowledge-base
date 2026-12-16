"""Fresh fixture and two frozen-set runs, e.g. t2-on --semantic or t3-on --v2.

Run from the repository root using .venv/Scripts/python.exe -B.
Never prints or persists the generated fixture password.
"""
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time

from dotenv import load_dotenv

repo = Path(__file__).resolve().parents[1]
load_dotenv(repo / '.env')
group = sys.argv[1]
root = repo / 'work' / ('optimization-' + group)
root.mkdir(parents=True, exist_ok=False)
env = dict(os.environ, KB_DATA_DIR=str(root / 'data'),
           QDRANT_URL='http://127.0.0.1:6333', EVAL_PASSWORD=secrets.token_urlsafe(24),
           KB_CACHE_ENABLED='false', KB_DEDUP_ENABLED='false',
           KB_FEEDBACK_RECALL_LIMIT='12',
           KB_SEMANTIC_RERANK_ENABLED=str('--semantic' in sys.argv).lower(),
           KB_CONFIDENCE_V2_ENABLED=str('--v2' in sys.argv).lower(),
           CHAT_REASONING_EFFORT='none', RAG_MAX_DISTANCE='0.75',
           RAG_CONFIDENCE_HIGH='80', RAG_CONFIDENCE_MEDIUM='60',
           PYTHONUTF8='1')
python = str(repo / '.venv/Scripts/python.exe')
metadata = {
    'group': group, 'semantic': '--semantic' in sys.argv, 'confidence_v2': '--v2' in sys.argv,
    'commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
    'source_sha256': {name: hashlib.sha256((repo / name).read_bytes()).hexdigest()
                      for name in ['backend/main.py', 'backend/confidence.py', 'backend/semantic_rerank.py',
                                   'backend/confidence_store.py', 'backend/semantic_cache.py', 'backend/graph_pipeline.py',
                                   'backend/retrieval_dedup.py', 'eval/eval_cases.json', 'eval/judgement.py']},
    'settings': {key: env.get(key) for key in ['CHAT_MODEL', 'EMBED_MODEL', 'CHAT_REASONING_EFFORT',
                 'MODEL_BASE_URL', 'CHAT_BASE_URL', 'EMBED_BASE_URL', 'RAG_MAX_DISTANCE',
                 'RAG_CONFIDENCE_HIGH', 'RAG_CONFIDENCE_MEDIUM', 'KB_CACHE_ENABLED', 'KB_DEDUP_ENABLED']},
    'temperature': 0, 'limit': 12, 'worker_count': 1,
}
def run(args, **kwargs):
    return subprocess.run([python, '-B', *args], cwd=repo, env=env, check=True, **kwargs)

run(['eval/prepare.py'])
with (root / 'server.log').open('w', encoding='utf-8') as log:
    server = subprocess.Popen([python, '-B', '-m', 'uvicorn', 'main:app', '--app-dir', 'backend',
                               '--host', '127.0.0.1', '--port', '18095'],
                              cwd=repo, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        for attempt in range(900):
            if server.poll() is not None:
                raise RuntimeError('Server exited; inspect server.log')
            with sqlite3.connect(root / 'data/app.sqlite3') as c:
                states = dict(c.execute('SELECT status,count(*) FROM documents GROUP BY status'))
            if attempt % 10 == 0:
                print(group, states, flush=True)
            if states.get('failed'):
                raise RuntimeError('Index failed')
            if states.get('ready') == 111:
                metadata['ready_documents'] = 111
                break
            time.sleep(2)
        else:
            raise RuntimeError('Index readiness timeout')
        for repeat in (1, 2):
            output = repo / 'eval/baselines' / f'deep-optimization-{group}-r{repeat}'
            if output.exists():
                raise RuntimeError('Refusing existing output')
            run(['eval/run.py', '--url', 'http://127.0.0.1:18095', '--db', str(root / 'data/app.sqlite3'),
                 '--output', str(output), '--phase', f'{group}-r{repeat}'])
            (output / 'experiment.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()

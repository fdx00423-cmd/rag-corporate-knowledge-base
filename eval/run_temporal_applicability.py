"""Collect two fresh rounds for each preregistered temporal applicability arm."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import uuid

from dotenv import load_dotenv
import requests

from dataset_support import load_dataset

REPO = Path(__file__).resolve().parents[1]
GROUPS = ('T0', 'T1', 'H0', 'H1', 'O0', 'O1')
DATASETS = dict(T='eval/cases/eval_cases_temporal_v1.json', H='eval/cases/eval_cases_hard_v1.json', O='eval/eval_cases.json')
FIXTURE_COMMIT = '568d8ea'
BASELINE = 'cd2dea2'
RULE_COMMIT = '542df58'
RULE_PATH = 'docs/temporal-applicability-decision.md'
V2_BASELINE = '5931674'
V2_RULE_COMMIT = '57ca9c4'
V2_RULE_PATH = 'docs/temporal-applicability-decision-v2.md'
V3_BASELINE = '6b00972'
V3_RULE_COMMIT = 'cf76dfe'
V3_RULE_PATH = 'docs/temporal-applicability-decision-v3.md'
V4_BASELINE = '0b04b51'
V4_RULE_COMMIT = '13787b6'
V4_RULE_PATH = 'docs/temporal-applicability-decision-v4.md'
PARAMETERS = dict(KB_FEEDBACK_RECALL_LIMIT='12', CHAT_REASONING_EFFORT='none', RAG_MAX_DISTANCE='0.75',
                  RAG_CONFIDENCE_HIGH='80', RAG_CONFIDENCE_MEDIUM='60', KB_CACHE_ENABLED='false',
                  KB_DEDUP_ENABLED='false', KB_TEMPORAL_AS_OF='2026-12-02', KB_EVIDENCE_PARAGRAPH_OPTIONS='true',
                  KB_EVIDENCE_DYNAMIC_BUDGET='true', KB_CONFIDENCE_V2_ENABLED='true', KB_SEMANTIC_RERANK_ENABLED='false',
                  KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true', KB_SUBJECT_BINDING_ENABLED='true')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def git(*args):
    return subprocess.check_output(['git', *args], cwd=REPO)


def dump(path, value):
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2)+'\n').encode())


def fixture(group):
    name = DATASETS[group[0]]
    frozen = git('show', (FIXTURE_COMMIT if group.startswith('T') else BASELINE)+':'+name)
    path = REPO/name
    if path.read_bytes() != frozen:
        raise ValueError('Frozen dataset changed: '+name)
    return path, load_dataset(path, REPO)


def decision_refs(version):
    return {
        1: (BASELINE,RULE_COMMIT,RULE_PATH),
        2: (V2_BASELINE,V2_RULE_COMMIT,V2_RULE_PATH),
        3: (V3_BASELINE,V3_RULE_COMMIT,V3_RULE_PATH),
        4: (V4_BASELINE,V4_RULE_COMMIT,V4_RULE_PATH),
    }[version]


def clean_head():
    status = git('status','--porcelain','--untracked-files=all').decode().splitlines()
    if status:
        raise ValueError('Worktree contains changes: '+repr(status))
    return git('rev-parse','HEAD').decode().strip()


def run_group(batch, group, *, version=1, evidence=None):
    path, data = fixture(group)
    baseline, rule_commit, rule_path = decision_refs(version)
    rule = git('show', rule_commit+':'+rule_path)
    if (REPO/rule_path).read_text(encoding='utf8').splitlines() != rule.decode().splitlines():
        raise ValueError('Preregistration changed')
    root = REPO/'work'/f'temporal-{batch}-{group}'
    output = (evidence or REPO/'eval/baselines'/f'temporal-{batch}')/group
    starting_head = clean_head() if version == 4 else git('rev-parse','HEAD').decode().strip()
    if root.exists() or output.exists():
        raise FileExistsError('Group already exists: '+group)
    with socket.socket() as test:
        test.bind(('127.0.0.1', 18095))
    root.mkdir(parents=True)
    (root/'tmp').mkdir()
    output.mkdir(parents=True)
    collection = 'eval_hard_temporal_'+uuid.uuid4().hex
    settings = dict(PARAMETERS, KB_TEMPORAL_APPLICABILITY_ENABLED=str(group.endswith('1')).lower())
    env = dict(os.environ)
    env.update(settings, KB_DATA_DIR=str(root/'data'), QDRANT_COLLECTION_NAME=collection,
               QDRANT_URL='http://127.0.0.1:6333', EVAL_PASSWORD=secrets.token_urlsafe(24),
               TEMP=str(root/'tmp'), TMP=str(root/'tmp'), PYTHONUTF8='1')
    python = sys.executable if version == 4 else str(REPO/'.venv/Scripts/python.exe')
    def run(args, **opts):
        return subprocess.run([python, '-B', *args], cwd=REPO, env=env, check=True, **opts)

    base = env['MODEL_BASE_URL']
    catalog = requests.get(base.removesuffix('/v1').rstrip('/')+'/api/tags', timeout=10)
    catalog.raise_for_status()
    names = {env['CHAT_MODEL'], env['EMBED_MODEL']}
    digests = {m['name']: m['digest'] for m in catalog.json()['models'] if m['name'] in names}
    if set(digests) != names:
        raise ValueError('Model fingerprints unavailable')
    source = [*sorted((REPO/'backend').glob('*.py')), REPO/'eval/run.py', REPO/'eval/prepare.py',
              REPO/'eval/hard_metrics.py', REPO/'eval/dataset_support.py', Path(__file__)]
    meta = dict(batch=batch, group=group, baseline=baseline, head=starting_head,
                started_at_utc=datetime.now(timezone.utc).isoformat(), preregistration_commit=rule_commit,
                preregistration_sha256=sha(rule), dataset_sha256=sha(path.read_bytes()), dataset=data['id'],
                settings=settings, temperature=0, worker_count=1, collection=collection,
                data_dir=env['KB_DATA_DIR'], model_base_url=base, local_model_digests=digests,
                source_sha256={p.relative_to(REPO).as_posix(): sha(p.read_bytes()) for p in source})
    if version >= 3:
        meta['latency_clock'] = 'perf_counter_ns'
    if version == 4:
        meta['git_status_before'] = []
    (output/'dataset.json').write_bytes(path.read_bytes())
    (output/'preregistered_rules.md').write_bytes(rule)
    dump(output/'experiment.json', meta)
    run(['eval/prepare.py', '--dataset', str(path)])
    db = root/'data/app.sqlite3'
    with (root/'server.log').open('w', encoding='utf8') as log:
        server = subprocess.Popen([python, '-B', '-m', 'uvicorn', 'main:app', '--app-dir', 'backend',
                                   '--host','127.0.0.1','--port','18095'],cwd=REPO,env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            for attempt in range(900):
                if server.poll() is not None:
                    raise RuntimeError(f'Server exited. See {root}/server.log')
                with closing(sqlite3.connect(db)) as conn:
                    states = dict(conn.execute('SELECT status,count(*) FROM documents GROUP BY status'))
                if states.get('failed'):
                    raise RuntimeError('Indexing failed')
                if states.get('ready') == 111+len(data.get('additional_documents', [])):
                    break
                if attempt % 10 == 0:
                    print(group, collection, states, flush=True)
                time.sleep(2)
            else:
                raise TimeoutError('Indexing timed out')
            for repeat in (1, 2):
                out = output/f'r{repeat}'
                with (root/f'round-{repeat}.log').open('w', encoding='utf8') as round_log:
                    run(['eval/run.py','--dataset',str(path),'--output',str(out),'--phase',f'{group}-r{repeat}',
                         '--url','http://127.0.0.1:18095','--db',str(db),
                         *(['--raw-latency'] if version >= 3 else [])],stdout=round_log,stderr=subprocess.STDOUT)
                result = json.loads((out/'results.json').read_text(encoding='utf8'))
                print(group, repeat, {k: result['metrics'].get(k) for k in ('answered','complete_answers','p95_ms','errors')}, flush=True)
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
    if version == 4:
        if clean_head() != starting_head:
            raise ValueError('Runtime HEAD changed during the group')
        meta['git_status_after'] = []
        dump(output/'experiment.json',meta)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--batch', required=True)
    parser.add_argument('--groups', nargs='+', choices=GROUPS, default=GROUPS)
    decision = parser.add_mutually_exclusive_group()
    decision.add_argument('--decision-v2', action='store_const', dest='version', const=2)
    decision.add_argument('--decision-v3', action='store_const', dest='version', const=3)
    decision.add_argument('--decision-v4', action='store_const', dest='version', const=4)
    parser.add_argument('--env-file',type=Path, default=REPO/'.env')
    parser.set_defaults(version=1)
    args = parser.parse_args()
    if not re.fullmatch(r'[\w-]+', args.batch):
        parser.error('Batch must be a directory label')
    load_dotenv(args.env_file)
    if args.version == 4 and args.groups != GROUPS:
        parser.error('v4 records both temporal arms together')
    groups = ('T0','T1') if args.version == 4 else args.groups
    evidence = REPO/'work'/f'temporal-{args.batch}' if args.version == 4 else None
    for group in groups:
        run_group(args.batch, group, version=args.version,evidence=evidence)

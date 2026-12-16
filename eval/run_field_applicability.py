"""Collect field A/B arms only after identical-index rollback checks."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import uuid
import zipfile

from dotenv import load_dotenv
import requests

from dataset_support import load_dataset
from run_temporal_applicability import PARAMETERS, REPO, clean_head, dump, git, sha
from temporal_pairing import publication

BASE = '9868ef9'
FIXTURE = 'c1957ef'
RULE_COMMIT = '06dc8f2'
RULE = 'docs/field-applicability-decision.md'
SETS = dict(F='eval/cases/eval_cases_field_v1.json', H='eval/cases/eval_cases_hard_v1.json', O='eval/eval_cases.json')


def frozen_set(group):
    path = SETS[group]
    wanted = git('show',f'{FIXTURE if group=="F" else BASE}:{path}')
    dataset = REPO/path
    if dataset.read_bytes()!=wanted:
        raise ValueError('Frozen data changed: '+path)
    return dataset,load_dataset(dataset,REPO)


def backend_environment(collection,directory,enabled,password):
    values = {k:v for k,v in os.environ.items() if not k.startswith(('KB_','RAG_','QDRANT_'))}
    values.update(PARAMETERS, KB_FIELD_BINDING_ENABLED=str(enabled).lower(), KB_DATA_DIR=str(directory),
                  QDRANT_COLLECTION_NAME=collection, QDRANT_URL='http://127.0.0.1:6333',KB_SQL_BACKEND='sqlite',
                  JWT_SECRET=secrets.token_hex(32),EVAL_PASSWORD=password,PYTHONUTF8='1')
    return values


def run_process(env,args,**options):
    return subprocess.run([sys.executable,'-B',*args],cwd=REPO,env=env,check=True,**options)


def collect(output, dataset, env, backend, ready_count, *, warm_chat=False, repeats=(1,2), on_ready=None, server_script=None):
    output.mkdir()
    database=Path(env['KB_DATA_DIR'])/'app.sqlite3'
    uri=database.resolve().as_uri()+'?mode=ro'
    port='18095'
    url='http://127.0.0.1:'+port
    started=datetime.now(timezone.utc).isoformat()
    with (output/'server.log').open('w',encoding='utf8') as logger:
        command=([sys.executable,'-B',str(server_script)] if server_script else
                 [sys.executable,'-B','-m','uvicorn','main:app','--app-dir',str(backend),
                  '--host','127.0.0.1','--port',port])
        uvicorn=subprocess.Popen(command,cwd=REPO,env=env,
                                  stdout=logger,stderr=subprocess.STDOUT)
        try:
            for _ in range(480):
                if uvicorn.poll() is not None:
                    raise RuntimeError(f'Backend did not start: {output}/server.log')
                with closing(sqlite3.connect(uri,uri=True)) as conn:
                    status=dict(conn.execute('SELECT status,count(*) FROM documents GROUP BY status'))
                if status.get('failed'):
                    raise RuntimeError(f'Corpus indexing failed: {status}')
                if status.get('ready')==ready_count:
                    try:
                        requests.get(url+'/openapi.json',timeout=2).raise_for_status()
                        break
                    except requests.RequestException:
                        pass
                time.sleep(2)
            else:
                raise RuntimeError('Index readiness timed out')
            if on_ready is not None:
                on_ready()
            for repeat in repeats:
                if warm_chat:
                    base_url = (env.get('CHAT_BASE_URL') or env['MODEL_BASE_URL']).rstrip('/')
                    api_key = env.get('CHAT_API_KEY') or env['MODEL_API_KEY']
                    warm = requests.post(f'{base_url}/chat/completions',timeout=90,
                        headers={'Authorization':f'Bearer {api_key}'},
                        json=dict(model=env['CHAT_MODEL'],temperature=0,reasoning_effort=env['CHAT_REASONING_EFFORT'],
                                  messages=[dict(role='user',content='Reply with the single word ready.')]))
                    warm.raise_for_status()
                    dump(output/f'r{repeat}-warm.json',dict(completed=datetime.now(timezone.utc).isoformat(),
                                                          model=warm.json()['model'],status=warm.status_code))
                with (output/f'r{repeat}.log').open('w',encoding='utf8') as log:
                    run_process(env,['eval/run.py','--url',url,'--dataset',str(dataset),'--db',str(database),
                                     '--phase',f'{output.name}-r{repeat}','--output',str(output/f'r{repeat}')],
                                stdout=log,stderr=subprocess.STDOUT)
                metrics=json.loads((output/f'r{repeat}/results.json').read_bytes())['metrics']
                print(output.name,repeat,{key:metrics.get(key) for key in (
                    'answered','refused','complete_answers','correct_citations','citation_count','errors')},flush=True)
        finally:
            uvicorn.terminate()
            uvicorn.wait(timeout=20)
    return started


def rollback_pairs(previous, disabled):
    differences = []
    for repeat in (1,2):
        sub=f'r{repeat}/results.json'
        left=json.loads((previous/sub).read_bytes())
        right=json.loads((disabled/sub).read_bytes())
        assert left['dataset_sha256']==right['dataset_sha256']
        for a,b in zip(left['cases'],right['cases'],strict=True):
            assert a['id']==b['id'] and a['conversation_id']!=b['conversation_id']
            phases=[(a,b)]
            if a.get('anchor'):
                phases.append((a['anchor'],b['anchor']))
            for before,after in phases:
                first,second=publication(before),publication(after)
                if first!=second or before.get('complete_answer')!=after.get('complete_answer'):
                    differences.append(dict(repeat=repeat,case=before['id'],before=first,after=second,
                                            prior_complete=before.get('complete_answer'),complete=after.get('complete_answer')))
    return differences


def experiment(batch,groups, *, warm_chat=False):
    head=clean_head()
    rule=git('show',f'{RULE_COMMIT}:{RULE}')
    assert not git('diff',RULE_COMMIT,'HEAD','--',RULE)
    root=REPO/'work'/f'field-{batch}'
    root.mkdir()
    baseline=root/'baseline'
    with zipfile.ZipFile(io.BytesIO(git('archive','--format=zip',BASE,'backend'))) as archive:
        archive.extractall(baseline)
    response=requests.get(os.environ['MODEL_BASE_URL'].removesuffix('/v1').rstrip('/')+'/api/tags',timeout=10)
    response.raise_for_status()
    model_names={os.environ['CHAT_MODEL'],os.environ['EMBED_MODEL']}
    models={r['name']:r['digest'] for r in response.json()['models'] if r['name'] in model_names}
    prior=json.loads((REPO/'eval/baselines/temporal-he001-v4-1/admission.json').read_bytes())
    recorded=json.loads((REPO/'eval/baselines/temporal-he001-v4-1/T0/experiment.json').read_bytes())
    assert prior['all_admission_gates_pass'] and models==recorded['local_model_digests'] and set(models)==model_names
    dump(root/'batch.json',dict(head=head,base=BASE,git_status=[],preregistration_commit=RULE_COMMIT,
                               preregistration_sha256=sha(rule),groups=groups,models=models,settings=PARAMETERS,
                               warm_chat_before_each_round=warm_chat))
    (root/'preregistered_rules.md').write_bytes(rule)
    for flag in (False,True):
        for group in groups:
            assert clean_head()==head
            dataset,rubric=frozen_set(group)
            collection='eval_hard_field_'+uuid.uuid4().hex
            name=group+str(int(flag))
            data_dir=root/('data-'+name)
            password=secrets.token_urlsafe(24)
            env=backend_environment(collection,data_dir,flag,password)
            ready=(0 if group=='F' else 111)+len(rubric.get('additional_documents',[]))
            run_process(env,['eval/prepare.py','--dataset',str(dataset)])
            path=root/name
            started=collect(path,dataset,env,REPO/'backend',ready,warm_chat=warm_chat)
            dump(path/'experiment.json',dict(head=head,started=started,flag=flag,collection=collection,
                                            data_dir=str(data_dir),dataset_sha256=sha(dataset.read_bytes())))
            if flag:
                continue
            previous=root/(group+'-baseline')
            base_dir=root/('data-'+group+'-baseline')
            base_dir.mkdir()
            with (closing(sqlite3.connect(data_dir/'app.sqlite3')) as original,
                  closing(sqlite3.connect(base_dir/'app.sqlite3')) as clone):
                original.backup(clone)
            base_env=backend_environment(collection,base_dir,False,password)
            base_start=collect(previous,dataset,base_env,baseline/'backend',ready,warm_chat=warm_chat)
            dump(previous/'experiment.json',dict(base=BASE,started=base_start,collection=collection,
                                                data_dir=str(base_dir),dataset_sha256=sha(dataset.read_bytes())))
            changes=rollback_pairs(previous,path)
            dump(path/'rollback.json',dict(compared=len(rubric['cases'])*2,differences=changes))
            if changes:
                raise ValueError(f'Explicit false differs from {BASE}: {path}/rollback.json')
    assert clean_head()==head


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--batch',required=True)
    p.add_argument('--groups',nargs='+',choices=tuple(SETS),default=list(SETS))
    p.add_argument('--warm-chat',action='store_true',help='Synchronously warm the chat model before each scored round')
    args=p.parse_args()
    if not re.fullmatch(r'[a-z0-9-]+',args.batch) or len(set(args.groups))!=len(args.groups):
        p.error('Invalid batch or duplicate groups')
    load_dotenv(REPO/'.env')
    experiment(args.batch,args.groups,warm_chat=args.warm_chat)

"""Fresh serial rollout requests, without feature environment overrides.

Each default round gets a new SQL database and Qdrant collection, including the
default cache policy. Explicit false is paired with 9868ef9 on the same index.
Artifacts live under ignored work/ until independently verified and archived.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import zipfile
import uuid

from dotenv import load_dotenv
import requests

from run_field_applicability import BASE, RULE_COMMIT, RULE, collect, frozen_set, run_process
from run_temporal_applicability import REPO, PARAMETERS, clean_head, dump, git, sha
from temporal_pairing import publication


def feature_switch(name):
    return name.endswith('_ENABLED') or name in {
        'KB_EVIDENCE_PARAGRAPH_OPTIONS', 'KB_EVIDENCE_DYNAMIC_BUDGET', 'KB_CACHE_GATE_ENFORCE'}


def environment(collection, directory, password, *, disabled=False):
    env = {k:v for k,v in os.environ.items() if not k.startswith(('KB_', 'RAG_', 'QDRANT_'))}
    env.update({k:v for k,v in PARAMETERS.items() if not feature_switch(k)})
    env.update(KB_DATA_DIR=str(directory), QDRANT_COLLECTION_NAME=collection,
               QDRANT_URL='http://127.0.0.1:6333', KB_SQL_BACKEND='sqlite',
               JWT_SECRET=secrets.token_hex(32), EVAL_PASSWORD=password, PYTHONUTF8='1')
    if disabled:
        env['KB_FIELD_BINDING_ENABLED'] = 'false'
    assert {k:v for k,v in env.items() if feature_switch(k)} == (
        {'KB_FIELD_BINDING_ENABLED':'false'} if disabled else {})
    return env


def signature(turn):
    return dict(**publication(turn), complete=turn.get('complete_answer'),
                citation_checks=turn.get('citation_checks',[]))


def compare(left, right):
    changes=[]
    assert left['dataset_sha256']==right['dataset_sha256']
    for a,b in zip(left['cases'],right['cases'],strict=True):
        assert a['id']==b['id'] and a['conversation_id']!=b['conversation_id']
        for before,after in [(a,b)]+([(a['anchor'],b['anchor'])] if a.get('anchor') else []):
            if signature(before)!=signature(after):
                changes.append(dict(id=before['id'],before=signature(before),after=signature(after)))
    return changes


def run_batch(batch, *, smoke=False, rollout_v2=False):
    head=clean_head()
    root=REPO/'work'/f'field-{batch}'
    root.mkdir()
    with socket.socket() as probe:
        probe.bind(('127.0.0.1',18095))
    models=requests.get(os.environ['MODEL_BASE_URL'].removesuffix('/v1').rstrip('/')+'/api/tags',timeout=10)
    models.raise_for_status()
    names={os.environ['CHAT_MODEL'],os.environ['EMBED_MODEL']}
    digests={r['name']:r['digest'] for r in models.json()['models'] if r['name'] in names}
    assert digests==json.loads((REPO/'eval/baselines/field-order-v2/batch.json').read_bytes())['models']
    baseline=root/'baseline'
    if not smoke:
        with zipfile.ZipFile(io.BytesIO(git('archive','--format=zip',BASE,'backend'))) as archive:
            archive.extractall(baseline)
    rule=git('show',f'{RULE_COMMIT}:{RULE}')
    (root/'preregistered_rules.md').write_bytes(rule)
    meta=dict(head=head,base=BASE,git_status=[],models=digests,worker_count=1,
              preregistration_commit=RULE_COMMIT,preregistration_sha256=sha(rule),
              configuration='no feature environment overrides; default cache enabled',
              started=datetime.now(timezone.utc).isoformat(),runs=[],smoke=smoke,
              source_sha256={p.relative_to(REPO).as_posix():sha(p.read_bytes())
                             for p in [*sorted((REPO/'backend').glob('*.py')),Path(__file__)]})
    dump(root/'batch.json',meta)
    if rollout_v2:
        decision_commit='9126ba08df3f74296d2fc7e70e55ff15c8a2a31c'
        decision=git('show',decision_commit+':docs/field-applicability-rollout-v2.md')
        (root/'rollout_decision.md').write_bytes(decision)
        meta.update(rollout_decision_commit=decision_commit,rollout_decision_sha256=sha(decision),rollout_v2=True)
        dump(root/'batch.json',meta)
    plans=[('default',g,r) for g in ('O',) if smoke for r in (1,)] if smoke else (
        [('default',g,r) for g in ('F','H','O') for r in (1,2)] + [('false',g,1) for g in ('F','H','O')])
    for mode,group,repeat in plans:
        assert clean_head()==head
        dataset,rubric=frozen_set(group)
        name=f'{group}-{mode}-r{repeat}'
        collection='eval_hard_field_rollout_'+uuid.uuid4().hex
        directory=root/('data-'+name)
        password=secrets.token_urlsafe(24)
        env=environment(collection,directory,password,disabled=mode=='false')
        capture=rollout_v2 and mode=='default' and group in ('H','O')
        if capture:
            target=next(c for c in rubric['cases'] if c['id']==('C01' if group=='H' else 'D01'))
            env.update(TIEBREAK_TARGET=json.dumps(dict(id=target['id'],question=target['question']),ensure_ascii=False),
                       TIEBREAK_MODEL_LOG=str(root/name/'target-model-calls.jsonl'))
        ready=(0 if group=='F' else 111)+len(rubric.get('additional_documents',[]))
        run_process(env,['eval/prepare.py','--dataset',str(dataset)])
        base_dir=root/('data-'+name+'-baseline')
        def clone_ready_index():
            base_dir.mkdir()
            with closing(sqlite3.connect(directory/'app.sqlite3')) as original, closing(sqlite3.connect(base_dir/'app.sqlite3')) as clone:
                original.backup(clone)
        output=root/name
        started=collect(output,dataset,env,REPO/'backend',ready,warm_chat=True,repeats=(1,),
                        on_ready=clone_ready_index if mode=='false' else None,
                        server_script=REPO/'eval/field_tiebreak_server.py' if capture else None)
        runtime=dict(mode=mode,group=group,repeat=repeat,path=name,head=head,started=started,
                     collection=collection,data_dir=str(directory),dataset_sha256=sha(dataset.read_bytes()),
                     feature_environment={k:v for k,v in env.items() if feature_switch(k)},
                     settings={k:v for k,v in env.items() if k.startswith(('KB_','RAG_'))},
                     cache_default=True)
        dump(output/'experiment.json',runtime)
        meta['runs'].append(runtime)
        dump(root/'batch.json',meta)
        if mode=='false':
            base_env=environment(collection,base_dir,password,disabled=True)
            prior=root/(name+'-baseline')
            base_started=collect(prior,dataset,base_env,baseline/'backend',ready,warm_chat=True,repeats=(1,))
            reference=dict(runtime,mode='baseline',path=prior.name,base=BASE,started=base_started,data_dir=str(base_dir))
            dump(prior/'experiment.json',reference)
            changes=compare(json.loads((prior/'r1/results.json').read_bytes()),json.loads((output/'r1/results.json').read_bytes()))
            dump(output/'rollback.json',dict(compared=len(rubric['cases']),differences=changes,reference=reference))
            if changes:
                raise ValueError(f'Explicit false differs from {BASE}: {output}/rollback.json')
    assert clean_head()==head
    meta['completed']=datetime.now(timezone.utc).isoformat()
    dump(root/'batch.json',meta)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    parser.add_argument('--smoke',action='store_true')
    parser.add_argument('--rollout-v2',action='store_true')
    args=parser.parse_args()
    if not all(c.islower() or c.isdigit() or c=='-' for c in args.batch):
        parser.error('Invalid batch')
    load_dotenv(REPO/'.env')
    run_batch(args.batch,smoke=args.smoke,rollout_v2=args.rollout_v2)

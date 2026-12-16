"""Fresh main and candidate requests against the same per-group SQL/index snapshots."""

from argparse import ArgumentParser
from contextlib import closing
import io
import json
import secrets
import sqlite3
import uuid
import zipfile

from dotenv import load_dotenv

from run_field_applicability import collect, frozen_set, run_process
from run_field_rollout import environment
from run_field_tiebreak import models, now
from run_temporal_applicability import REPO, clean_head, dump, git, sha

BASE='fa8e93e546bc435d99c82f42a13dc430e1fa2461'
RULE='a836930116d7d99dc8ec33b7faa3900b2e38af13'


def run(batch):
    head=clean_head()
    root=REPO/'work'/f'perf-{batch}'
    root.mkdir()
    baseline=root/'baseline'
    with zipfile.ZipFile(io.BytesIO(git('archive','--format=zip',BASE,'backend'))) as files:
        files.extractall(baseline)
    rule=git('show',RULE+':docs/perf-decision.md')
    (root/'preregistered.md').write_bytes(rule)
    expected=json.loads((REPO/'eval/baselines/field-tiebreak-20261203/batch.json').read_bytes())['models']
    assert models()==expected
    record=dict(base=BASE,head=head,preregistration=RULE,rule_sha256=sha(rule),models=expected,started=now(),pairs=[])
    dump(root/'batch.json',record)
    for group in ('O','H'):
        assert clean_head()==head and models()==expected
        dataset,rubric=frozen_set(group)
        collection='eval_hard_perf_'+uuid.uuid4().hex
        password=secrets.token_urlsafe(24)
        current_dir=root/f'data-{group}-candidate'
        baseline_dir=root/f'data-{group}-baseline'
        env=environment(collection,current_dir,password)
        base_env=environment(collection,baseline_dir,password)
        run_process(env,['eval/prepare.py','--dataset',str(dataset)])

        def clone_index():
            baseline_dir.mkdir()
            with (closing(sqlite3.connect(current_dir/'app.sqlite3')) as source,
                  closing(sqlite3.connect(baseline_dir/'app.sqlite3')) as target):
                source.backup(target)

        ready=111+len(rubric.get('additional_documents',[]))
        current=collect(root/f'{group}-candidate',dataset,env,REPO/'backend',ready,warm_chat=True,on_ready=clone_index)
        before=collect(root/f'{group}-baseline',dataset,base_env,baseline/'backend',ready,warm_chat=True)
        record['pairs'].append(dict(group=group,collection=collection,dataset_sha256=sha(dataset.read_bytes()),
            candidate=dict(started=current,data_dir=str(current_dir),path=f'{group}-candidate'),
            baseline=dict(started=before,data_dir=str(baseline_dir),path=f'{group}-baseline')))
        dump(root/'batch.json',record)
    assert clean_head()==head and models()==expected
    record['completed']=now()
    dump(root/'batch.json',record)


if __name__=='__main__':
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    args=parser.parse_args()
    assert args.batch.isascii() and args.batch.replace('-','').isalnum()
    load_dotenv(REPO/'.env')
    run(args.batch)

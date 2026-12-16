"""Plan stale-vector retirement; only --apply deletes points in a stopped-worker maintenance window."""
import argparse
from contextlib import nullcontext
import json,os
from pathlib import Path
import subprocess,sys,tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'backend'),str(ROOT/'scripts')]
import db,index_runtime,rag,vector_retirement,vector_sync
from vector_sql import readonly_sql
from soak_integrity import qdrant_self_check


def execute(*, apply=False, environment='configured'):
    guard=index_runtime.worker_lock() if apply else nullcontext()
    with guard, vector_sync.mutation_lock():
        stores=rag.vector_store().retirement_targets()
        before_integrity=qdrant_self_check()
        with readonly_sql() as connection:
            if not db.mysql_enabled():connection.execute('BEGIN')
            before=vector_retirement.probe(connection,stores)
        manifests=before.pop('manifests')
        stale_ids=set(before['backends'].get('qdrant',{}).get('stale_ids',[]))
        blocking_unindexed = [point['physical_id'] for point in before_integrity['missing']
                              if point['physical_id'] not in stale_ids]
        verification_errors=[]
        for identity,manifest in manifests.items():
            try:
                for store in stores.values():
                    vector_retirement.verify_current(store,manifest)
            except Exception as error:
                verification_errors.append(dict(document_id=identity,error=vector_sync.failure_reason(error)))
        safe=not (before['blocked_documents'] or verification_errors or blocking_unindexed
                  or before_integrity['query_errors']
                  or any(side['unscoped_ids'] for side in before['backends'].values()))
        report=dict(environment=environment,sql_backend='mysql' if db.mysql_enabled() else 'sqlite',data_dir=str(db.DATA),
            dry_run=not apply,before=before,pre_integrity=before_integrity,
            pre_unindexed_current_or_unplanned=blocking_unindexed,current_generation_verification_errors=verification_errors,
            plan_safe=safe,deleted={name:0 for name in stores},jobs=[],
            note='Pre-scan failures confined to explicitly planned stale IDs are recorded, not hidden. Every kept current point must pass read-back AND own-vector query on every backend before any deletion.')
        if apply and safe:
            for scope in before['scopes']:
                with db.connect() as connection:
                    with __import__('freshness').write_transaction(connection):
                        identity=vector_retirement.enqueue(connection,**scope,backends=stores)
                result=vector_retirement.run_job(identity,stores)
                report['jobs'].append(result)
                for name,count in result['deleted'].items():report['deleted'][name]+=count
            with readonly_sql() as connection:
                if not db.mysql_enabled():connection.execute('BEGIN')
                after=vector_retirement.probe(connection,stores)
            after.pop('manifests')
            report['after']=after
            report['post_integrity']=qdrant_self_check()
            report['counts_match_plan']=all(report['deleted'][name]==side['stale_points'] for name,side in before['backends'].items())
            report['ok']=all(job['ok'] for job in report['jobs']) and report['post_integrity']['ok'] and report['counts_match_plan'] and not any(side['stale_points'] for side in after['backends'].values())
        else:
            report['post_integrity']=qdrant_self_check()
            report['ok']=safe
        return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true',help='Delete stale points; requires the configured worker to be stopped')
    parser.add_argument('--environment',default='configured',help='Report label, never changes the connection')
    parser.add_argument('--environments',type=Path,help='JSON list of {name,env}; isolated subprocess per configured environment')
    parser.add_argument('--report',type=Path)
    args=parser.parse_args(argv)
    try:
        if args.environments:
            environments=[]
            for spec in json.loads(args.environments.read_text(encoding='utf-8-sig')):
                with tempfile.TemporaryDirectory(prefix='vector-retire-report-') as directory:
                    path=Path(directory)/'report.json'
                    command=[sys.executable,str(Path(__file__).resolve()),'--environment',spec['name'],'--report',str(path)]
                    if args.apply:command.append('--apply')
                    subprocess.run(command,env={**os.environ,**spec['env'],'PYTHONUTF8':'1'},capture_output=True,text=True,encoding='utf8',check=False)
                    if not path.exists():raise ValueError('environment_probe_failed: '+spec['name'])
                    environments.extend(json.loads(path.read_text(encoding='utf8'))['environments'])
            output=dict(dry_run=not args.apply,environments=environments,ok=all(row['ok'] for row in environments))
        else:
            row=execute(apply=args.apply,environment=args.environment)
            output=dict(dry_run=not args.apply,environments=[row],ok=row['ok'])
    except Exception as error:
        output=dict(ok=False,dry_run=not args.apply,environments=[dict(environment=args.environment,ok=False,error=vector_sync.failure_reason(error))])
    if args.report:
        args.report.parent.mkdir(parents=True,exist_ok=True)
        args.report.write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
    print(json.dumps(output,ensure_ascii=False))
    return 0 if output['ok'] else 1


if __name__=='__main__':raise SystemExit(main())

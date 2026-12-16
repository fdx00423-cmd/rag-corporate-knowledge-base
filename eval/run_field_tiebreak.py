"""Run the preregistered H/O alternating tiebreak, with fresh isolation per round."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from dotenv import load_dotenv
import requests

from run_field_applicability import backend_environment, frozen_set, run_process
from run_temporal_applicability import REPO, PARAMETERS, clean_head, dump, git, sha

RULE='docs/field-rollout-tiebreak-decision.md'
RULE_COMMIT='f6901a13c9de9b7b0073133e0328d382dfcd3fae'
PLANS=[f'{g}-{mode}{r}' for g in ('H','O') for r in (1,2,3) for mode in ('on','off')]

SNAPSHOT=r'''
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new()
$taskCpu=Get-CimInstance Win32_Processor
$taskMemory=Get-CimInstance Win32_OperatingSystem
$taskProcesses=Get-CimInstance Win32_Process
[ordered]@{
  captured_at=(Get-Date -Format o)
  cpu_load_percent=@($taskCpu | Select-Object -ExpandProperty LoadPercentage)
  free_memory_kb=$taskMemory.FreePhysicalMemory
  total_memory_kb=$taskMemory.TotalVisibleMemorySize
  processes=@($taskProcesses | Where-Object {$_.Name -match 'python|ollama|uvicorn'} | Select-Object ProcessId,ParentProcessId,Name,CommandLine)
  model_connections=@(Get-NetTCPConnection -State Established -RemotePort 11434 -ErrorAction SilentlyContinue | Select-Object LocalPort,RemotePort,OwningProcess)
  active_compute=@(Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine | Where-Object {$_.Name -match 'engtype_Compute' -and $_.UtilizationPercentage -gt 0} | Select-Object Name,UtilizationPercentage)
} | ConvertTo-Json -Depth 5 -Compress
'''


def now():
    return datetime.now(timezone.utc).isoformat()


def snapshot():
    result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',SNAPSHOT],
                          cwd=REPO,capture_output=True,encoding='utf8',timeout=30,check=True)
    return json.loads(result.stdout.lstrip('\ufeff'))


def models():
    response=requests.get(os.environ['MODEL_BASE_URL'].removesuffix('/v1').rstrip('/')+'/api/tags',timeout=10)
    response.raise_for_status()
    names={os.environ['CHAT_MODEL'],os.environ['EMBED_MODEL']}
    return {r['name']:r['digest'] for r in response.json()['models'] if r['name'] in names}


def external_work(samples, own_pid):
    """Report unrecognized Python work/model clients, retaining raw snapshots."""
    findings=[]
    for sample in samples:
        processes=sample.get('processes',[])
        own={own_pid}
        master=next((p for p in processes if p['ProcessId']==own_pid),None)
        if master:
            own.update(p['ProcessId'] for p in processes if p.get('CommandLine')==master.get('CommandLine'))
        for _ in range(len(processes)+1):
            own.update(p['ProcessId'] for p in processes if p['ParentProcessId'] in own)
        for process in processes:
            command=process.get('CommandLine') or ''
            if 'python' not in process['Name'].lower() or process['ProcessId'] in own:
                continue
            if any(script in command for script in ('vector_soak.py watch --resident','soak_driver.py --config','vector_health.py')):
                continue
            findings.append(dict(captured_at=sample['captured_at'],kind='external_python',process=process))
        for connection in sample.get('model_connections',[]):
            if connection['OwningProcess'] not in own:
                findings.append(dict(captured_at=sample['captured_at'],kind='external_model_client',connection=connection))
        model_pids={p['ProcessId'] for p in processes if 'ollama' in p['Name'].lower()}
        for engine in sample.get('active_compute',[]):
            match=re.search(r'pid_(\d+)_',engine['Name'])
            if match and int(match[1]) not in model_pids:
                findings.append(dict(captured_at=sample['captured_at'],kind='external_gpu_compute',engine=engine))
    return findings


def collect_round(folder,dataset,env,ready):
    folder.mkdir()
    database=Path(env['KB_DATA_DIR'])/'app.sqlite3'
    uri=database.resolve().as_uri()+'?mode=ro'
    url='http://127.0.0.1:18095'
    started=now()
    with (folder/'server.log').open('w',encoding='utf8') as log:
        server=subprocess.Popen([sys.executable,'-B','eval/field_tiebreak_server.py'],cwd=REPO,env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            for _ in range(480):
                if server.poll() is not None:
                    raise RuntimeError('Backend exited: '+str(folder/'server.log'))
                with closing(sqlite3.connect(uri,uri=True)) as sql:
                    status=dict(sql.execute('SELECT status,count(*) FROM documents GROUP BY status'))
                if status.get('failed'):
                    raise RuntimeError('Index failure: '+str(status))
                if status.get('ready')==ready:
                    try:
                        requests.get(url+'/openapi.json',timeout=2).raise_for_status()
                        break
                    except requests.RequestException:
                        pass
                time.sleep(2)
            else:
                raise TimeoutError('Index readiness timed out')
            base=(env.get('CHAT_BASE_URL') or env['MODEL_BASE_URL']).rstrip('/')
            response=requests.post(base+'/chat/completions',timeout=90,
                headers={'Authorization':'Bearer '+(env.get('CHAT_API_KEY') or env['MODEL_API_KEY'])},
                json=dict(model=env['CHAT_MODEL'],temperature=0,reasoning_effort=env['CHAT_REASONING_EFFORT'],
                          messages=[dict(role='user',content='Reply with the single word ready.')]))
            response.raise_for_status()
            dump(folder/'warm.json',dict(completed=now(),model=response.json()['model'],status=response.status_code))
            with (folder/'round.log').open('w',encoding='utf8') as output:
                run_process(env,['eval/run.py','--url',url,'--dataset',str(dataset),'--db',str(database),
                                 '--phase',folder.name,'--output',str(folder/'results'),'--raw-latency'],stdout=output,stderr=subprocess.STDOUT)
        finally:
            server.terminate()
            server.wait(timeout=20)
    return started


def run(batch):
    head=clean_head()
    assert git('diff','ad36029','HEAD','--','backend','.env.example')==b''
    rule=git('show',RULE_COMMIT+':'+RULE)
    assert git('diff',RULE_COMMIT,'HEAD','--',RULE)==b''
    root=REPO/'work'/f'field-{batch}'
    root.mkdir()
    (root/'preregistered_rules.md').write_bytes(rule)
    with socket.socket() as probe:
        probe.bind(('127.0.0.1',18095))
    expected=json.loads((REPO/'eval/baselines/field-order-v2/batch.json').read_bytes())['models']
    before=snapshot()
    assert models()==expected
    initial_external=external_work([before],os.getpid())
    if initial_external:
        dump(root/'blocked-preflight.json',dict(snapshot=before,external=initial_external))
        raise RuntimeError('Other runtime work present before starting')
    meta=dict(head=head,baseline='ad36029c4f24449a0c372130cc72c2dbdcd0638d',git_status=[],
        preregistration_commit=RULE_COMMIT,preregistration_sha256=sha(rule),plans=PLANS,models=expected,
        parameters=PARAMETERS,worker_count=1,temperature=0,own_pid=os.getpid(),started=now(),attempts=[],
        preflight=before,source_sha256={p.relative_to(REPO).as_posix():sha(p.read_bytes()) for p in
        [*sorted((REPO/'backend').glob('*.py')),REPO/'eval/field_tiebreak_server.py',Path(__file__)]})
    dump(root/'batch.json',meta)
    for index,name in enumerate(PLANS,1):
        group=name[0]
        enabled='-on' in name
        dataset,rubric=frozen_set(group)
        previous=[json.loads((REPO/'eval/baselines/field-order-v2'/f'{group}{int(enabled)}'/f'r{r}/results.json').read_bytes())['metrics']['p95_ms'] for r in (1,2)]
        anomaly_ms=max(10000,max(previous)*3)
        for attempt in (1,2):
            assert clean_head()==head
            folder=root/(name if attempt==1 else name+'-retry')
            collection='eval_hard_field_tiebreak_'+uuid.uuid4().hex
            directory=root/('data-'+folder.name)
            env=backend_environment(collection,directory,enabled,secrets.token_urlsafe(24))
            target=next(c for c in rubric['cases'] if c['id']==('C01' if group=='H' else 'D01'))
            env.update(TIEBREAK_TARGET=json.dumps(dict(id=target['id'],question=target['question']),ensure_ascii=False),
                       TIEBREAK_MODEL_LOG=str(folder/'target-model-calls.jsonl'))
            state=dict(name=name,sequence=index,attempt=attempt,path=folder.name,head=head,group=group,enabled=enabled,
                       started=now(),collection=collection,data_dir=str(directory),dataset_sha256=sha(dataset.read_bytes()),
                       settings=dict(PARAMETERS,KB_FIELD_BINDING_ENABLED=str(enabled).lower()),latency_anomaly_threshold_ms=anomaly_ms,
                       models_before=models(),environment_before=snapshot())
            samples=[]
            stop=threading.Event()
            def monitor():
                while not stop.is_set():
                    try:
                        samples.append(snapshot())
                    except Exception as error:
                        samples.append(dict(captured_at=now(),monitor_error=type(error).__name__+': '+str(error)))
                    stop.wait(10)
            observer=threading.Thread(target=monitor,daemon=True)
            observer.start()
            error=None
            try:
                run_process(env,['eval/prepare.py','--dataset',str(dataset)])
                state['request_started']=collect_round(folder,dataset,env,111+len(rubric.get('additional_documents',[])))
            except Exception as exc:
                error=type(exc).__name__+': '+str(exc)
                state['error']=error
                folder.mkdir(exist_ok=True)
            finally:
                stop.set()
                observer.join(timeout=35)
            state.update(completed=now(),models_after=models(),environment_after=snapshot(),environment_samples=samples)
            others=external_work([state['environment_before'],*samples,state['environment_after']],os.getpid())
            state['external_work']=others
            invalid=[]
            if state['models_before']!=expected or state['models_after']!=expected:
                invalid.append('model fingerprint differs from frozen digests')
            result=folder/'results/results.json'
            if result.exists():
                state['metrics']=json.loads(result.read_bytes())['metrics']
                if others and state['metrics']['p95_ms']>anomaly_ms:
                    invalid.append('external work plus preregistered latency anomaly')
            if error and others:
                invalid.append('external work plus incomplete round')
            state.update(environment_invalid=invalid,valid=not invalid and not error)
            dump(folder/'experiment.json',state)
            meta['attempts'].append(state)
            dump(root/'batch.json',meta)
            print(name,'attempt',attempt,'valid',state['valid'],'metrics',state.get('metrics'),flush=True)
            assert clean_head()==head
            if state['valid']:
                break
            if error and not invalid:
                raise RuntimeError('Collector error; preserve artifacts, do not silently repeat: '+error)
            if attempt==2:
                print('No valid round after the single permitted retry:',name,flush=True)
    meta['completed']=now()
    dump(root/'batch.json',meta)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    args=parser.parse_args()
    if not args.batch or not all(c.islower() or c.isdigit() or c=='-' for c in args.batch):
        parser.error('Invalid batch name')
    load_dotenv(REPO/'.env')
    run(args.batch)

"""Prepare resident collection/driver, then create a new epoch after all gates pass."""
import argparse
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import time

import switch_vector_read as service
import vector_health as health
import vector_soak as soak
import soak_driver as driver
import soak_rss

ROOT = health.ROOT
CONFIG = ROOT/'deploy/soak-resident.json'
EVIDENCE = ROOT/'deploy/soak-rss-v2-evidence'


def power_evidence():
    result = service._ps("@{hibernate_enabled=[int](Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Power').HibernateEnabled}|ConvertTo-Json")
    fields = {}
    for group, key in [('SUB_SLEEP','STANDBYIDLE'),('SUB_SLEEP','HIBERNATEIDLE'),('SUB_BUTTONS','LIDACTION')]:
        response = subprocess.run(['powercfg','/qh','SCHEME_CURRENT',group,key], capture_output=True, check=True)
        indexes = re.findall(rb'0x([0-9a-fA-F]{8})', response.stdout)
        if len(indexes)<2:
            raise ValueError('power_policy_indexes_missing: '+key)
        fields[key] = dict(ac=int(indexes[-2],16), dc=int(indexes[-1],16))
    settings_path = Path.home()/'AppData/Roaming/Docker/settings-store.json'
    settings = json.loads(settings_path.read_text(encoding='utf-8-sig'))
    result.update(checked_at=driver.now(), indexes=fields, docker_use_resource_saver=settings.get('UseResourceSaver'),
                  docker_settings_path=str(settings_path))
    result['ok'] = result['hibernate_enabled']==0 and all(row['ac']==0 for row in fields.values()) and settings.get('UseResourceSaver') is False
    result['evidence'] = '电源策略已生效' if result['ok'] else '电源策略前提未满足'
    return result


def task_evidence():
    state_path = CONFIG.with_suffix('.status.json')
    state = json.loads(state_path.read_text(encoding='utf8'))
    age = (datetime.now(timezone.utc)-datetime.fromisoformat(state['checked_at'].replace('Z','+00:00'))).total_seconds()
    registered = service._ps("Get-ScheduledTask -TaskName KnowledgeVectorSoak | ForEach-Object {@{state=$_.State.ToString(); execution_time_limit=$_.Settings.ExecutionTimeLimit;restart_count=$_.Settings.RestartCount}}|ConvertTo-Json")
    return dict(ok=0<=age<20 and registered['state']=='Running', heartbeat=state, age_seconds=age, task=registered)


def prepare():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    if CONFIG.exists():
        old=json.loads(CONFIG.read_text(encoding='utf8'))
        old_directory=Path(old['directory'])
        if not (old_directory/'STOP').exists() or not (old_directory/'INVALIDATED.json').exists():
            raise ValueError('previous_epoch_must_be_stopped_and_invalidated_before_prepare')
        archive=old_directory/'resident-config.json'
        if not archive.exists():
            soak.write_json(archive,old)
    power = power_evidence()
    soak.write_json(EVIDENCE/'power-policy.json',power)
    if not power['ok']:
        raise ValueError('power_policy_not_ready')
    with health.readonly_sql() as sql:
        source = dict(sql.execute("""SELECT id,kb_id FROM documents WHERE status='ready' AND source_indexed=1
            AND filename='IT 服务台支持指南.txt' ORDER BY id LIMIT 1""").fetchone())
    directory = ROOT/'deploy/vector-soak'/(datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d-%H%M%S')+'-resident-v2')
    configuration = dict(directory=str(directory),base_url='http://127.0.0.1:8000',username='admin',kb_id=source['kb_id'],
        write_document_id=source['id'],qa_interval_seconds=600,qdrant_container='kb-backfill-qdrant-20261126',rules_version='v2')
    cases=json.loads((ROOT/'scripts/backend_comparison_cases.json').read_text(encoding='utf8'))
    configuration['questions']=[row for row in cases if row['category'] in {'fact','cross_document'}]
    soak.write_json(CONFIG, configuration)
    subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',str(ROOT/'deploy/install-vector-soak.ps1'),'-Config',str(CONFIG)],check=True)
    return dict(ok=True,configuration=str(CONFIG),directory=str(directory),power=power,status='prepared_not_started')


def preflight():
    configuration=json.loads(CONFIG.read_text(encoding='utf8'))
    power=power_evidence()
    if not power['ok'] or not task_evidence()['ok']:
        raise ValueError('power_or_resident_not_ready')
    service.switch('qdrant')
    questions=driver.preflight(configuration)
    directory=EVIDENCE/'driver-preflight'
    directory.mkdir(exist_ok=True)
    qa=driver.call(directory,configuration,'qa',questions[0])
    write=driver.call(directory,configuration,'rebuild',slot=0)
    if not qa['success'] or not write['success']:
        raise ValueError('preflight_qa_or_write_failed')
    warm_directory=Path(configuration['directory']+'-warmup')
    if warm_directory.exists():
        raise ValueError('warmup_directory_exists; never replace warmup evidence')
    warm_directory.mkdir()
    answers=[driver.call(warm_directory,configuration,'qa',question) for question in questions[:5]]
    if any(row['success'] is not True for row in answers):
        raise ValueError('five_warmup_answers_not_successful')
    server=json.loads(service.STATE.read_text(encoding='utf8'))['server']
    samples=[]
    for index in range(3):
        if index:
            time.sleep(60)
        process=service.process_info(server['pid'])
        if not process or process['started']!=server['started']:
            raise ValueError('warmup_backend_process_changed')
        sample=dict(captured_at=driver.now(),rss_bytes=process['rss_bytes'],pid=server['pid'],process_started=server['started'])
        samples.append(sample)
        driver.append(warm_directory/'rss-samples.jsonl',sample)
    warmup=dict(rules_version='v2',questions=answers,samples=samples,baseline_rss_bytes=median(row['rss_bytes'] for row in samples),
        reason=soak_rss.BASELINE_REASON,warmup_evidence_directory=str(warm_directory),warmup_counts_excluded_from_epoch=True)
    soak_rss.validate_warmup(warmup,server)
    soak.write_json(warm_directory/'warmup.json',warmup)
    result=dict(ok=qa['success'] and write['success'],checked_at=driver.now(),qa=qa,write=write,
                power=power,resident=task_evidence(),counts=service.inventory(),warmup_manifest=str(warm_directory/'warmup.json'))
    soak.write_json(EVIDENCE/'preflight.json',result)
    if not result['ok']:
        raise ValueError('driver_preflight_failed; inspect preflight.json')
    return result


def start():
    preflight_result=json.loads((EVIDENCE/'preflight.json').read_text(encoding='utf8'))
    if not preflight_result['ok']:
        raise ValueError('driver_preflight_not_ready')
    power,task=power_evidence(),task_evidence()
    if not power['ok'] or not task['ok']:
        raise ValueError('power_or_resident_not_ready')
    configuration=json.loads(CONFIG.read_text(encoding='utf8'))
    directory=Path(configuration['directory'])
    if directory.exists():
        raise ValueError('epoch_directory_already_exists; never overwrite')
    warmup=json.loads(Path(preflight_result['warmup_manifest']).read_text(encoding='utf8'))
    server=json.loads(service.STATE.read_text(encoding='utf8'))['server']
    soak_rss.validate_warmup(warmup,server)
    # Preserve the warmed process. Restarting here would invalidate the RSS anchor.
    with driver.httpx.Client(base_url=configuration['base_url'],timeout=5,trust_env=False) as client:
        response=client.get('/healthz')
        response.raise_for_status()
    baseline=soak.capture(directory,configuration['qdrant_container'],prerequisites=dict(
        power=power,resident=task,driver_preflight=str(EVIDENCE/'preflight.json')),
        warmup=warmup,epoch_started_at=driver.now())
    soak.write_json(directory.parent/'active.json',dict(directory=str(directory),data_dir=str(health.db.DATA.resolve())))
    (directory/'START').write_text(driver.now()+'\n',encoding='utf8')
    deadline=time.monotonic()+90
    while time.monotonic()<deadline:
        latest=json.loads((directory/'latest.json').read_text(encoding='utf8'))
        if latest.get('status') in {'failed','observation_error'}:
            raise ValueError('new_epoch_failed; original evidence retained')
        if latest.get('samples',0)>=1 and driver.driver_report(directory)['calls']>=1:
            patrol=health.sampling_freshness(directory)
            traffic=driver.driver_report(directory)
            if not patrol['ok'] or not traffic['ok']:
                raise ValueError('first_sample_or_driver_red')
            return dict(ok=True,status='observing; not passed',directory=str(directory),started_at=baseline['started_at'],
                earliest_review_at=baseline['earliest_review_at'],power_policy_evidence=baseline['power_policy_evidence'],
                sampler=patrol,driver=traffic,resident=task_evidence())
        time.sleep(1)
    raise TimeoutError('new_epoch_first_sample_or_driver_timeout')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['prepare','preflight','start'])
    args=parser.parse_args()
    try:
        result={'prepare':prepare,'preflight':preflight,'start':start}[args.mode]()
    except Exception as error:
        print(json.dumps(dict(ok=False,error=type(error).__name__+': '+str(error)),ensure_ascii=False))
        raise SystemExit(1)
    print(json.dumps(result,ensure_ascii=False))

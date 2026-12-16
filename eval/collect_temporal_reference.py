"""Compare cd2dea2 against closed arms using the same corpus and vector index."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import io
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time
import zipfile

from dotenv import load_dotenv
from pwdlib import PasswordHash
import requests

from analyze_temporal_applicability import compare, published, read, verify_request
from run_temporal_applicability import BASELINE, V2_BASELINE, PARAMETERS, REPO, dump, fixture, git, sha
from temporal_pairing import publication


def source_bytes(db):
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro', uri=True)) as conn:
        rows = conn.execute('SELECT filename, content FROM documents').fetchall()
    assert len(dict(rows)) == len(rows)
    return dict(rows)


def stage_original(root, temporal_fixture, revision):
    with zipfile.ZipFile(io.BytesIO(git('archive', '--format=zip', revision, 'backend'))) as archive:
        archive.extractall(root)
    (root/'eval').mkdir()
    for name in ('run.py','prepare.py','dataset_support.py','judgement.py','hard_metrics.py'):
        data = git('show',f'{revision}:eval/{name}')
        if revision == BASELINE and temporal_fixture and name == 'dataset_support.py':
            original_rule = b"if len(raw) < 30 * 1024 or '"
            assert data.count(original_rule) == 1
            data = data.replace(original_rule,b"if (hard and len(raw) < 30 * 1024) or '")
        (root/'eval'/name).write_bytes(data)


def matches_on_identical_index(batch, arm, *, decision_v2=False, evidence=None, env_file=None,
                               revision=None, repeat_override=None, ref_label=None):
    """Isolate backend differences by using the already indexed closing-arm fixture."""
    dataset, rubric = fixture(arm)
    directory = evidence or REPO/'eval/baselines'/f'temporal-{batch}'
    arm_directory = directory/arm
    run_meta = read(arm_directory/'experiment.json')
    revision = revision or (V2_BASELINE if decision_v2 else BASELINE)
    ref_label = ref_label or f'{revision}-identical-index'
    repeats = repeat_override or ((1,2) if decision_v2 else (1,))
    root = REPO/'work'/f'{ref_label}-{batch}-{arm}'
    output = directory/ref_label/arm
    root.mkdir()
    output.mkdir(parents=True)
    stage_original(root,arm=='T0',revision)
    staged_sources = root/'backend/example_documents'
    for document in rubric.get('additional_documents', []):
        relative = Path('backend/example_documents')/document['path']
        blob = (REPO/relative).read_bytes()
        assert sha(blob) == document['source_sha256']
        path = root/relative
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(blob)
    (root/'data').mkdir()
    db = root/'data/app.sqlite3'
    fixture_db = Path(run_meta['data_dir'])/'app.sqlite3'
    password = secrets.token_urlsafe(24)
    with (closing(sqlite3.connect(fixture_db.resolve().as_uri()+'?mode=ro', uri=True)) as original,
          closing(sqlite3.connect(db)) as clone):
        original.backup(clone)
        with clone:
            assert clone.execute("SELECT count(*) FROM documents WHERE status='ready'").fetchone()[0] == (
                111 + len(rubric.get('additional_documents', [])))
            changed = clone.execute("UPDATE users SET password_hash=? WHERE username GLOB 'eval_*'",
                                    (PasswordHash.recommended().hash(password),))
            assert changed.rowcount == 6
    source_blobs = source_bytes(db)
    assert source_blobs == source_bytes(fixture_db)
    paths = {path.name:path for path in staged_sources.rglob('*') if path.is_file()}
    for name, blob in source_blobs.items():
        path = paths[name]
        original = path.read_bytes()
        assert original.replace(b'\r\n',b'\n') == blob.replace(b'\r\n',b'\n'), name
        if original != blob:
            path.write_bytes(blob)
    load_dotenv(env_file or REPO/'.env')
    env = dict(os.environ)
    env.pop('KB_TEMPORAL_APPLICABILITY_ENABLED',None)
    env.update(PARAMETERS, KB_DATA_DIR=str(root/'data'), QDRANT_COLLECTION_NAME=run_meta['collection'],
               QDRANT_URL='http://127.0.0.1:6333', EVAL_PASSWORD=password, PYTHONUTF8='1')
    if decision_v2:
        env['KB_TEMPORAL_APPLICABILITY_ENABLED'] = 'false'
        endpoint = env['MODEL_BASE_URL'].removesuffix('/v1').rstrip('/')
        catalog = requests.get(endpoint+'/api/tags',timeout=10)
        catalog.raise_for_status()
        models = {m['name']:m['digest'] for m in catalog.json()['models']
                  if m['name'] in {env['CHAT_MODEL'],env['EMBED_MODEL']}}
        assert models and models == run_meta['local_model_digests']
    with (root/'server.log').open('w',encoding='utf8') as log:
        start = datetime.now(timezone.utc)
        server = subprocess.Popen([sys.executable,'-B','-m','uvicorn','main:app','--app-dir','backend',
                                   '--host','127.0.0.1','--port','18096'],cwd=root,env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            for _ in range(30):
                if server.poll() is not None:
                    raise RuntimeError(f'Original server exited. See {root}/server.log')
                try:
                    requests.get('http://127.0.0.1:18096/openapi.json',timeout=2).raise_for_status()
                    break
                except requests.RequestException:
                    time.sleep(1)
            else:
                raise TimeoutError('Original server failed to become ready')
            for repeat in repeats:
                subprocess.run([sys.executable,'-B','eval/run.py','--url','http://127.0.0.1:18096','--dataset',str(dataset),
                                '--db',str(db),'--output',str(output/f'r{repeat}'),'--phase',f'{ref_label}-{arm}-r{repeat}'],
                               cwd=root,env=env,check=True)
        finally:
            server.terminate()
            server.wait(timeout=20)
    if decision_v2:
        record_v2_comparison(output, arm_directory, db, start, run_meta, repeats, revision, len(source_blobs))
        return
    reference = read(output/'r1/results.json')
    current = read(arm_directory/'r1/results.json')
    assert reference['dataset_sha256'] == current['dataset_sha256'] == run_meta['dataset_sha256']
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        for row in reference['cases']:
            verify_request(output/'r1',conn,row,start,False)
            if row.get('anchor'):
                verify_request(output/'r1',conn,row['anchor'],start,False)
    for previous, now in zip(reference['cases'],current['cases'],strict=True):
        assert previous['id'] == now['id'] and previous['conversation_id'] != now['conversation_id']
    differences = compare(f'cd2dea2-identical-index->{arm}-r1',reference,current)
    anchors = [previous['id'] for previous, now in zip(reference['cases'],current['cases'],strict=True)
               if previous.get('anchor') and published_anchor(previous['anchor']) != published_anchor(now['anchor'])]
    dump(output/'comparison.json',dict(
        baseline=git('rev-parse',BASELINE).decode().strip(), source_arm=arm, collection=run_meta['collection'],
        dataset_sha256=run_meta['dataset_sha256'], source_count=len(source_blobs), local_model_digests=run_meta['local_model_digests'],
        scored_cases=len(reference['cases']), started=start.isoformat(),
        published_identical=not any(row['published_changed'] for row in differences) and not anchors,
        anchor_publication_differences=anchors, all_shared_fields_identical=not differences and not anchors,
        differences=differences,
    ))


def published_anchor(anchor):
    return published({**anchor,'citation_checks':anchor['answer'].get('citations',[])})


def record_v2_comparison(output, arm_directory, db, start, meta, repeats, revision, source_count):
    results = []
    seen = set()
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        for repeat in repeats:
            folder = output/f'r{repeat}'
            ref = read(folder/'results.json')
            current = read(arm_directory/f'r{repeat}/results.json')
            assert ref['dataset_sha256'] == current['dataset_sha256'] == meta['dataset_sha256']
            assert ref['metrics']['errors'] == ref['metrics']['pending'] == 0
            differences = []
            for a,b in zip(ref['cases'],current['cases'],strict=True):
                assert a['id'] == b['id'] and a['question'] == b['question']
                assert a['conversation_id'] not in seen and a['conversation_id'] != b['conversation_id']
                seen.add(a['conversation_id'])
                assert bool(a.get('anchor')) == bool(b.get('anchor'))
                turns = [(a,b)]
                if a.get('anchor'):
                    turns.append((a['anchor'],b['anchor']))
                for before,after in turns:
                    verify_request(folder,conn,before,start,False)
                    left,right = publication(before),publication(after)
                    if left != right:
                        differences.append(dict(id=before['id'], before=left, after=right))
            results.append(dict(repeat=repeat,scored_cases=len(ref['cases']),published_differences=differences))
    dump(output/'comparison.json',dict(
        baseline=git('rev-parse',revision).decode().strip(), collection=meta['collection'],
        dataset_sha256=meta['dataset_sha256'], local_model_digests=meta['local_model_digests'],
        source_count=source_count, started=start.isoformat(), explicit_flag='false', rounds=results,
    ))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',required=True)
    parser.add_argument('--identical-index',nargs='+',choices=('T0','H0','O0'),default=('T0','H0','O0'))
    parser.add_argument('--decision-v2','--decision-v3',dest='paired',action='store_true')
    args = parser.parse_args()
    for arm in args.identical_index:
        matches_on_identical_index(args.batch,arm,decision_v2=args.paired)

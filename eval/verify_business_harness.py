"""Reproducible local-only fresh HTTP self-proof; never uses business data.

--phase mini|demo|reference|compare. Each collection/output/data directory is new.
The original runner is a separate reference, not a replay of business-run SSE.
"""
import argparse
import csv
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

from dotenv import dotenv_values
import requests

from dataset_support import document_id
from run_business import REPO, NOTICE, corpus_inventory, dump, git_output, model_fingerprint, report, sha


def environment():
    values = {**dotenv_values(REPO / '.env'), **os.environ}
    env = {k: v for k, v in values.items() if v is not None and not k.startswith(('KB_', 'RAG_', 'QDRANT_', 'GIT_CONFIG_'))}
    # Match the existing rollout's non-feature parameters; all capability switches
    # and the cache policy use product defaults, identically in both runners.
    env.update(QDRANT_URL='http://127.0.0.1:16333', KB_SQL_BACKEND='sqlite',
               PYTHONUTF8='1', PYTHON_DOTENV_DISABLED='1', CHAT_REASONING_EFFORT='none',
               RAG_MAX_DISTANCE='0.75', RAG_CONFIDENCE_HIGH='80', RAG_CONFIDENCE_MEDIUM='60',
               KB_FEEDBACK_RECALL_LIMIT='12', KB_TEMPORAL_AS_OF='2026-12-02',
               EVAL_PASSWORD=secrets.token_urlsafe(24), JWT_SECRET=secrets.token_hex(32))
    # This self-proof must never send document text to external providers.
    from urllib.parse import urlsplit
    for kind in ('MODEL', 'CHAT', 'EMBED'):
        value = env.get(kind + '_BASE_URL')
        if value and urlsplit(value).hostname not in {'127.0.0.1', 'localhost', '::1'}:
            raise ValueError('Self-proof only permits loopback model services')
    return env


def execute(command, env, log):
    with log.open('w', encoding='utf-8') as stream:
        subprocess.run([sys.executable, '-B', *command], cwd=REPO, env=env, stdout=stream,
                       stderr=subprocess.STDOUT, check=True)


def mini(root, work, env):
    fixture = REPO / 'eval/fixtures/business-mini'
    execute(['eval/run_business.py', '--corpus', str(fixture / 'corpus'), '--cases', str(fixture / 'cases.json'),
             '--output', str(root / 'mini'), '--db', str(work / 'mini-data/app.sqlite3'),
             '--url', 'http://127.0.0.1:18120'], env, root / 'mini.log')
    changed = work / 'mini-changed-corpus'
    shutil.copytree(fixture / 'corpus', changed)
    with (changed / '会议申请.md').open('ab') as stream:
        stream.write('\n新增一行虚构归档说明。\n'.encode())
    data = json.loads((fixture / 'cases.json').read_bytes())
    data['corpus_sha256'] = corpus_inventory(changed)[0]
    changed_cases = work / 'mini-changed-cases.json'
    dump(changed_cases, data)
    execute(['eval/run_business.py', '--corpus', str(changed), '--cases', str(changed_cases),
             '--output', str(root / 'mini-changed'), '--db', str(work / 'mini-changed-data/app.sqlite3'),
             '--url', 'http://127.0.0.1:18120'], env, root / 'mini-changed.log')
    first = json.loads((root / 'mini/manifest.json').read_bytes())
    second = json.loads((root / 'mini-changed/manifest.json').read_bytes())
    result = json.loads((root / 'mini/results.json').read_bytes())
    gold = next(g for g in result['groups'] if g['group'] == 'gold' and g['category'] == 'overall')
    no_gold = next(g for g in result['groups'] if g['group'] == 'no_gold' and g['category'] == 'overall')
    assert gold['citation_accuracy'] is not None
    assert not any(k in no_gold for k in ('citation_accuracy', 'recall_at_5', 'correct_citations'))
    assert first['corpus_sha256'] != second['corpus_sha256']
    assert first['collection'] != second['collection']
    dump(root / 'mini-validation.json', dict(notice=NOTICE, passed=True,
        first_corpus_sha256=first['corpus_sha256'], changed_corpus_sha256=second['corpus_sha256'],
        first_cases_sha256=first['cases_sha256'], changed_cases_sha256=second['cases_sha256'],
        gold=gold, no_gold=no_gold, distinct_collections=True))


def demo(root, work, env):
    corpus = work / 'demo-corpus'
    corpus.mkdir(parents=True)
    meta = json.loads((REPO / 'backend/example_documents/manifest.json').read_bytes())
    assert len(meta) == 111
    for item in meta:
        target = corpus / item['path']
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO / 'backend/example_documents' / item['path']).read_bytes())
    data = json.loads((REPO / 'eval/eval_cases.json').read_bytes())
    data.update(corpus_sha256=corpus_inventory(corpus)[0], documents=meta)
    dataset = root / 'demo-cases.json'
    dump(dataset, data)
    from prepare import DEFAULT_ACCOUNTS
    accounts = dict(DEFAULT_ACCOUNTS)
    for department in sorted({d['department'] for d in meta if d['department']}):
        accounts.setdefault(department, 'eval_dept_' + sha(department.encode())[:10])
    emails = root / 'demo-accounts.json'
    dump(emails, accounts)
    execute(['eval/run_business.py', '--corpus', str(corpus), '--cases', str(dataset), '--output', str(root / 'demo'),
             '--db', str(work / 'demo-data/app.sqlite3'), '--emails', str(emails),
             '--url', 'http://127.0.0.1:18120'], env, root / 'demo.log')


def reference(root, work, env):
    data_dir = work / 'reference-data'
    collection = 'eval_business_reference_' + uuid.uuid4().hex
    env = dict(env, KB_DATA_DIR=str(data_dir), QDRANT_COLLECTION_NAME=collection)
    execute(['eval/prepare.py'], env, root / 'reference-prepare.log')
    from run_field_applicability import collect
    started = collect(root / 'reference', REPO / 'eval/eval_cases.json', env, REPO / 'backend', 111,
                      warm_chat=False, repeats=(1,))
    dump(root / 'reference/manifest.json', dict(head=git_output('rev-parse', 'HEAD').decode().strip(),
        started_at_utc=started, collection=collection, kb_data_dir=str(data_dir), fresh_http_sse=True,
        dataset_sha256=sha((REPO / 'eval/eval_cases.json').read_bytes()),
        source_sha256=sha((REPO / 'eval/run.py').read_bytes()),
        models=model_fingerprint(requests.Session(), env),
        configuration={k: v for k, v in env.items() if k.startswith(('KB_', 'RAG_', 'CHAT_REASONING'))}))


def compare(root):
    from judgement import citation_match
    from run import metrics
    business = json.loads((root / 'demo/results.json').read_bytes())
    reference = json.loads((root / 'reference/r1/results.json').read_bytes())
    manifest = json.loads((root / 'demo/manifest.json').read_bytes())
    paths = {identity: path for path, identity in manifest['document_ids'].items()}
    old_ids = {document_id('kb_eval_30_v1', Path(path).name): path for path in paths.values()}
    def signature(row, ids):
        return dict(action=row['action'], citations=[dict(path=ids[c['document_id']], excerpt=c['excerpt'],
                    locator=c['locator'], verified=c['verified'], correct=c.get('correct')) for c in row.get('citation_checks', [])])
    differences, paired, citation_errors = [], [], []
    scoring, rescored, identical_sse = [], [], []
    frozen = json.loads((REPO / 'eval/eval_cases.json').read_bytes())
    original_cases = {c['id']: c for c in frozen['cases']}
    for new, old in zip(business['cases'], reference['cases'], strict=True):
        assert new['id'] == old['id'] and new['conversation_id'] != old['conversation_id']
        # Fresh independent SQL databases can assign the same numeric message ID;
        # deterministic refusal streams can therefore be byte-identical. Freshness
        # is established by independent data/collection IDs and new conversations.
        if new['sse_sha256'] == old['sse_sha256']:
            identical_sse.append(new['id'])
        a, b = signature(new, paths), signature(old, old_ids)
        paired.append(dict(id=new['id'], group=new['group'], business_action=new['action'], reference_action=old['action'],
                           publication_equal=a == b, business_citation_count=len(new['answer'].get('citations', [])),
                           reference_citation_count=len(old['answer'].get('citations', [])),
                           business_correct_citations=sum(c['correct'] for c in new['citation_checks']) if new['group'] == 'gold' else None,
                           reference_correct_citations=sum(c['correct'] for c in old['citation_checks']) if new['group'] == 'gold' else None))
        for check in new.get('citation_checks', []):
            if not check['correct']:
                citation_errors.append(dict(id=new['id'], question=new['question'], source_path=paths[check['document_id']],
                    excerpt=check['excerpt'], locator=check['locator'], verified=check['verified'],
                    gold_match=check['gold_match'], unchanged_in_fresh_reference=a == b,
                    registered_drift=new['id'] == 'D01',
                    note='D01 extra missing-material return clause is registered; F02 is a shared legacy scoring miss, not a drift exemption.'))
        if a != b:
            differences.append(dict(id=new['id'], business=a, reference=b,
                registered_drift=new['id'] == 'D01',
                registration='docs/field-applicability-rollout-v2.md:23' if new['id'] == 'D01' else None))
        if new['group'] == 'gold':
            # Score SQL-ID-normalized citations again with the UNCHANGED original
            # annotations. This detects remapping/denominator mistakes separately
            # from real model variation between the two fresh HTTP batches.
            checks = []
            for check in new['citation_checks']:
                path = paths[check['document_id']]
                old_identity = document_id('kb_eval_30_v1', Path(path).name)
                relevant, points = citation_match(original_cases[new['id']], old_identity, check['excerpt'])
                correct = check['verified'] and relevant
                assert (relevant, points, correct) == (check['gold_match'], check['semantic_points'], check['correct'])
                checks.append(dict(check, gold_match=relevant, semantic_points=points, correct=correct))
            scored = dict(new, citation_checks=checks)
            rescored.append(scored)
            scoring.append(dict(id=new['id'], citations=len(checks), correct=sum(c['correct'] for c in checks), parity=True))
    gold = next(g for g in business['groups'] if g['group'] == 'gold' and g['category'] == 'overall')
    result = dict(notice=NOTICE, fresh_business_metrics=business['metrics'],
                  gold_metrics=gold, fresh_original_metrics=reference['metrics'],
                  answered_equal=business['metrics']['answered'] == reference['metrics']['answered'],
                  citation_accuracy_equal=gold['citation_accuracy'] == reference['metrics']['citation_accuracy'],
                  byte_identical_sse_case_ids=identical_sse,
                  differences=differences,
                  note='Five legacy refusal cases have no supporting text and remain no_gold in the new report.')
    legacy_gold_metrics = metrics(rescored)
    assert all(gold[k] == v for k, v in legacy_gold_metrics.items())
    dump(root / 'scoring-parity.json', dict(passed=True, gold_cases=len(rescored),
        checked_citations=sum(c['citations'] for c in scoring), legacy_gold_metrics=legacy_gold_metrics, cases=scoring))
    dump(root / 'citation-errors.json', citation_errors)
    with (root / 'paired-cases.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(paired[0]))
        writer.writeheader()
        writer.writerows(paired)
    dump(root / 'comparison.json', result)
    print(json.dumps({k: v for k, v in result.items() if k != 'differences'}, ensure_ascii=False))


def guardrails(root, work, env):
    """Real CLI failures and a successful --limit run; no old stream is replayed."""
    fixture = REPO / 'eval/fixtures/business-mini'
    results = []
    def command(name, corpus, cases, extra=(), expected=0):
        output = root / name
        args = ['eval/run_business.py', '--corpus', str(corpus), '--cases', str(cases),
                '--output', str(output), '--db', str(work / (name + '-data') / 'app.sqlite3'),
                '--url', 'http://127.0.0.1:18120', *extra]
        with (root / (name + '.log')).open('w', encoding='utf-8') as stream:
            process = subprocess.run([sys.executable, '-B', *args], cwd=REPO, env=env,
                                     stdout=stream, stderr=subprocess.STDOUT)
        assert process.returncode == expected
        results.append(dict(name=name, exit=process.returncode, output_created=output.exists()))
        return output
    data = json.loads((fixture / 'cases.json').read_bytes())
    data['cases'][-1]['department'] = '未知测试部门'
    path = work / 'unknown-department-cases.json'
    dump(path, data)
    command('unknown-department', fixture / 'corpus', path, ['--limit', '1'], expected=1)
    assert 'Unknown department' in (root / 'unknown-department.log').read_text(encoding='utf-8')
    data = json.loads((fixture / 'cases.json').read_bytes())
    command('stale-hash', work / 'mini-changed-corpus', fixture / 'cases.json', expected=1)
    assert 'corpus_sha256 mismatch' in (root / 'stale-hash.log').read_text(encoding='utf-8')
    broken = work / 'broken-corpus'
    broken.mkdir()
    (broken / 'invalid.txt').write_bytes(b'\xff')
    data = dict(id='broken-source', corpus_sha256=corpus_inventory(broken)[0],
                cases=[dict(id='BAD', question='这个文件写了什么？', department=None)])
    path = work / 'broken-cases.json'
    dump(path, data)
    failed = command('failed-ingest', broken, path, expected=1)
    manifest = json.loads((failed / 'manifest.json').read_bytes())
    assert manifest['status'] == 'failed' and manifest['completed_case_count'] == 0
    assert manifest['document_states'][0]['status'] == 'failed'
    assert not list((failed / 'sse').glob('*.sse'))
    data = json.loads((fixture / 'cases.json').read_bytes())
    data['cases'] = [data['cases'][-1], data['cases'][0]]
    path = work / 'no-gold-first-cases.json'
    dump(path, data)
    limited = command('no-gold-smoke', fixture / 'corpus', path, ['--limit', '1'])
    manifest = json.loads((limited / 'manifest.json').read_bytes())
    assert manifest['selected_case_ids'] == ['M03'] and manifest['limit'] == 1
    result = json.loads((limited / 'results.json').read_bytes())
    assert result['cases'][0]['group'] == 'no_gold'
    assert all('citation_accuracy' not in g for g in result['groups'])
    assert len((limited / 'citation-audit.csv').read_text(encoding='utf-8-sig').splitlines()) == 1
    dump(root / 'guardrails.json', dict(passed=True, unknown_case_checked_even_beyond_limit=True,
        failed_ingest_asked_zero_questions=True, no_gold_audit_header_only=True, limit_selected=['M03'], checks=results))


def export_reports(root):
    # Export the SAME collected batch after tightening mixed-all CSV grouping.
    # No SSE is read/replayed and no new measurement or request is claimed.
    for name in ('mini', 'mini-changed', 'demo', 'no-gold-smoke'):
        output = root / name
        result = json.loads((output / 'results.json').read_bytes())
        report(output, result['cases'], {'id': result['dataset']})
        manifest = json.loads((output / 'manifest.json').read_bytes())
        manifest['report_export'] = dict(source_sha256=sha((REPO / 'eval/run_business.py').read_bytes()),
            at_utc=datetime.now(timezone.utc).isoformat(), new_requests=False,
            note='Same-batch structured evidence exported; mixed all categories have blank accuracy. No SSE replay.')
        dump(output / 'manifest.json', manifest)


def audit(root):
    quality = {'citation_accuracy', 'correct_citations', 'recall_at_5'}
    checked_streams = 0
    collections = []
    for name in ('mini', 'mini-changed', 'demo', 'no-gold-smoke'):
        output = root / name
        manifest = json.loads((output / 'manifest.json').read_bytes())
        result = json.loads((output / 'results.json').read_bytes())
        assert manifest['status'] == 'complete'
        collections.append(manifest['collection'])
        gold_ids = {r['id'] for r in result['cases'] if r['group'] == 'gold'}
        mixed = len(gold_ids) != len(result['cases'])
        if mixed:
            assert not quality & result['metrics'].keys()
        for group in result['groups']:
            if group['group'] == 'no_gold' or (group['group'] == 'all' and mixed):
                assert not quality & group.keys()
        for row in result['cases']:
            if row['group'] == 'no_gold':
                assert not (quality | {'citation_checks'}) & row.keys()
            for turn in [row] + ([row['anchor']] if row.get('anchor') else []):
                raw = output / 'sse' / (turn['id'] + '.sse')
                assert sha(raw.read_bytes()) == turn['sse_sha256']
                checked_streams += 1
        with (output / 'citation-audit.csv').open(encoding='utf-8-sig', newline='') as stream:
            assert all(r['case_id'] in gold_ids for r in csv.DictReader(stream))
        with (output / 'summary.csv').open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                if row['group'] == 'no_gold' or (row['group'] == 'all' and mixed):
                    assert all(row[k] == '' for k in quality)
    reference = json.loads((root / 'reference/r1/results.json').read_bytes())
    reference_manifest = json.loads((root / 'reference/manifest.json').read_bytes())
    collections.append(reference_manifest['collection'])
    for row in reference['cases']:
        for turn in [row] + ([row['anchor']] if row.get('anchor') else []):
            assert sha((root / 'reference/r1/sse' / (turn['id'] + '.sse')).read_bytes()) == turn['sse_sha256']
            checked_streams += 1
    assert len(collections) == len(set(collections))
    demo = json.loads((root / 'demo/results.json').read_bytes())
    demo_manifest = json.loads((root / 'demo/manifest.json').read_bytes())
    assert demo_manifest['models'] == reference_manifest['models']
    assert all(r['confidence_event']['rule_version'] == 'confidence-v15-field-binding' for r in demo['cases'])
    required = {'field_binding', 'subject_binding', 'temporal_applicability', 'temporal_guard'}
    assert all(required <= r['confidence_event']['signals'].keys() for r in demo['cases'])
    dump(root / 'evidence-audit.json', dict(passed=True, checked_raw_streams=checked_streams,
        distinct_complete_collections=len(collections), no_gold_accuracy_absent=True,
        no_gold_audit_excluded=True, runtime_rule_version='confidence-v15-field-binding',
        runtime_signal_keys=sorted(required), same_model_fingerprints=True))


def seal(root):
    log = (root / 'ci-strict-gbk.log').read_text(encoding='utf-8')
    steps = [dict(step=m[1], exit=int(m[2]), elapsed_seconds=float(m[3]),
                  tests=int(m[4]) if m[4] != 'N/A' else None)
             for m in re.finditer(r'^\[([^\]]+)\] exit=(\d+) elapsed=([\d.]+)s tests=(\d+|N/A)$', log, re.M)]
    assert len(steps) == 5 and all(s['exit'] == 0 for s in steps)
    assert '✓' in log and 'UnicodeEncodeError' not in log
    dump(root / 'ci-verification.json', dict(passed=True,
        command='.venv/Scripts/python.exe -B scripts/ci.py --strict',
        environment=dict(PYTHONIOENCODING='gbk', PYTHONUTF8='0', npm_config_offline='true',
                         npm_config_audit='false', npm_config_fund='false'),
        steps=steps, ci_source_sha256=sha((REPO / 'scripts/ci.py').read_bytes()),
        unicode_build_marker_preserved=True))
    dump(root / 'preflight-attempts.json', dict(attempts=[
        dict(name='initial-mini-git-config', exit=1, questions_sent=0, database_created=False,
             log='preflight-git.log', reason='Windows explicit child environment dropped empty GIT_CONFIG_VALUE_0; provenance git reads now omit injected triples'),
        dict(name='demo-department-mapping', exit=1, questions_sent=0, database_created=False,
             log='demo-department-preflight.log', reason='Document department 行政部 not in six default prepare accounts; explicit complete demo-accounts.json supplied for the new attempt')]))
    hashes = {p.relative_to(root).as_posix(): sha(p.read_bytes()) for p in sorted(root.rglob('*'))
              if p.is_file() and p.name != 'artifact-sha256.json'}
    dump(root / 'artifact-sha256.json', hashes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase', choices=('mini', 'demo', 'reference', 'compare', 'guardrails', 'export', 'audit', 'seal'), required=True)
    parser.add_argument('--batch', default='business-harness-20261204')
    args = parser.parse_args()
    if not all(c.isalnum() or c == '-' for c in args.batch):
        parser.error('Unsafe batch name')
    root, work = REPO / 'eval/baselines' / args.batch, REPO / 'work' / args.batch
    root.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    if args.phase == 'compare':
        compare(root)
    elif args.phase == 'export':
        export_reports(root)
    elif args.phase == 'audit':
        audit(root)
    elif args.phase == 'seal':
        seal(root)
    else:
        globals()[args.phase](root, work, environment())


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    main()

"""Verify fresh default-on rollout rounds against the frozen sb10 evidence.

Reuse citation annotations only when source identity, locator and exact quote match;
never reuse requests or SSE. Unknown citations require independent manual review.
"""
import argparse
from decimal import Decimal
from datetime import datetime
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess

import hard_metrics
import run as evaluator
from subject_binding_metrics import citation_key, hard_gate, metrics, old_gate, write_csv


def signature(row):
    return dict(action=row['action'], citations=row['citation_checks'],
                complete=row.get('complete_answer'), recall_at_8=row.get('recall_at_8'),
                gold_in_model=row.get('gold_in_model'),
                answer_point_coverage=row.get('answer_point_coverage'),
                confidence=row.get('confidence_event', {}).get('signals'))


def verify(repo, batch):
    prefix = repo/'eval/baselines'/f'subject-binding-{batch}'
    prior_prefix = repo/'eval/baselines/subject-binding-20261202-sb10'
    audit = json.loads((repo/'eval/baselines/subject-binding-citation-audit.json').read_text(encoding='utf8'))['citations']
    rule = subprocess.check_output(['git', 'show', '7aba99b:docs/subject-binding-decision.md'], cwd=repo)
    assert (repo/'docs/subject-binding-decision.md').read_bytes() == rule
    summary, checks, changes, runs, used_audit = [], [], [], {}, {}
    verified_sse = verified_anchors = verified_sources = 0
    fingerprints, collections = [], set()
    for group, repeats in [('C1', 2), ('O1', 2), ('C0', 1)]:
        for repeat in range(1, repeats + 1):
            folder = Path(f'{prefix}-{group}-r{repeat}')
            result = json.loads((folder/'results.json').read_text(encoding='utf8'))
            meta = json.loads((folder/'experiment.json').read_text(encoding='utf8'))
            prior = json.loads(Path(f'{prior_prefix}-{group}-r{repeat}/results.json').read_text(encoding='utf8'))
            prior_meta = json.loads(Path(f'{prior_prefix}-{group}-r{repeat}/experiment.json').read_text(encoding='utf8'))
            assert meta['local_model_digests'] == prior_meta['local_model_digests']
            assert meta['configuration'] == 'defaults'
            enabled = group != 'C0'
            assert meta['effective_features']['subject_binding_enabled'] is enabled
            assert meta['settings']['KB_SUBJECT_BINDING_ENABLED'] == (None if enabled else 'false')
            for flag in meta['inherited_feature_overrides_removed']:
                if flag != 'KB_SUBJECT_BINDING_ENABLED':
                    assert meta['settings'][flag] is None
            effective = meta['effective_features']
            assert effective['v2_enabled'] and effective['temporal_guard_enabled']
            assert effective['KB_EVIDENCE_PARAGRAPH_OPTIONS'] and effective['KB_EVIDENCE_DYNAMIC_BUDGET']
            assert not effective['semantic_rerank_enabled']
            for key, value in dict(CHAT_REASONING_EFFORT='none', RAG_MAX_DISTANCE='0.75',
                                  RAG_CONFIDENCE_HIGH='80', RAG_CONFIDENCE_MEDIUM='60',
                                  KB_FEEDBACK_RECALL_LIMIT='12', KB_CACHE_ENABLED='false', KB_DEDUP_ENABLED='false').items():
                assert meta['settings'][key] == value
            assert meta['worker_count'] == 1 and meta['temperature'] == 0
            assert len(result['cases']) == 30 and result['metrics']['errors'] == 0
            dataset = repo/('eval/eval_cases.json' if group == 'O1' else 'eval/cases/eval_cases_hard_v1.json')
            frozen = subprocess.check_output(['git', 'show', '1ee14a5:'+dataset.relative_to(repo).as_posix()], cwd=repo)
            assert dataset.read_bytes() == (folder/'dataset.json').read_bytes() == frozen
            assert hashlib.sha256(frozen).hexdigest() == result['dataset_sha256'] == meta['dataset_sha256']
            assert (folder/'preregistered_rules.md').read_bytes() == rule
            assert hashlib.sha256(rule).hexdigest() == meta['preregistration_sha256']
            calculated = evaluator.metrics(result['cases']) if group == 'O1' else hard_metrics.summary(result['cases'], evaluator.metrics)
            assert calculated == result['metrics']
            fingerprints.append((meta['source_sha256'], meta['local_model_digests']))
            collections.add(meta['collection'])
            historical = 0
            db_uri = (Path(meta['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro'
            with sqlite3.connect(db_uri, uri=True) as connection:
                connection.row_factory = sqlite3.Row
                import sources
                import temporal_evidence
                previous_by_id = {r['id']: r for r in prior['cases']}
                for row in result['cases']:
                    assert hashlib.sha256((folder/'sse'/f"{row['id']}.sse").read_bytes()).hexdigest() == row['sse_sha256']
                    # Fresh SQLite sequences can emit identical SSE bytes. Prove
                    # fresh requests using conversation identity and SQL trace time.
                    assert row['conversation_id'] != previous_by_id[row['id']]['conversation_id']
                    assert datetime.fromisoformat(row['trace']['captured_at']) >= datetime.fromisoformat(meta['started_at_utc'])
                    assert connection.execute('SELECT 1 FROM confidence_events WHERE conversation_id=? AND message_id=?',
                                              (row['conversation_id'], row['answer_id'])).fetchone()
                    verified_sse += 1
                    if row.get('anchor'):
                        anchor = row['anchor']
                        assert hashlib.sha256((folder/'sse'/f"{anchor['id']}.sse").read_bytes()).hexdigest() == anchor['sse_sha256']
                        verified_anchors += 1
                    assert row['confidence_event']['rule_version'] == effective['rule_version']
                    thresholds = row['confidence_event']['thresholds']
                    assert bool(thresholds.get('subject_binding_enabled', False)) is enabled
                    for cite in row['citation_checks']:
                        key = citation_key(result['dataset'], row['id'], cite)
                        entry = audit[key]  # fail closed on new, unaudited citations
                        source = connection.execute('SELECT filename,content FROM documents WHERE id=?', (cite['document_id'],)).fetchone()
                        assert hashlib.sha256(source['content']).hexdigest() == entry['source_sha256']
                        context = sources.source_context(source['filename'], source['content'], cite['locator'], cite['excerpt'])
                        assert context['match'] == cite['excerpt']
                        assert context['before'] == entry['source_before'] and context['previous'] == entry['previous_section']
                        historical += temporal_evidence.for_document(connection, cite['document_id'], '2026-12-02')['blocked']
                        used_audit[key] = entry
                        verified_sources += 1
            measured = metrics(result, audit)
            measured['historical_citations'] = historical
            summary.append(dict(group=group, repeat=repeat, **{k: v for k, v in measured.items() if k != 'subject_mismatch_evidence'}))
            prior_rows = {row['id']: row for row in prior['cases']}
            differences = []
            for row in result['cases']:
                before, after = signature(prior_rows[row['id']]), signature(row)
                if before != after:
                    differences.append(row['id'])
                    changes.append(dict(group=group, repeat=repeat, id=row['id'], question=row['question'],
                                        changed_fields=[k for k in before if before[k] != after[k]], before=before, after=after))
            latency_delta = Decimal(str(measured['p95_ms'])) - Decimal(str(prior['metrics']['p95_ms']))
            if group == 'C1':
                reference = json.loads(Path(f'{prior_prefix}-C0-r{repeat}/results.json').read_text(encoding='utf8'))
                c = dict(answered_matches=measured['answered'] == 13,
                         complete_answers_match=measured['complete_answers'] == 9,
                         subject_mismatches_zero=measured['subject_mismatches'] == 0,
                         out_of_scope_wrong_answers_zero=measured['out_of_scope_wrong_answers'] == 0,
                         multi_version_five=measured['multi_version_answered'] == 5,
                         errors_per_answer_matches=Fraction(measured['citation_errors'], measured['answered']) == Fraction(2, 13))
                # Keep the original six criteria separate from exact reproduction.
                original_six = hard_gate(metrics(reference, audit), measured)
                c['original_six_vs_historical_reference'] = original_six
                latency_reference_delta = str(Decimal(str(measured['p95_ms'])) - Decimal(str(reference['metrics']['p95_ms'])))
            elif group == 'O1':
                base = json.loads(Path(f'{prior_prefix}-O0-r{repeat}/results.json').read_text(encoding='utf8'))
                c = old_gate(base['cases'], result['cases'], measured)
                c['no_new_answer_to_refuse_vs_previous_on'] = not any(
                    prior_rows[row['id']]['action'] == 'answer' and row['action'] != 'answer'
                    for row in result['cases'])
                latency_reference_delta = None
            else:
                c = dict(exact_case_signatures_match=not differences)
                latency_reference_delta = None
            passed = all(v for k, v in c.items() if isinstance(v, bool))
            if group == 'C1':
                passed = passed and original_six['passed']
            checks.append(dict(group=group, repeat=repeat, **{k: v for k, v in c.items() if k != 'passed'}, passed=passed,
                               changed_cases=differences, p95_delta_vs_previous_same_state_ms=str(latency_delta),
                               p95_delta_vs_historical_3be2063_behavior_ms=latency_reference_delta))
            runs[(group, repeat)] = result
    assert len(collections) == 3 and all(item == fingerprints[0] for item in fingerprints)
    for path, digest in fingerprints[0][0].items():
        assert hashlib.sha256((repo/path).read_bytes()).hexdigest() == digest
    repeat_changes = {}
    for group in ('C1', 'O1'):
        repeat_changes[group] = [a['id'] for a, b in zip(runs[(group, 1)]['cases'], runs[(group, 2)]['cases']) if signature(a) != signature(b)]
    outcome = dict(batch=batch, all_checks_pass=all(c['passed'] for c in checks), checks=checks,
                   repeat_changes=repeat_changes, changes_vs_previous=changes,
                   verified_sse=verified_sse, verified_anchor_sse=verified_anchors,
                   verified_sources=verified_sources, collections=sorted(collections), models=fingerprints[0][1],
                   note='Historical sb10 files are comparison references only; all 150 scored requests and anchor requests are fresh. Latency comparisons are disclosed diagnostics, not a newly paired two-round experiment.')
    write_csv(Path(f'{prefix}-summary.csv'), summary)
    Path(f'{prefix}-analysis.json').write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding='utf8')
    Path(f'{prefix}-citation-audit.json').write_text(json.dumps(dict(citations=used_audit), ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps(outcome, ensure_ascii=False))
    return outcome


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--batch', default='20261202-default-on')
    args = p.parse_args()
    verify(Path(__file__).resolve().parents[1], args.batch)

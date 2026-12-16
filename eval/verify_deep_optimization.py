"""Read-only audit of frozen labels, raw streams, parameters and reported metrics."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import confidence

from judgement import citation_match
from run import metrics, parse_stream


def verify(root):
    dataset_path = Path(__file__).parent / 'eval_cases.json'
    dataset = json.loads(dataset_path.read_text(encoding='utf-8'))
    digest = hashlib.sha256(dataset_path.read_bytes()).hexdigest()
    gold = {case['id']: case for case in dataset['cases']}
    runs, requests = [], 0
    for path in sorted(root.glob('deep-optimization-*/results.json')):
        data = json.loads(path.read_text(encoding='utf-8'))
        assert data['dataset_sha256'] == digest, path
        assert len(data['cases']) == 30 and {case['id'] for case in data['cases']} == set(gold), path
        assert metrics(data['cases']) == data['metrics'], path
        for case in data['cases']:
            expected = gold[case['id']]
            for key in ('question', 'expected_action', 'expected_doc_ids', 'expected_answer_points'):
                assert case[key] == expected[key], (path, case['id'], key)
            for citation in case['citation_checks']:
                relevant, points = citation_match(expected, citation['document_id'], citation['excerpt'])
                assert relevant == citation['gold_match'] and points == citation['semantic_points']
                assert citation['correct'] == (citation['verified'] and relevant)
            for turn in [case] + ([case['anchor']] if case['anchor'] else []):
                raw = (path.parent / 'sse' / (turn['id'] + '.sse')).read_bytes()
                assert hashlib.sha256(raw).hexdigest() == turn['sse_sha256'], (path, turn['id'])
                assert parse_stream(raw)['action'] == turn['action']
                assert turn['trace']['recall_limit'] == 12
                assert turn['confidence_event']['thresholds']['high'] == 80
                assert turn['confidence_event']['thresholds']['medium'] == 60
                version = ('confidence-v11-tiered-evidence-mean' if data['phase'].startswith('t3-on')
                           else 'confidence-v10-contextual-coverage')
                assert turn['confidence_event']['rule_version'] == version
                event = turn['confidence_event']
                assert confidence.action_for(event, confidence.Settings(**event['thresholds'])) == turn['action']
                assert not turn['answer'].get('cache', {}).get('hit', False)
                requests += 1
        runs.append(data['phase'])
    assert len(runs) == 12, runs
    return dict(dataset_sha256=digest, complete_runs=len(runs), scored_cases=30 * len(runs),
                verified_streams=requests, frozen_labels=True, metrics_recomputed=True,
                raw_stream_hashes_match=True, recall_limit=12, thresholds=[80, 60], rules_match=True,
                final_action_policy_replayed=True, runs=runs)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).parent / 'baselines')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = verify(args.root)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))

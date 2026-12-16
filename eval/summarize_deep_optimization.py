"""Summarize preserved runs without changing the evaluator or frozen labels."""
import argparse
import csv
import hashlib
import json
from pathlib import Path


def summarize(root):
    frozen = hashlib.sha256((Path(__file__).parent / 'eval_cases.json').read_bytes()).hexdigest()
    rows = []
    for path in sorted(root.glob('deep-optimization-*/results.json')):
        data = json.loads(path.read_text(encoding='utf-8'))
        if data['dataset_sha256'] != frozen or len(data['cases']) != 30 or not data['metrics']:
            raise ValueError('Incomplete or different dataset: ' + str(path))
        metric = data['metrics']
        rows.append(dict(run=data['phase'], answered=metric['answered'], answer_rate=metric['answer_rate'],
                         citation_accuracy=metric['citation_accuracy'], recall_at_5=metric['recall_at_5'],
                         out_of_scope_wrong_answers=sum(c['expected_action'] == 'refuse' and c['action'] == 'answer'
                                                        for c in data['cases']),
                         out_of_scope_correct_refusals=metric['expected_refusals'],
                         correct_citations=metric['correct_citations'], citation_count=metric['citation_count'],
                         p95_ms=metric['p95_ms'], errors=metric['errors'], pending=metric['pending']))
    return rows


def compare_cases(root):
    """Keep every case and both directions of action changes, even if empty."""
    comparisons = []
    for task in ('t1', 't2', 't3'):
        for repeat in (1, 2):
            paths = [root / f'deep-optimization-{task}-{mode}-r{repeat}' / 'results.json' for mode in ('off', 'on')]
            if not all(path.exists() for path in paths):
                continue
            before, after = [json.loads(path.read_text(encoding='utf-8')) for path in paths]
            if not before['metrics'] or not after['metrics']:
                raise ValueError('Incomplete comparison')
            left, right = [{case['id']: case for case in data['cases']} for data in (before, after)]
            if set(left) != set(right) or before['dataset_sha256'] != after['dataset_sha256']:
                raise ValueError('Different cases or labels')
            cases = []
            for identity, old in left.items():
                new = right[identity]
                event = new['confidence_event']
                cases.append(dict(id=identity, off_action=old['action'], on_action=new['action'],
                                  off_score=old['confidence_event'].get('score'), on_score=event.get('score'),
                                  on_raw_score=event.get('raw_score'), on_reasons=event.get('reason_codes'),
                                  on_coverage=event.get('signals', {}).get('coverage'),
                                  on_gate_policy=event.get('signals', {}).get('gate_policy'),
                                  off_citation_count=len(old['citation_checks']), on_citation_count=len(new['citation_checks'])))
            comparisons.append(dict(task=task, repeat=repeat,
                                    refuse_to_answer=[c['id'] for c in cases if c['off_action'] == 'refuse' and c['on_action'] == 'answer'],
                                    answer_to_refuse=[c['id'] for c in cases if c['off_action'] == 'answer' and c['on_action'] == 'refuse'],
                                    other_action_changes=[c['id'] for c in cases if c['off_action'] != c['on_action'] and
                                                          {c['off_action'], c['on_action']} != {'refuse', 'answer'}],
                                    cases=cases))
    return comparisons


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).parent / 'baselines')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--cases-output', type=Path)
    args = parser.parse_args()
    rows = summarize(args.root)
    with args.output.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    if args.cases_output:
        args.cases_output.write_text(json.dumps(compare_cases(args.root), ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(rows, ensure_ascii=False, indent=2))

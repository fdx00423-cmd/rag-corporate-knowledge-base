"""Apply the preregistered gates, export overall/category metrics and case changes."""
import argparse
import csv
import json
from pathlib import Path


def retention(baselines, candidates):
    pairs = []
    for before, after in zip(baselines, candidates):
        left = {row['id']: row for row in before['cases'] if row['category'] != 'manual_review'}
        right = {row['id']: row for row in after['cases'] if row['category'] != 'manual_review'}
        assert set(left) == set(right)
        gains = [key for key in left if left[key]['action'] == 'refuse' and right[key]['action'] == 'answer']
        losses = [key for key in left if left[key]['action'] == 'answer' and right[key]['action'] == 'refuse']
        a, b = before['metrics'], after['metrics']
        pairs.append(dict(refuse_to_answer=gains, answer_to_refuse=losses,
                          misanswers_before=a['out_of_scope_wrong_answers'], misanswers_after=b['out_of_scope_wrong_answers'],
                          recall_delta=b['recall_at_8']-a['recall_at_8'],
                          citation_delta=(b['citation_accuracy']-a['citation_accuracy'])
                                          if b['citation_accuracy'] is not None and a['citation_accuracy'] is not None else None,
                          p95_delta_ms=round(b['p95_ms']-a['p95_ms'], 3)))
    common = sorted(set(pairs[0]['refuse_to_answer']) & set(pairs[1]['refuse_to_answer']))
    answer_gain = len(common) >= 2 and all(pair['misanswers_after'] <= pair['misanswers_before'] for pair in pairs)
    recall_gain = all(pair['recall_delta'] > 0 and pair['citation_delta'] is not None and pair['citation_delta'] >= 0 for pair in pairs)
    return dict(default_on=answer_gain or recall_gain, stable_gain_cases=common,
                criterion_answer_gain=answer_gain, criterion_recall_gain=recall_gain, pairs=pairs)


FIELDS = ['group','repeat','category','answered','answer_rate','correct_citations','citation_count','citation_accuracy',
          'recall_at_8','gold_in_model','out_of_scope_wrong_answers','negative_cases','p95_ms','complete_answers',
          'answer_point_coverage','historical_citation_count','errors','pending']


def summarize(root, batch):
    runs = {}
    for group in ('baseline', 't2', 't3'):
        runs[group] = []
        for repeat in (1, 2):
            path = root / f'hard-v1-{batch}-{group}-r{repeat}' / 'results.json'
            data = json.loads(path.read_text(encoding='utf-8'))
            assert data['metrics'] is not None and len(data['cases']) == 30
            runs[group].append(data)
    hashes = {run['dataset_sha256'] for group in runs.values() for run in group}
    assert len(hashes) == 1
    decisions = {group: retention(runs['baseline'], runs[group]) for group in ('t2','t3')}
    discriminating = (any(run['metrics']['recall_at_8'] < 1 for run in runs['baseline']) or
                      any(pair['refuse_to_answer'] or pair['answer_to_refuse'] for pair in decisions['t3']['pairs']))
    if not discriminating:
        raise ValueError('Saturated benchmark: return to task A, retain this failed version')
    rows, categories, changes = [], [], []
    for group, rounds in runs.items():
        for repeat, data in enumerate(rounds, 1):
            metric = data['metrics']
            rows.append(dict(group=group,repeat=repeat,category='all',**{key: metric[key] for key in FIELDS[3:]}))
            for category, values in metric['by_category'].items():
                categories.append(dict(group=group,repeat=repeat,category=category,
                                       **{key: values[key] for key in FIELDS[3:]}))
            if group == 'baseline':
                continue
            before = {case['id']: case for case in runs['baseline'][repeat-1]['cases']}
            for case in data['cases']:
                old = before[case['id']]
                changes.append(dict(group=group,repeat=repeat,id=case['id'],category=case['category'],
                                    question=case['question'],expected_action=case['expected_action'],
                                    baseline_action=old['action'],action=case['action'],
                                    baseline_recall_at_8=old['recall_at_8'],recall_at_8=case['recall_at_8'],
                                    answer_point_coverage=case['answer_point_coverage'],
                                    baseline_score=old['confidence_event'].get('score'),score=case['confidence_event'].get('score'),
                                    reasons=case['confidence_event'].get('reason_codes'),
                                    coverage=case['confidence_event'].get('signals',{}).get('coverage'),
                                    gate_policy=case['confidence_event'].get('signals',{}).get('gate_policy')))
    return dict(dataset_sha256=hashes.pop(), preregistration_commit='910d41b', difficulty_passed=discriminating,
                decisions=decisions, overall=rows, categories=categories, case_changes=changes)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202')
    parser.add_argument('--output',type=Path,required=True)
    args = parser.parse_args()
    data = summarize(args.root,args.batch)
    args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    for key,suffix in [('overall','summary'),('categories','categories')]:
        with args.output.with_name('hard-v1-'+suffix+'.csv').open('w',newline='',encoding='utf-8-sig') as stream:
            writer=csv.DictWriter(stream,fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(data[key])
    print(json.dumps(dict(difficulty_passed=data['difficulty_passed'],decisions=data['decisions']),ensure_ascii=False))

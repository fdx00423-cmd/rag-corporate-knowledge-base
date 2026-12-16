"""Offline replay of recorded, validated evidence at the assessment boundary.

Does not call a model, revalidate citations, create gold, or write project files.
Usage: python -B replay_assessments.py --backend PATH --input frozen-inputs.json --output result.json
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
p = argparse.ArgumentParser()
p.add_argument('--backend', required=True)
p.add_argument('--input', required=True)
p.add_argument('--output', required=True)
args = p.parse_args()
sys.path.insert(0, str(Path(args.backend).resolve()))
import confidence

data = json.loads(Path(args.input).read_text(encoding='utf-8'))
rows = []
for case in data['cases']:
    rounds = []
    for s in case['rounds']:
        actual = confidence.assess(s['question'], s['query'], s['inherited'],
            {int(k): v for k, v in s['candidates'].items()}, s['reports'],
            s['citation_status'], confidence.Settings(**s['settings']))
        expected = json.loads(json.dumps(s['assessment']))
        # Graph decorates the pure assessment after returning from assess().
        expected['signals']['consistency'].pop('discarded_segments', None)
        rounds.append(dict(action='refuse' if actual['level'] == 'low' else 'answer',
            assessment=actual, historical_assessment_equal=actual == expected,
            response_sha256=hashlib.sha256(s['raw'].encode()).hexdigest()))
    rows.append(dict(id=case['id'], rounds=rounds))
result = dict(mode='offline_assessment_boundary_replay',
    limitation='Validated reports are frozen historical inputs; citation validation and generation are not rerun.',
    cases=rows, initial_answered=sum(x['rounds'][0]['action'] == 'answer' for x in rows),
    final_answered=sum(x['rounds'][-1]['action'] == 'answer' for x in rows),
    assessments=sum(len(x['rounds']) for x in rows),
    historical_equal=sum(t['historical_assessment_equal'] for x in rows for t in x['rounds']))
Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8', newline='\n')
print(json.dumps({k: v for k, v in result.items() if k not in ('cases', 'limitation')}))

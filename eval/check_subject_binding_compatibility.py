import ast
import argparse
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import types

repo = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--baseline', default='3be2063')
parser.add_argument('--output', type=Path, default=repo/'eval/baselines/subject-binding-off-compatibility.json')
args = parser.parse_args()
sys.path.insert(0, str(repo/'backend'))
os.environ['KB_SUBJECT_BINDING_ENABLED']='false'
os.environ['KB_SEMANTIC_RERANK_ENABLED']='false'
import confidence
import main
import semantic_cache
import sources

def source(path):
    return subprocess.check_output(['git','show',args.baseline+':'+path],cwd=repo).decode('utf8')

old = types.ModuleType('subject_baseline_confidence')
sys.modules[old.__name__]=old
exec(compile(source('backend/confidence.py'),'baseline/confidence.py','exec'),old.__dict__)
namespace = dict(main.__dict__, confidence=old)
names={'generation_evidence','prepare_generation_evidence','answer_prompt','evidence_response_format'}
tree = ast.parse(source('backend/main.py'))
exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[]),'baseline/main.py','exec'),namespace)
rng=random.Random(734)
hard=json.loads((repo/'eval/cases/eval_cases_hard_v1.json').read_text(encoding='utf8'))
legacy=json.loads((repo/'eval/eval_cases.json').read_text(encoding='utf8'))
cases=hard['cases']+legacy['cases']
quotes=[q for c in cases for g in c.get('gold_evidence',[]) for q in g['supporting_quotes']]
comparisons=0
for turn in range(360):
    question=cases[turn%len(cases)]['question']
    pool={}
    for i in range(1,13):
        text=rng.choice(quotes)
        pool[i]=dict(chunk_id=str(i),document_id=str(i%5),filename='演示说明.md',excerpt=text,
                     distance=rng.uniform(.02,.72),choices={1:dict(text=text,start=0,end=len(text))},number=i)
    a=confidence.rerank(pool,question,.75);b=old.rerank(pool,question,.75)
    assert a==b
    current=confidence.select_evidence(a,confidence.evidence_budget(question),question=question)
    previous=old.select_evidence(b,old.evidence_budget(question))
    assert current==previous
    now=main.prepare_generation_evidence(current,question)
    before=namespace['prepare_generation_evidence'](previous,question)
    assert now==before
    assert main.answer_prompt(question,now)==namespace['answer_prompt'](question,before)
    assert main.evidence_response_format(now)==namespace['evidence_response_format'](before)
    reports=[dict(valid=True,quote=x['excerpt'],chunk_ids=[x['chunk_id']]) for x in list(now.values())[:3]]
    cfg=dict(v2_enabled=True,temporal_guard_enabled=True,temporal_as_of='2026-12-02')
    assert confidence.assess(question,question,False,now,reports,'verified',confidence.Settings(**cfg))==old.assess(question,question,False,before,reports,'verified',old.Settings(**cfg))
    assert confidence.Settings(**cfg).snapshot()==old.Settings(**cfg).snapshot()
    comparisons+=7
result=dict(base=args.baseline,subject_binding=False,candidate_sets=360,exact_comparisons=comparisons,passed=True)
args.output.write_text(json.dumps(result,indent=2),encoding='utf8')
print(result)

"""Compare disabled algorithms with actual original functions, without a provider."""
import argparse
import ast
import json
import os
from pathlib import Path
import random
import subprocess
import sys

repo = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(repo / 'backend'))
import confidence


def check(reference):
    os.environ['KB_SEMANTIC_RERANK_ENABLED'] = 'false'
    source = subprocess.check_output(['git', 'show', reference + ':backend/confidence.py'],
                                     cwd=repo, text=True, encoding='utf-8')
    tree = ast.parse(source)
    legacy = dict(vars(confidence))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in {'rerank', 'assess'}]
    assert len(nodes) == 2
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<original-confidence>', 'exec'), legacy)
    rng = random.Random(20261202)
    questions = ['backup retention', '如何申请VPN？', '入职', '会议室接待客户', '备份保留多久；VPN如何申请？']
    count = 0
    for question in questions:
        for repeat in range(100):
            candidates = {i: dict(document_id=str(i // 3), chunk_id=str(i),
                                  excerpt=rng.choice(['backup retention', '备份保留30天。', 'VPN申请需提交工单。', '新员工入职', '']),
                                  filename=rng.choice(['入职指南.md', 'VPN.md', 'backup.txt']),
                                  distance=rng.choice([None, .1, .2, .75, .9]),
                                  retrieval_kind=rng.choice(['exact_identifier', 'vector'])) for i in range(12)}
            ranked = confidence.rerank(candidates, question, .75)
            assert ranked == legacy['rerank'](candidates, question, .75)
            for item in ranked.values():
                item['choices'] = {1: dict(text=item['excerpt'])}
            reports = [dict(valid=rng.choice([True, False]), quote=item['excerpt'], chunk_ids=[item['chunk_id']])
                       for item in list(ranked.values())[:rng.randrange(5)]]
            status = rng.choice(['verified', 'unverified', 'no_evidence'])
            settings = confidence.Settings(v2_enabled=False)
            args = (question, question, False, ranked, reports, status, settings)
            assert confidence.assess(*args) == legacy['assess'](*args)
            count += 1
    return dict(reference=reference, seed=20261202, rerank_sets=count, rerank_candidates=count * 12,
                confidence_sets=count, rerank_exact_equal=True, confidence_exact_equal=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--reference', default='6a08427')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = check(args.reference)
    args.output.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result))

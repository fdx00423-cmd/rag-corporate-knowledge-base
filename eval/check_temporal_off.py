"""Compare deterministic QA stages in independent baseline and current interpreters."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BASELINE = 'cd2dea2'
DATASETS = (
    'eval/cases/eval_cases_temporal_v1.json',
    'eval/cases/eval_cases_hard_v1.json',
    'eval/eval_cases.json',
)


def fingerprints(backend):
    sys.path.insert(0, str(backend))
    import confidence
    import main
    cases = [(Path(name).stem, case) for name in DATASETS
             for case in json.loads((ROOT/name).read_text(encoding='utf8'))['cases']]
    quotes = [quote for _, case in cases for source in case['gold_evidence'] for quote in source['supporting_quotes']]
    settings = confidence.Settings.from_env()
    by_case = {}
    for index, (dataset, case) in enumerate(cases):
        question = case['question']
        pool = {}
        for number in range(1, 13):
            chunk = number - 1
            quote = quotes[(13 * index + chunk) % len(quotes)]
            pool[number] = dict(chunk_id=str(chunk), document_id=str(chunk//2), filename='fixture.md', excerpt=quote,
                                number=number, distance=number/25, choices={1:dict(text=quote,start=0,end=len(quote))})
        ranked = confidence.rerank(pool, question, .75)
        selected = confidence.select_evidence(ranked, confidence.evidence_budget(question), question=question)
        prepared = main.prepare_generation_evidence(selected, question)
        reports = [dict(valid=True, quote=item['excerpt'], chunk_ids=[item['chunk_id']]) for item in list(prepared.values())[:2]]
        evidence = [settings.snapshot(),settings.rule_version,ranked,selected,prepared,
                    main.answer_prompt(question,prepared),main.evidence_response_format(prepared),
                    confidence.assess(question,question,False,prepared,reports,'verified',settings)]
        by_case[f"{dataset}/{case['id']}"] = hashlib.sha256(
            json.dumps(evidence,ensure_ascii=False,sort_keys=True).encode()
        ).hexdigest()
    return by_case


def compare(output):
    env = dict(os.environ, PYTHONHASHSEED='1', PYTHONUTF8='1', KB_TEMPORAL_AS_OF='2026-12-02',
               KB_SUBJECT_BINDING_ENABLED='true', KB_CONFIDENCE_V2_ENABLED='true',
               KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true', KB_EVIDENCE_DYNAMIC_BUDGET='true',
               KB_EVIDENCE_PARAGRAPH_OPTIONS='true', KB_SEMANTIC_RERANK_ENABLED='false')
    env.pop('KB_TEMPORAL_APPLICABILITY_ENABLED',None)
    def run(backend, flags):
        return json.loads(subprocess.check_output([sys.executable,'-B',__file__,'--backend',str(backend)],
                                                  env={**env, **flags},cwd=ROOT))
    with tempfile.TemporaryDirectory(dir=ROOT/'work') as directory:
        blob=subprocess.check_output(['git','archive','--format=zip',BASELINE,'backend'],cwd=ROOT)
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            archive.extractall(directory)
        previous = run(Path(directory)/'backend',{})
        default = run(ROOT/'backend',{})
        disabled = run(ROOT/'backend',{'KB_TEMPORAL_APPLICABILITY_ENABLED':'false'})
    result=dict(baseline=BASELINE,case_count=len(previous),all_equal=previous==default==disabled,
                fingerprints=dict(baseline=previous,default=default,explicit_false=disabled),
                fields=['snapshot','rule_version','ranked','selected','prepared','prompt','schema','assessment'])
    output.write_bytes((json.dumps(result,indent=2)+'\n').encode())
    if not result['all_equal']:
        raise ValueError('Offline signatures changed')
    print('Verified',len(previous),'question signatures for both unset and explicit false.')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--backend',type=Path)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    if args.backend:
        print(json.dumps(fingerprints(args.backend)))
    else:
        compare(args.output)

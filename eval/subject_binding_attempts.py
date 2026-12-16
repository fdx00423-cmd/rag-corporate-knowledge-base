"""Inventory every development/fault run; never select favorable repeats."""
import argparse
import hashlib
import json
from pathlib import Path

from subject_binding_metrics import citation_key,metrics,write_csv


def inventory(repo,audit_path):
    audit=json.loads(audit_path.read_text(encoding='utf8'))['citations']
    rows=[]
    for directory in sorted((repo/'eval/baselines').glob('subject-binding-*/')):
        result_path=directory/'results.json'
        if not result_path.exists():
            if (directory/'sse').exists():
                rows.append(dict(run=directory.name,complete=False,completed_cases=None,
                                 implementation_commit=None,collection=None,results_sha256=None,
                                 answered=None,complete_answers=None,correct_citations=None,citation_count=None,
                                 errors_per_answer=None,subject_mismatches=None,multi_version_answered=None,p95_ms=None))
            continue
        result=json.loads(result_path.read_text(encoding='utf8'))
        metadata=json.loads((directory/'experiment.json').read_text(encoding='utf8')) if (directory/'experiment.json').exists() else {}
        complete=result.get('metrics') is not None
        measured=metrics(result,audit) if complete else {}
        row=dict(run=directory.name,complete=complete,completed_cases=len(result['cases']),
                 implementation_commit=metadata.get('head'),collection=metadata.get('collection'),
                 results_sha256=hashlib.sha256(result_path.read_bytes()).hexdigest(),
                 answered=measured.get('answered'),complete_answers=measured.get('complete_answers'),
                 correct_citations=measured.get('correct_citations'),citation_count=measured.get('citation_count'),
                 errors_per_answer=measured.get('errors_per_answer'),subject_mismatches=measured.get('subject_mismatches'),
                 multi_version_answered=measured.get('multi_version_answered'),p95_ms=measured.get('p95_ms'))
        rows.append(row)
    faults=[]
    for log in sorted((repo/'work').glob('subject-binding-*-driver*.log')):
        text=log.read_text(encoding='utf8',errors='replace')
        if 'Traceback' in text:
            faults.append(dict(log=str(log.relative_to(repo)),sha256=hashlib.sha256(log.read_bytes()).hexdigest(),tail=text.splitlines()[-14:]))
    result=dict(complete_runs=sum(row['complete'] for row in rows),incomplete_runs=sum(not row['complete'] for row in rows),
                runs=rows,faults=faults,
                note='All complete rounds and failures retained. Each candidate revision is evaluated separately; no cross-revision round pairing.')
    (repo/'eval/baselines/subject-binding-attempts.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    write_csv(repo/'eval/baselines/subject-binding-attempts.csv',rows)
    print(json.dumps(dict(complete_runs=result['complete_runs'],incomplete_runs=result['incomplete_runs'],fault_logs=len(faults))))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--audit',type=Path,required=True)
    args=parser.parse_args()
    inventory(Path(__file__).resolve().parents[1],args.audit)

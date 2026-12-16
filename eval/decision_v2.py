"""Only the preregistered v2 gates. Previous decision modules are not consulted."""
import argparse
import csv
from fractions import Fraction
import json
from pathlib import Path

GROUPS=('A_BASE','A_GUARD','G0','G1','G2','G3')


def error_ratio(metric):
    return Fraction(metric['citation_count']-metric['correct_citations'],metric['answered']) if metric['answered'] else None


def guard_pair(base,candidate):
    left,right=error_ratio(base),error_ratio(candidate)
    checks=dict(historical_citations_zero=candidate['historical_citations']==0,
                out_of_scope_wrong_answers_zero=candidate['out_of_scope_wrong_answers']==0,
                complete_answers_non_decreasing=candidate['complete_answers']>=base['complete_answers'],
                errors_per_answer_within_110_percent=left is not None and right is not None and right<=left*Fraction(11,10))
    return dict(checks=checks,passed=all(checks.values()),baseline_errors_per_answer=float(left) if left is not None else None,
                errors_per_answer=float(right) if right is not None else None,
                allowed_errors_per_answer=float(left*Fraction(11,10)) if left is not None else None,
                answer_gain=candidate['answered']-base['answered'])


def decide_t1(groups):
    def better(left,right,category,metric):
        return all(groups[left][r]['by_category'][category][metric] is not None and
                   groups[right][r]['by_category'][category][metric] is not None and
                   groups[left][r]['by_category'][category][metric]>groups[right][r]['by_category'][category][metric]
                   for r in range(2))
    triggers=[]
    for category in ('long_document','multi_topic'):
        for metric in ('answered','gold_in_model'):
            if better('G0','G3',category,metric):
                triggers.append(dict(category=category,metric=metric,
                                     values={g:[groups[g][r]['by_category'][category][metric] for r in range(2)] for g in ('G0','G1','G2','G3')}))
    attribution=[]
    paragraph=dynamic=True
    if triggers:
        harmful=set()
        for item in triggers:
            category,metric=item['category'],item['metric']
            for flag,pairs in [('paragraph',[('G0','G1'),('G2','G3')]),('dynamic',[('G0','G2'),('G1','G3')])]:
                for left,right in pairs:
                    if better(left,right,category,metric):
                        harmful.add(flag)
                        attribution.append(dict(flag=flag,better=left,worse=right,category=category,metric=metric,
                                                values={g:[groups[g][r]['by_category'][category][metric] for r in range(2)] for g in (left,right)}))
        if not harmful:
            paragraph=dynamic=False
        else:
            paragraph='paragraph' not in harmful
            dynamic='dynamic' not in harmful
        conclusion='stable_G0_advantage'
    else:
        close=all(max(groups[g][r]['by_category'][category][metric] for g in ('G0','G1','G2','G3'))-
                  min(groups[g][r]['by_category'][category][metric] for g in ('G0','G1','G2','G3'))<=1
                  for r in range(2) for category in groups['G0'][0]['by_category'] for metric in ('answered','complete_answers'))
        conclusion='难例集上无法区分（题数口径）' if close else '规则未覆盖，保留当前默认并标为未裁决'
    return dict(paragraph_default=paragraph,dynamic_budget_default=dynamic,conclusion=conclusion,
                stable_G0_triggers=triggers,controlled_attribution=attribution)


def analyze(root,batch):
    groups={group:[json.loads((root/f'decision-v2-{batch}-{group}-r{r}'/'decision_metrics.json').read_text(encoding='utf-8'))
                   for r in (1,2)] for group in GROUPS}
    raw={group:[json.loads((root/f'decision-v2-{batch}-{group}-r{r}'/'results.json').read_text(encoding='utf-8'))
                for r in (1,2)] for group in GROUPS}
    pairs=[guard_pair(groups['A_BASE'][r]['metrics'],groups['A_GUARD'][r]['metrics']) for r in range(2)]
    consistency={}
    changes=[]
    for group,rounds in groups.items():
        left,right=[{case['id']:case for case in run['cases']} for run in rounds]
        originals=[{case['id']:case for case in run['cases']} for run in raw[group]]
        differences=[]
        for identity in left:
            def full_signature(side,original):
                event=original['confidence_event']
                return dict(side['signature'],content=original['answer'].get('content',''),
                            confidence={key:event.get(key) for key in ['level','score','raw_score','signals','reason_codes','thresholds','rule_version','disposition']})
            a=full_signature(left[identity],originals[0][identity])
            b=full_signature(right[identity],originals[1][identity])
            if a!=b:
                differences.append(dict(id=identity,fields=[key for key in a if a[key]!=b[key]],round1=a,round2=b))
        consistency[group]=dict(identical_cases=len(left)-len(differences),total_cases=len(left),model_jitter_candidates=differences)
        if group=='A_BASE':
            continue
        reference='A_BASE' if group=='A_GUARD' else 'G0'
        for r,run in enumerate(rounds):
            before={case['id']:case for case in groups[reference][r]['cases']}
            for case in run['cases']:
                old=before[case['id']]
                changes.append(dict(group=group,repeat=r+1,reference=reference,id=case['id'],category=case['category'],
                                    reference_action=old['signature']['action'],action=case['signature']['action'],
                                    metrics=case['metrics'],historical_sources=case['historical_sources'],
                                    subject_mismatches=case['subject_mismatches']))
    return dict(preregistration_commit='be5c82c',t3_guard_default=all(item['passed'] for item in pairs),
                t3_guard_pairs=pairs,t1=decide_t1(groups),consistency=consistency,case_changes=changes,
                group_metrics={group:[dict(metrics=run['metrics'],by_category=run['by_category']) for run in rounds] for group,rounds in groups.items()})


def write_csvs(data,directory):
    fields=['repeat','baseline_answered','answered','answer_gain','baseline_citation_errors','citation_errors',
            'baseline_errors_per_answer','errors_per_answer','allowed_errors_per_answer','baseline_complete_answers','complete_answers',
            'historical_citations','out_of_scope_wrong_answers','historical_citations_zero','out_of_scope_wrong_answers_zero',
            'complete_answers_non_decreasing','errors_per_answer_within_110_percent','passed','baseline_p95_ms','p95_ms']
    with (directory/'decision-v2-t3-guard.csv').open('w',newline='',encoding='utf-8-sig') as stream:
        writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader()
        for r,pair in enumerate(data['t3_guard_pairs']):
            base=data['group_metrics']['A_BASE'][r]['metrics'];candidate=data['group_metrics']['A_GUARD'][r]['metrics']
            writer.writerow(dict(repeat=r+1,baseline_answered=base['answered'],answered=candidate['answered'],answer_gain=pair['answer_gain'],
                                 baseline_citation_errors=base['citation_errors'],citation_errors=candidate['citation_errors'],
                                 baseline_errors_per_answer=pair['baseline_errors_per_answer'],errors_per_answer=pair['errors_per_answer'],
                                 allowed_errors_per_answer=pair['allowed_errors_per_answer'],
                                 baseline_complete_answers=base['complete_answers'],complete_answers=candidate['complete_answers'],
                                 historical_citations=candidate['historical_citations'],out_of_scope_wrong_answers=candidate['out_of_scope_wrong_answers'],
                                 **pair['checks'],passed=pair['passed'],baseline_p95_ms=base['p95_ms'],p95_ms=candidate['p95_ms']))
    fields=['group','repeat','category','answered','citation_count','correct_citations','citation_errors','citation_accuracy',
            'errors_per_answer','complete_answers','recall_at_8','gold_in_model','p95_ms']
    with (directory/'decision-v2-t1-categories.csv').open('w',newline='',encoding='utf-8-sig') as stream:
        writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader()
        for group in ('G0','G1','G2','G3'):
            for r,run in enumerate(data['group_metrics'][group],1):
                for category,metric in run['by_category'].items():
                    writer.writerow(dict(group=group,repeat=r,category=category,**{key:metric[key] for key in fields[3:]}))
    with (directory/'decision-v2-t3-categories.csv').open('w',newline='',encoding='utf-8-sig') as stream:
        writer=csv.DictWriter(stream,fieldnames=[*fields,'historical_citations','out_of_scope_wrong_answers']);writer.writeheader()
        for group in ('A_BASE','A_GUARD'):
            for r,run in enumerate(data['group_metrics'][group],1):
                for category,metric in run['by_category'].items():
                    writer.writerow(dict(group=group,repeat=r,category=category,
                                         **{key:metric[key] for key in [*fields[3:],'historical_citations','out_of_scope_wrong_answers']}))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202');parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();data=analyze(args.root,args.batch)
    args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8');write_csvs(data,args.output.parent)
    print(json.dumps(dict(t3_guard_default=data['t3_guard_default'],pairs=data['t3_guard_pairs'],t1=data['t1'],
                         jitter={group:[case['id'] for case in info['model_jitter_candidates']] for group,info in data['consistency'].items()}),ensure_ascii=False))

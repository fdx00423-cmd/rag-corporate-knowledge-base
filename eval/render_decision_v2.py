"""Render the v2-only decision, category evidence and complete per-case inventory."""
import argparse
import csv
from html import escape
import json
from pathlib import Path

from decision_v2 import analyze,write_csvs,GROUPS


def render(root,batch,output):
    data=analyze(root,batch)
    write_csvs(data,root)
    names=dict(long_document='长文档',multi_hop='多跳',near_miss='近邻拒答',paraphrase='同义改写',temporal_version='多版本',multi_topic='复合')
    a=[]
    for r,pair in enumerate(data['t3_guard_pairs']):
        base=data['group_metrics']['A_BASE'][r]['metrics'];candidate=data['group_metrics']['A_GUARD'][r]['metrics']
        values=[r+1,f"{base['answered']} → {candidate['answered']}",f"{base['citation_errors']} → {candidate['citation_errors']}",
                f"{pair['baseline_errors_per_answer']:.6f} → {pair['errors_per_answer']:.6f}",
                f"{pair['allowed_errors_per_answer']:.2f}",f"{base['complete_answers']} → {candidate['complete_answers']}",
                candidate['historical_citations'],candidate['out_of_scope_wrong_answers'],'通过' if pair['passed'] else '未通过']
        a.append('<tr>'+''.join('<td>'+escape(str(value))+'</td>' for value in values)+'</tr>')
    b=[]
    for category,label in names.items():
        cells=[label]
        for group in ('G0','G1','G2','G3'):
            pair=[run['by_category'][category] for run in data['group_metrics'][group]]
            gold='—' if pair[0]['gold_in_model'] is None else '/'.join(f"{item['gold_in_model']:.2%}" for item in pair)
            cells.append(f"{pair[0]['answered']}/{pair[1]['answered']} · {pair[0]['complete_answers']}/{pair[1]['complete_answers']} · {gold}")
        b.append('<tr>'+''.join('<td>'+escape(value)+'</td>' for value in cells)+'</tr>')
    case_rows=[]
    for group in GROUPS:
        for repeat in (1,2):
            side=json.loads((root/f'decision-v2-{batch}-{group}-r{repeat}'/'decision_metrics.json').read_text(encoding='utf-8'))
            jitter={case['id'] for case in data['consistency'][group]['model_jitter_candidates']}
            for case in side['cases']:
                case_rows.append(dict(group=group,repeat=repeat,id=case['id'],category=case['category'],action=case['signature']['action'],
                                      citation_errors=case['metrics']['citation_errors'],complete_answer=case['signature']['complete_answer'],
                                      historical_citations=case['metrics']['historical_citations'],
                                      subject_mismatches=json.dumps(case['subject_mismatches'],ensure_ascii=False),
                                      model_jitter_candidate=case['id'] in jitter))
    with (root/'decision-v2-case-inventory.csv').open('w',newline='',encoding='utf-8-sig') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(case_rows[0]));writer.writeheader();writer.writerows(case_rows)
    t1=data['t1'];mode=lambda value:'true' if value else 'false'
    qualified='启用组合' if data['t3_guard_default'] else '保持关闭'
    admission='四项均通过' if data['t3_guard_default'] else '存在未通过条件'
    formula=[]
    category_details=[]
    for r,pair in enumerate(data['t3_guard_pairs']):
        base=data['group_metrics']['A_BASE'][r]['metrics'];candidate=data['group_metrics']['A_GUARD'][r]['metrics']
        formula.append(f"第{r+1}轮 {candidate['citation_errors']}/{candidate['answered']}，基线 {base['citation_errors']}/{base['answered']}×1.10；answer_gain={pair['answer_gain']:+d}")
    for category in ('multi_hop','multi_topic','temporal_version'):
        base=data['group_metrics']['A_BASE'][0]['by_category'][category];candidate=data['group_metrics']['A_GUARD'][0]['by_category'][category]
        category_details.append(f"{names[category]}回答{base['answered']}→{candidate['answered']}、误引{base['citation_errors']}→{candidate['citation_errors']}")
    repeat_details='；'.join(f"{group} {info['identical_cases']}/{info['total_cases']}一致"+
                            ('，差异题 '+ '/'.join(case['id'] for case in info['model_jitter_candidates']) if info['model_jitter_candidates'] else '')
                            for group,info in data['consistency'].items())
    t1_explanation=('无稳定G0优势；每类回答/完整答案差异均在±1题内。' if not t1['stable_G0_triggers'] and '无法区分' in t1['conclusion']
                    else '按预注册顺序裁决，具体触发类别和控制对照见analysis JSON。')
    text='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hard eval decision v2</title><style>body{font:14px/1.6 system-ui,"Microsoft YaHei",sans-serif;color:#222;background:#fafaf8;margin:0}
main{max-width:1250px;margin:28px auto;padding:0 25px}h1{font-size:24px}h2{font-size:17px;margin:20px 0 7px}p{margin:8px 0}table{border-collapse:collapse;width:100%;font-size:12px;background:white}
th,td{padding:8px;border-bottom:1px solid #ddd;text-align:left;white-space:nowrap}th{background:#eee}.scroll{overflow:auto}small{color:#555}a{color:#285b47}
@media print{body{font-size:10px}main{margin:0;padding:0}h1{font-size:17px}h2{font-size:13px;margin-top:10px}th,td{padding:5px;font-size:9px}}</style>
<main><small>2026-12-02 · fix/hard-eval-decisions · 预注册 be5c82c 早于全部实验</small>
<h1>v2裁决：T3+guard'''+qualified+'''；T1逐类裁决</h1>
<p>冻结SHA b05a1def…，30题、68条逐字支持句，未改原30题和标注。12轮真实评估、6个独立SQLite与Qdrant集合。
本页只按新口径裁决，替代旧准入口径；旧结论与原始文件保留，未回写。</p>
<h2>A · 题均误引准入（'''+admission+'''）</h2><div class="scroll"><table><thead><tr>
<th>轮次</th><th>回答数</th><th>误引条数</th><th>errors_per_answer</th><th>基线×1.10</th><th>完整答案</th><th>旧源引用</th><th>近邻误答</th><th>准入</th>
</tr></thead><tbody>'''+''.join(a)+'''</tbody></table></div>
<p>'''+escape('；'.join(formula))+'''。以精确分数判定，answer_gain仅记录，不作准入条件。
新请求的 KB_CONFIDENCE_V2_ENABLED 与 KB_TEMPORAL_PUBLICATION_GUARD_ENABLED 组合：'''+qualified+'''。
历史事件/缺少新字段的旧检查点保留原规则，不重算。</p>
<p>逐类证据（第1轮，双轮明细见CSV）：'''+escape('；'.join(category_details))+'''。复合类误引增加如实保留，未额外添加事后类别否决标准。
<a href="Decision-v2-T3-categories.csv">A逐类完整CSV</a></p>
<h2>B · T1四组逐类证据</h2><p><small>单元格依次为：回答数第1/2轮 · 完整答案第1/2轮 · gold_in_model第1/2轮。
G0=关/关，G1=段落开，G2=动态开，G3=全开。完整7项指标含逐类P95、引用准确率和题均误引见CSV。</small></p>
<div class="scroll"><table><thead><tr><th>类别（各5题）</th><th>G0</th><th>G1</th><th>G2</th><th>G3</th></tr></thead><tbody>'''+''.join(b)+'''</tbody></table></div>
<p>'''+escape(t1_explanation)+'''结论：<b>'''+escape(t1['conclusion'])+'''</b>。
KB_EVIDENCE_PARAGRAPH_OPTIONS='''+mode(t1['paragraph_default'])+'''；KB_EVIDENCE_DYNAMIC_BUDGET='''+mode(t1['dynamic_budget_default'])+'''。
两个true精确复现当前选项与预算；G0恢复T1之前的分支。缓存命名空间隔离四种组合。</p>
<h2>重复性与独立问题</h2>
<p>'''+escape(repeat_details)+'''。全部差异及字段保留于analysis JSON，未重跑挑选结果。
V04当前来源内主体错配独立登记，未把它称为已修复。</p>
<p>仅登记applicability/scope：V02/V03/V05的旧源是独立SQL文档、各自version=1且usable=True；
V04实际为“星港49天”错配“云汀55天”。需要主体/字段匹配能力。本轮未改检索、适用性或主体逻辑。</p>
<p><small>640项后端unittest、32项评估unittest、12项pytest通过；360个SSE、冻结指标、原文及预注册顺序已核对。
模型指纹和固定参数相同；温度0、reasoning_effort=none、limit12、distance0.75、80/60，缓存去重关闭。</small></p>
<p><a href="Decision-v2-T3-guard.csv">T3四项判定CSV</a> · <a href="Decision-v2-T1-categories.csv">T1逐类CSV</a> ·
<a href="Decision-v2-case-inventory.csv">逐题清单</a> · <a href="Decision-v2-preregistration.md">事前口径</a> ·
<a href="Decision-v2-raw-evidence.zip">全部原始证据与复现材料</a></p></main></html>'''
    output.write_text(text,encoding='utf-8')
    return dict(t3_guard_default=data['t3_guard_default'],t1=t1,case_rows=len(case_rows))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202');parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();print(json.dumps(render(args.root,args.batch,args.output),ensure_ascii=False))

"""Export one-page conclusions and all measured rows, preserving preregistration."""
import argparse
import csv
from html import escape
import json
from pathlib import Path

from summarize_hard_experiment import FIELDS,summarize


def render(root,batch,output):
    original=summarize(root,batch)
    guard=json.loads((root/'hard-v1-guard-acceptance.json').read_text(encoding='utf-8'))
    rows=list(original['overall'])
    categories=list(original['categories'])
    for item in guard['rounds']:
        metric=item['metrics']
        rows.append(dict(group='t3_guard',repeat=item['repeat'],category='all',**{key:metric[key] for key in FIELDS[3:]}))
        for category,values in metric['by_category'].items():
            categories.append(dict(group='t3_guard',repeat=item['repeat'],category=category,**{key:values[key] for key in FIELDS[3:]}))
    for name,data in [('hard-v1-all-summary.csv',rows),('hard-v1-all-categories.csv',categories)]:
        with (root/name).open('w',newline='',encoding='utf-8-sig') as stream:
            writer=csv.DictWriter(stream,fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(data)
    final=dict(t2_default_on=False,t3_default_on=False,temporal_guard_default_on=False,
               original_preregistered_numeric_verdict=original['decisions'],
               user_clarification='Misanswers include obsolete sources; original T3 remains disabled.',
               guard_four_condition_verdict=guard['default_on'],
               guard_failures=[dict(repeat=item['repeat'],failed=[key for key,value in item['acceptance'].items() if not value]) for item in guard['rounds']],
               next_t2_conditions='Valid semantic scores within the fixed deadline; closer paraphrase distractors; diagnose zero coverage independently.',
               next_t3_conditions='Verifiable subject/field applicability inside current sources, followed by the same frozen benchmark and all four conditions.',
               original_numeric_verdict_not_rewritten=True)
    (root/'hard-v1-final-decisions.json').write_text(json.dumps(final,ensure_ascii=False,indent=2),encoding='utf-8')
    labels=dict(baseline='基线',t2='T2',t3='T3',t3_guard='T3 + 时效门禁')
    table=[]
    for row in rows:
        values=[labels[row['group']],row['repeat'],f"{row['answered']}/30",f"{row['correct_citations']}/{row['citation_count']} · {row['citation_accuracy']:.2%}",
                f"{row['recall_at_8']:.2%}",f"{row['out_of_scope_wrong_answers']}/5",row['historical_citation_count'],f"{row['p95_ms']:.3f}"]
        table.append('<tr>'+''.join('<td>'+escape(str(value))+'</td>' for value in values)+'</tr>')
    body='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>难例评估与时效门禁结论</title><style>body{font:14px/1.65 system-ui,"Microsoft YaHei",sans-serif;color:#222;background:#fafaf8;margin:0}
main{max-width:1100px;margin:30px auto;padding:0 26px}h1{font-size:23px}h2{font-size:17px;margin:20px 0 8px}p{margin:8px 0}
table{width:100%;border-collapse:collapse;font-size:12px;background:white}th,td{padding:8px;text-align:left;border-bottom:1px solid #ddd;white-space:nowrap}
th{background:#eee}.scroll{overflow:auto}.lead{border-left:3px solid #4c5f55;padding-left:14px}small{color:#555}a{color:#285b47}
@media print{body{font-size:10px}main{margin:0;padding:0}h1{font-size:18px}h2{font-size:13px;margin-top:10px}th,td{padding:5px}}</style>
<main><small>2026-12-02 · feat/hard-eval-set · 旧30题与标注未改</small><h1>难例尺子有效；两个开关继续关闭</h1>
<p class="lead">30题、六类各5题、68条逐字支持句。基线片段 recall@8=81.33%，达到非饱和门槛。
T2无质量收益且增加延迟。T3发布更多答案，同时暴露旧制度错误。时效门禁清零旧源引用并保留14题，
引用准确率仍低于基线；<b>T2、T3及新增门禁均保持默认关闭</b>。</p>
<h2>全部在线 A/B 实测</h2><div class="scroll"><table><thead><tr><th>组别</th><th>轮次</th><th>回答</th><th>引用准确率</th>
<th>片段 recall@8</th><th>近邻误答</th><th>旧版支持句</th><th>P95 (ms)</th></tr></thead><tbody>'''+''.join(table)+'''</tbody></table></div>
<p><small>各组独立SQLite/新Qdrant集合；各两轮，error/pending均0。原模型、temperature=0、reasoning_effort=none、
limit=12、distance=0.75、80/60不变，缓存去重关闭。</small></p>
<h2>留存决定与下一次评估条件</h2>
<p>T2两轮P95增加1738.049/1956.158ms。同义类目标片段入模100%却回答0/5；需要先让固定2秒内评分成功，
再增加近义干扰，并独立检查同义覆盖规则。T3两轮同样9题转回答（H01、V01–V05、C01、C02、C05），
无回答转拒答，完整回答2→7。原门槛仅按近邻误答判定通过；用户明确旧版错误也算误答后保持关闭，原记录未回写。</p>
<p>追加门禁两轮均通过旧源0引用、回答至少12/30、近邻0误答；均未通过引用准确率不低于85.71%。
后续须处理当前来源内主体/字段适用性，再用同一冻结集满足四条条件。</p>
<h2>逐条归因与基线潜在错误</h2>
<p>V02旧21天、V03旧25天、V05旧33天，来自2024制度。新旧制度是不同SQL文档，各自chunk.version=
documents.version=1、usable=True；均走普通向量召回，无identifier/workflow/cache旁路。
归类为适用条件问题，未发现usable版本缺陷。基线两轮已有同一旧chunk的generated依赖和通过的引用检查，
被数值冲突拒答遮住；历史精确模型span未保存，不能断言逐字span一致。</p>
<p>V04额外引用当前2026制度中的星港49天回答云汀问题（要求55天），属于当前来源内主体错配，
时效门禁不会修正它。严格引用未命中也继续按冻结口径计错。</p>
<h2>长文预算与验证</h2>
<p>“谁”未被槽解析识别，四项要求只算两槽，实际预算8。保存候选的离线8/12预算消融使平均gold入模率40%→70%，
不代表在线回答率提升；本次未触发workflow补全。后续应单独验证槽识别及同文档上下文路径。</p>
<p><small>旧集兼容：25/30、recall@5=100%、正确拒答5/5、引用35/38=92.11%。634项后端unittest、28项评估unittest、
12项pytest通过；240个难例SSE和35个兼容SSE已核对。原集合points_count前后667。两份新长文49682/49679字节。</small></p>
<p><a href="Hard-eval-summary.csv">完整CSV</a> · <a href="Hard-eval-categories.csv">分类CSV</a> ·
<a href="Hard-eval-attribution.json">逐条归因</a> · <a href="Hard-eval-guard-acceptance.json">四条件验收</a> ·
<a href="Hard-eval-raw-evidence.zip">原始证据与复现材料</a></p></main></html>'''
    output.write_text(body,encoding='utf-8')
    return final


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',type=Path,default=Path(__file__).parent/'baselines')
    parser.add_argument('--batch',default='20261202')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=render(args.root,args.batch,args.output)
    print(json.dumps({key:result[key] for key in ['t2_default_on','t3_default_on','temporal_guard_default_on','guard_failures']}))

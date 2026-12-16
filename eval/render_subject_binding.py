"""Render the saved decision and case-level evidence without rescoring it."""
import argparse
import html
import json
from pathlib import Path


def esc(value):
    return html.escape(str(value))


def render(analysis,audit,destination):
    groups=analysis['groups']
    summary=[]
    for group,runs in groups.items():
        for repeat,metric in enumerate(runs,1):
            summary.append('<tr>'+''.join('<td>'+esc(value)+'</td>' for value in [
                group,repeat,metric['answered'],metric['complete_answers'],
                f"{metric['correct_citations']}/{metric['citation_count']}",
                round(metric['errors_per_answer'],6) if metric['errors_per_answer'] is not None else 'null',
                metric['subject_mismatches'],metric['out_of_scope_wrong_answers'],metric['multi_version_answered'],metric['p95_ms']])+'</tr>')
    gates=[]
    for section in ['hard_gates','old_gates']:
        for row in analysis[section]:
            failures=[key for key,value in row.items() if value is False and key!='passed']
            gates.append('<li>'+esc(section)+' · 第'+str(row['repeat'])+'轮：'+('通过' if row['passed'] else '未通过：'+esc('；'.join(failures)))+'</li>')
    cases=[]
    for row in analysis['case_changes']:
        quotes=[]
        dataset='enterprise-eval-hard-v1' if row['dataset']=='C' else 'enterprise-eval-30-v2'
        from subject_binding_metrics import citation_key
        for cite in row['after_citations']:
            entry=audit['citations'][citation_key(dataset,row['id'],cite)]
            quotes.append('<blockquote>'+esc(cite['excerpt'])+'</blockquote><small>'+esc(entry['evidence'])+'</small>')
        cases.append('<details><summary>'+esc(f"{row['dataset']} / r{row['repeat']} / {row['id']}：{row['before']} → {row['after']}")+
                     '</summary><p>'+esc(row['question'])+'</p>'+''.join(quotes)+'</details>')
    text='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>主体绑定冻结验收</title><style>body{font:15px/1.6 system-ui,sans-serif;max-width:1200px;margin:30px auto;padding:0 20px;color:#222}h1{font-size:24px}h2{font-size:19px;margin-top:28px}table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:7px;border-bottom:1px solid #ddd;text-align:left}details{border-bottom:1px solid #ddd;padding:8px 0}summary{cursor:pointer}small{color:#555}blockquote{white-space:pre-wrap;margin:8px 14px}.scroll{overflow:auto}</style>
<h1>主体绑定：冻结题集验收</h1>'''
    text+='<p>批次 '+esc(analysis['batch'])+'；预注册 7aba99b；开关默认 false。'+('全部准入通过。' if analysis['all_gates_pass'] else '未满足全部准入条件，不作为可开启版本交付。')+'</p>'
    text+='<p>原评分、题集和模型参数未改。C0/C1 为难例关闭/开启；O0/O1 为旧30题关闭/开启，各两轮。完整答案为 null 表示旧评估器没有这个指标，没有以新指标替代旧评分。</p>'
    old_mismatches=sorted({entry['case_id'] for run in groups['O1'] for entry in run['subject_mismatch_evidence']})
    if old_mismatches:
        text+='<p>保留问题：旧题 '+esc('、'.join(old_mismatches))+' 仍有主体/适用性错引，详见逐题审计；表中旧题错配数没有排除。“难例主体错配为0”不代表旧题或任意未知问题均已修复。</p>'
    lost=sorted({row['id'] for row in analysis['case_changes'] if row['dataset']=='C' and row['before']=='answer' and row['after']!='answer'})
    text+='<p>难例 answer→refuse：'+esc('、'.join(lost) or '无')+'。单独列出，不能将整题拒答称为已经补齐正确证据。</p>'
    text+='<h2>实跑汇总</h2><div class="scroll"><table><thead><tr>'+''.join('<th>'+v+'</th>' for v in ['组','轮','回答','完整答案','正确/总引用','题均误引','主体错配','库外误答','V01–V05回答','P95(ms)'])+'</tr></thead><tbody>'+''.join(summary)+'</tbody></table></div>'
    text+='<h2>事前门槛逐轮判定</h2><ul>'+''.join(gates)+'</ul>'
    text+='<h2>逐题重复性</h2><p>'+esc(json.dumps(analysis['jitter'],ensure_ascii=False))+'</p>'
    text+='<p>核验 '+str(analysis['verified_sse'])+' 条评分题 SSE、'+str(analysis['verified_anchor_sse'])+' 条追问锚点 SSE、'+str(analysis['verified_published_sources'])+' 条发布引用的SQL原文。所有原始数据及失败迭代另存，未按结果补跑挑选轮次。</p>'
    text+='<h2>配对逐题清单与源文审计</h2>'+''.join(cases)
    text+='<p>主体错配逐条依据提问、源文locator及章节判定，不使用运行时bound/unbound当正确性oracle。unknown不自动计作已确认错配，原引用错误仍完整计入题均误引。</p></html>'
    destination.write_text(text,encoding='utf8')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--analysis',type=Path,required=True)
    parser.add_argument('--audit',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    render(json.loads(args.analysis.read_text(encoding='utf8')),json.loads(args.audit.read_text(encoding='utf8')),args.output)

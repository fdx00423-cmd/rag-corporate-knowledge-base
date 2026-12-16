"""Render a portable A/B table and complete per-case comparison from frozen runs."""
import argparse
from html import escape
import json
from pathlib import Path

from summarize_deep_optimization import compare_cases, summarize


def render(root):
    rows = summarize(root)
    assert len(rows) == 12
    lookup = {row['run']: row for row in rows}
    body = []
    for row in rows:
        task, mode, repeat = row['run'].split('-')
        before = lookup[f'{task}-off-{repeat}']
        delta = row['p95_ms'] - before['p95_ms']
        values = [task.upper(), '关闭/原始' if mode == 'off' else '开启/优化', repeat[1:],
                  f"{row['answered']}/30 · {row['answer_rate']:.2%}",
                  f"{row['correct_citations']}/{row['citation_count']} · {row['citation_accuracy']:.2%}",
                  f"{row['out_of_scope_wrong_answers']}/5", f"{row['recall_at_5']:.2%}",
                  row['citation_count'], f"{row['p95_ms']:.3f}", f'{delta:+.3f}' if mode == 'on' else '—']
        body.append('<tr>' + ''.join('<td>' + escape(str(value)) + '</td>' for value in values) + '</tr>')
    comparisons = compare_cases(root)
    transitions = []
    for comparison in comparisons:
        show = lambda key: '、'.join(comparison[key]) or '无'
        transitions.append(f"<li>{comparison['task'].upper()} 第 {comparison['repeat']} 轮："
                           f"拒答→回答：{show('refuse_to_answer')}；回答→拒答：{show('answer_to_refuse')}；"
                           f"其他处置变化：{show('other_action_changes')}。</li>")
    paired = [item for item in comparisons if item['task'] == 't3']
    per_case = []
    labels = dict(answer='回答', refuse='拒答', clarify='澄清')
    for first, second in zip(paired[0]['cases'], paired[1]['cases']):
        assert first['id'] == second['id']
        values = [first['id']]
        for case in (first, second):
            values += [f"{labels.get(case['off_action'], case['off_action'])} → {labels.get(case['on_action'], case['on_action'])}",
                       f"{case['off_score']:.2f} → {case['on_score']:.2f}"]
        coverage = first['on_coverage']
        policy = first['on_gate_policy']
        values += [f"{coverage['covered_slots']}/{coverage['requested_slots']}",
                   '、'.join(policy['hard'] + policy['escalated']) or ('软门禁' if policy['soft'] else '无')]
        per_case.append('<tr>' + ''.join('<td>' + escape(str(value)) + '</td>' for value in values) + '</tr>')
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>RAG 三项优化 A/B 实测</title>
<style>body{font:15px/1.7 system-ui,"Microsoft YaHei",sans-serif;color:#222;background:#fafaf8;margin:0}
main{max-width:1260px;margin:44px auto;padding:0 28px}h1{font-size:26px}h2{font-size:20px;margin-top:36px}
p,li{max-width:1050px}small{color:#555}table{border-collapse:collapse;width:100%;font-size:13px;background:white}
th,td{padding:10px 12px;text-align:left;white-space:nowrap;border-bottom:1px solid #ddd}th{background:#eee}
.scroll{overflow:auto}tr:nth-child(4n){border-bottom:2px solid #aaa}.summary{border-left:3px solid #48645a;padding-left:18px}
code{font-size:13px}a{color:#285b47}@media print{main{margin:0;padding:0}table{font-size:10px}th,td{padding:5px}}</style>
<main><small>2026-12-02 · fix/targeted-eight-20261130 · 12 轮真实模型评估</small>
<h1>企业知识库 RAG：三项优化实测</h1>
<div class="summary"><p><b>T1 达到预期。</b>两轮回答均由 23/30 提升至 25/30；引用由 30/34 提升至 37/41。
<b>T2 未证实质量收益且延迟恶化。</b>P95 增加 1825.583 / 1960.373ms，保持默认关闭。
<b>T3 未测出处置收益。</b>两轮均无拒答/回答互换，保持默认关闭。所有轮次库外误答均为 0/5。</p></div>
<h2>A/B 对照表</h2><p>每个实验组使用独立新建夹具；每组两轮，30 道末轮计分，另有 5 个追问首轮。
T2 的两态均包含 T1；T3 的两态均包含 T1 且 T2 关闭。T1 关闭表示改动前原始实现。</p>
<div class="scroll"><table><thead><tr><th>优化</th><th>状态</th><th>轮次</th><th>回答率</th><th>引用准确率</th>
<th>库外误答</th><th>recall@5</th><th>发布引用条数</th><th>P95 (ms)</th><th>配对 ΔP95 (ms)</th></tr></thead>
<tbody>''' + ''.join(body) + '''</tbody></table></div>
<p><small>所有轮次 error=0、pending=0，库外正确拒答 5/5。P95 按 30 个末轮的最近秩第 29 个计算，
保留首请求耗时。引用准确率沿用冻结人工标注和原文核验；不可把本机 30 题结论外推为生产标定。</small></p>
<h2>逐题变化清单</h2><ul>''' + ''.join(transitions) + '''</ul>
<p>T3 的 X05、D01 两轮均覆盖 1/1 个请求槽，分别由 74.29→75.36、71.95→78.58 分，仍为回答；
没有触发“覆盖为 0”或“至少两个明确子问题未覆盖”的例外。当前固定集在 T1 后已回答所有 25 道正例，
因此无法用回答率证明 T3 的软门禁收益，仍需独立业务反馈标定。</p>
<details open><summary>T3 全部 30 题对照（含原分→新分）</summary><div class="scroll"><table><thead><tr>
<th>题号</th><th>第 1 轮处置</th><th>第 1 轮分数</th><th>第 2 轮处置</th><th>第 2 轮分数</th>
<th>开启态覆盖槽数（第1轮）</th><th>硬拦截原因（第1轮）</th></tr></thead><tbody>''' + ''.join(per_case) + '''</tbody></table></div></details>
<h2>规则与限制</h2>
<p>T1 保留逐句选项和整段原文选项，按 requested_slots 将 stream 证据预算从 8 扩展至最多 12。
T2 使用相同 chat 模型评分，融合 max(词面分, 0.5×词面分+0.5×语义分)，失败或不合规 JSON 整批回退。
70 个开启态请求的重排顺序和分数与关闭态完全相同；语义阶段耗时 min/median/max 为
2000.338/2008.486/2015.422ms，符合超时回退表现。未保存 provider 状态，不能逐次断言超时。
第二轮少一条未命中引用不能归功于重排。</p>
<p>T3 使用按独立证据条数加权的均值，重复引用同一 chunk 不增加权重，最弱分单独告警。
软门禁保留 raw_score、等级封顶 medium，不额外扣覆盖分；覆盖为 0 或至少两个子问题未覆盖时硬拦截。
missing_evidence / invalid_citation 保持硬拦截；证据硬门禁优先于澄清，无硬门禁时 ambiguous_query 独立澄清。
规则版本为 confidence-v11-tiered-evidence-mean，关闭态保留 v10，旧事件不重算，两态缓存隔离。</p>
<h2>复现与检查</h2>
<p>固定模型 qwen3.5:4b，embedding qwen3-embedding:0.6b；temperature=0、CHAT_REASONING_EFFORT=none、
limit=12、RAG_MAX_DISTANCE=0.75、阈值80/60；KB_CACHE_ENABLED=false、KB_DEDUP_ENABLED=false。
每组单 Uvicorn worker，111 篇全部 ready 后运行。未改授权、距离适配、point ID 或评估标注。</p>
<p>最终全量 unittest 和 pytest 结果见仓库 eval/README.md。离线核对 12 轮、360 道计分题和 420 个原始 SSE 的
SHA-256、冻结标注、重算指标、阈值与规则版本；420 个事件用最终处置策略重放一致。
与原始 6a08427 的实际函数比较：500 组重排、6000 个候选以及 500 组置信度，关闭态字段与数值完全一致。</p>
<p>仓库脚本：<code>eval/run_deep_optimization.py &lt;新组名&gt; [--semantic|--v2]</code>；
<code>eval/summarize_deep_optimization.py --output &lt;CSV&gt; --cases-output &lt;JSON&gt;</code>；
<code>eval/verify_deep_optimization.py --output &lt;JSON&gt;</code>；
<code>eval/check_deep_optimization_compatibility.py --output &lt;JSON&gt;</code>。
原始结果保存在 <code>eval/baselines/deep-optimization-*</code>，含 results.json 与 SSE。</p>
</main></html>'''


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).parent / 'baselines')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(render(args.root), encoding='utf-8')
    print(str(args.output))

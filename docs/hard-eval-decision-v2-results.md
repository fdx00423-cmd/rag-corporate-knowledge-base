# Hard eval decision v2 — 一页结论

事前口径为 be5c82c 的 hard-eval-decision-v2.md，早于全部实验；本结论只使用v2口径。
旧口径与旧结论保留不回写。冻结难例SHA b05a1def…、旧30题、模型参数均未改。
六组独立数据库/集合，各两轮，共360道实跑；原文与结果核验记录在 decision-v2-verification.json。

## A：T3+时效门禁默认启用组合

两轮逐轮配对均通过四项条件：旧源引用0、近邻误答0、完整答案7≥2，
题均误引6/14=0.42857142857142855 ≤ (2/5)×1.10=0.44。
基线两轮均回答5题、误引2条；组合两轮均回答14题、误引6条。answer_gain均+9，仅作记录。
新请求默认 KB_CONFIDENCE_V2_ENABLED=true、KB_TEMPORAL_PUBLICATION_GUARD_ENABLED=true。
不单独推荐无guard的T3；旧事件与旧检查点不重算。未以旧的总引用准确率条件再次否决。
逐类变化两轮相同：多跳回答4→5、误引2→2；复合回答1→4、误引0→3；多版本回答0→5、
误引0→1；其余三类回答均0。复合类退化没有隐藏，未添加事后类别否决条件。
A逐类完整指标额外保留于 decision-v2-t3-categories.csv。

## B：T1两个默认值均保留true

G0/G1/G2/G3按关闭全部/仅段落/仅动态/全开运行。每类两轮的回答数均相同：
长文0/5、多跳4/5、近邻0/5、同义0/5、多版本0/5、复合1/5。
四组长文gold_in_model均40%，复合均73.33%，不存在稳定G0优势。
每类完整答案差异至多1题：G3第2轮多跳完整答案为2，其余组/轮为1。
所以按预注册规则保持 KB_EVIDENCE_PARAGRAPH_OPTIONS=true、KB_EVIDENCE_DYNAMIC_BUDGET=true，
结论是“难例集上无法区分（题数口径）”，不能宣称本轮证实T1质量收益。
全部七项逐类指标及P95见 decision-v2-t1-categories.csv，不用总体平均替代逐类证据。

## 重复性与未修复问题

A_BASE、A_GUARD、G0、G1、G2均30/30逐题结果与证据状态一致；G3为28/30。
G3的L04仅置信信号变化，仍拒答；H04仍回答，引用/完整性变化，总完整答案2→3。
所有变化在 decision-v2-analysis.json 与 decision-v2-case-inventory.csv，不覆盖失败或波动结果。

HE-001旧源适用性及HE-002当前来源主体错配单独登记于 hard-eval-applicability-issues.md，
没有修复。V04按冻结文件为星港49天与云汀55天，未按提示中的近似名称/数值改gold。
启用组合代表通过指定的新口径，不表示主体错配已经消失。

640项后端unittest、32项评估unittest、12项pytest通过。旧断言全部保留；验证旧模式的
fixture现在显式关闭T3/guard，另增新请求默认v12及缓存复用、旧检查点兼容测试。

复现时依次执行 `.venv/Scripts/python.exe -B eval/run_decision_v2.py <组名> --batch <新标签>`，
组名为A_BASE、A_GUARD、G0、G1、G2、G3，各自自动两轮且拒绝覆盖。
随后运行 `eval/decision_v2.py --batch <标签> --output <JSON>` 与
`eval/verify_decision_v2.py --batch <标签> --output <JSON>`；事前口径文件保持原字节。

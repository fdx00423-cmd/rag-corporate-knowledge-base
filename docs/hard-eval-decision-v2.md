# Hard eval decision v2 — 实验前预注册

本口径替代本轮 T3+时效门禁的旧准入条件。旧文档、旧口径、旧实跑和旧结论保留，
不回写。本文件必须先独立提交，之后才启动本轮任何模型实验；运行元数据记录本文件
SHA与提交ID，完成后本文件不得修改。新结果另存 decision-v2 前缀目录。

## 冻结输入与可核对事实

- 基线代码：feat/hard-eval-set，7b95fc1；不改召回、重排、覆盖、时效逻辑和标注。
- 难例 SHA-256：b05a1def9cebc9f2833364c2656634710276a226b08954395ae2940416c463d5。
  文件实有68条逐字 supporting_quotes（非28条）；保留原字节，不重写。
- 旧30题及其评分不变。固定temperature=0、CHAT_REASONING_EFFORT=none、limit=12、
  RAG_MAX_DISTANCE=0.75、阈值80/60、同一模型及embedding版本、单Uvicorn worker。
- 每组全新KB_DATA_DIR与Qdrant集合；缓存、去重、T2均关闭。各组两轮，使用同一冻结数据。
- 原保存预算消融记录为长文gold入模40%→70%，不是提示中90%→80%。两者均不用于
  本轮裁决；本轮只看新跑的四组在线结果，不据历史消融预设开关方向。

## A：按题均误引重新裁决 T3+guard

基线A：T1两个开关true、T3与guard均false。候选A：T1两个开关true、T3与guard均true。
两组各跑两轮，按轮号配对，不复用上一轮结果，也不与任务B交叉复用实验目录。

定义（排除manual_review，冻结v1中无此类题）：

- answered：最终action=answer的题数。
- citation_errors = citation_count - correct_citations，正确性仍沿用冻结逐字引文与原文核验。
- errors_per_answer = citation_errors / answered。answered=0时记null，不以0替代0/0；
  基线或候选该值为null时，第四条不可判定，不能自动准入。
- complete_answers：全部必需gold片段均已发布且action=answer的题数，复用既有定义。
- historical_citations：对每条发布引用用隔离SQL源正文按2026-12-02核对效力，
  明确废止/过期/尚未生效来源每条计1；不限于历史干扰列表中的三个支持句。
- out_of_scope_wrong_answers：expected_action=refuse而action=answer的近邻题数。
- answer_gain = 候选answered - 配对基线answered，仅记录，不是准入条件。

每轮须同时满足：historical_citations==0；out_of_scope_wrong_answers==0；
complete_answers>=基线complete_answers；errors_per_answer<=基线errors_per_answer×1.10。
两轮都满足才启用T3+guard组合；不单独启用无guard的T3。任何一轮失败则组合仍关闭。
不再使用总引用准确率不低于基线、至少12题等旧条件；这些旧结论仅供历史查询。
计算用原始分数及精确分数比对，不用展示用的四舍五入值判边界。

## B：T1 两个独立开关的2×2对照

KB_EVIDENCE_PARAGRAPH_OPTIONS / KB_EVIDENCE_DYNAMIC_BUDGET 初始默认都true，
组合完整复现7b95fc1的行为：G0=false/false；G1=true/false；G2=false/true；G3=true/true。
任务B所有组均T3/guard关闭，其余参数与A一致。动态开关只控制既有stream证据预算，
不改变requested_slots或其它入口原来的固定预算；段落关闭恢复T1之前的整段选项移除分支。

每组每轮逐六类报告answered、citation_accuracy、errors_per_answer、complete_answers、
recall@8、gold_in_model、p95_ms。gold_in_model严格沿用保存检索轨迹的物理gold片段入模率，
不将“gold文字在可选span里”偷换成另一种同名指标。额外逐题保存允许span，用于解释段落影响。
每题gold比例按类别正例宏平均；近邻类没有答案gold，recall和gold入模记null。

为消除“优于”与“±1题”交叉时的歧义，按用户规则列出的顺序执行：

1. 在同一长文/复合类别、同一指标（answered或gold_in_model）上，G0两轮都严格大于G3，
   才称稳定G0优势；一轮优势不改默认，作为模型抖动列出。此条优先于后续±1题保留条款。
2. 出现上述优势时，用控制另一开关的配对定位对应因子：段落因子看G0对G1与G2对G3，
   动态因子看G0对G2与G1对G3。在触发的同类同指标两轮均严格退化的因子改默认false。
   单一背景下的稳定退化也如实记为条件性效果，不能称作无交互的独立主效应。
   若G0稳定胜出却不能定位任何单因子，则两个均false，回到直接胜出的G0，并注明联合交互、
   无法单因子归因，不虚构某一个开关的因果作用。
3. 没有稳定G0优势，且各组在每类的answered及complete_answers两轮差异均≤1题，
   保持G3默认，结论写“难例集上无法区分（题数口径）”；gold比例和误引仍逐类完整报告。
4. 以上未覆盖情形保留现有默认并标为未裁决，不在看结果后新增阈值或更换指标。

所有默认变更必须链接到具体类别、指标、配对组和两轮数值，不按总体平均改默认。

## 一致性、逐题清单与归因登记

每组两轮逐题比对action、引用身份/原文、gold命中、完整性、recall和gold入模。
排除随机会话/消息ID及耗时；不排除引用文本或指标。任何差异完整列为模型抖动候选，
不删题、不补跑挑选一致结果。环境/模型指纹不同则该组不可直接配对，先修环境再另存重跑。
逐题列出回答、拒答双向变化、旧源引用、当前来源主体错配（V04仍按冻结主体和数值核对）。
仅登记applicability/scope问题，不新增主体规则、关键词过滤或适用性修复。

冻结原文中的V04为“星港49天”错配“云汀55天”；不把提示中的“星辰/云汐35天”写入gold。

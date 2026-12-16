# Subject binding — 实验前预注册

基线为 fix/hard-eval-decisions 的 3be20632aa61b03d7add7b868e7af4665a963dfa。
无关的五个未提交文件已单独 stash；开始前 git status --short 为空，tracked 内容与基线一致。
本文件先独立提交，早于任何实现与本轮模型实验；提交后不回写口径。旧结论保留不改写。

## 冻结输入与实验

难例文件 SHA256 固定为 b05a1def9cebc9f2833364c2656634710276a226b08954395ae2940416c463d5，
旧30题同样冻结；支持句、字段、主体及数值一律以冻结文件为准。
temperature=0，CHAT_REASONING_EFFORT=none，limit=12，RAG_MAX_DISTANCE=0.75，阈值80/60。
单Uvicorn worker；授权仅 SQL access.predicate，距离与point ID规则不改。

C0：T3、时效门禁、两个T1开关均开启，T2关闭，主体绑定关闭。
C1：与C0相同，仅 KB_SUBJECT_BINDING_ENABLED=true。
难例C0/C1各两轮；旧题集另跑主体关闭/开启各两轮，配对核对新增拒答。
每组使用全新KB_DATA_DIR及独立Qdrant集合，缓存与去重关闭。
按轮号配对，不挑选补跑；模型及embedding指纹不一致则记录环境失配，另存重跑。
原始结果/SSE、环境、代码指纹、题集SHA和本口径提交/SHA全部保留。

## 指标（沿用decision-v2）

- answered：最终action=answer题数。
- complete_answers：最终回答且全部必需gold片段均已发布的题数，沿用原评估器。
- citation_errors=citation_count-correct_citations；errors_per_answer=citation_errors/answered。
  answered=0记null，不将其当作零误引通过。
- out_of_scope_wrong_answers：expected_action=refuse但最终answer的题数。
- subject_mismatches：发布引用绑定主体与该明确子问题被问主体不一致的引用条数。
  按冻结问题/源正文逐条核对，保存题号、源文档/片段、发布原句、所问主体、实际主体和判据；
  不用实现自己的三态结果充当正确性标注，不以答案数字反推主体。
- multi_version_answered：V01–V05最终answer题数。
- p95_ms：原评估器全部题请求时延P95，C1减同轮C0，不扣除负差值。

## 难例准入：两轮均须同时满足六项

1. subject_mismatches == 0。
2. out_of_scope_wrong_answers == 0。
3. multi_version_answered >= 5。
4. answered >= 12（共30题）。
5. errors_per_answer <= 0.4286（按原始分数与精确十进制上界比较，不先四舍五入）。
6. p95_ms相对同轮C0增加 <= 300 ms。

**如果V01–V05被重新拒答，即使误引降到0也判失败**，因为它抵消了已通过验证的T3收益。
同时报告complete_answers、总引用准确率、旧源引用、每类结果，不添加事后准入条件。
三条复合类误引及V04主体错配逐条展示是否消失；消失区分纠正选证与整题拒答。
列出所有answer→refuse和refuse→answer，两轮不一致项全部披露。

## 旧30题非回归

主体开启两轮均须answered>=25、citation_accuracy>=0.9211、库外5题正确拒答5/5，
且相对同轮主体关闭无新增answer→refuse。关闭组本身若未达到冻结参考须如实报告基线漂移，
不得改题、改参数或放宽门槛。沿用相同引用/完整性评分，不引入新评分替代旧指标。

## 实现及留存边界

开关默认false；关闭时完整复现3be2063行为。unknown不拦截、问题无可识别主体不干预。
选择阶段按同字段优先bound，unbound保留备选；门禁只在存在bound而所选同字段引用全为
unbound时走既有低置信处置，不新增动作，不把主体必须出现在span中作为必要条件。
段落回指可继承章节；表格按行；问题回指沿用当前上下文继承。
不引入外部词典、题号/文档名特例或硬编码主体名单，不用数字反推主体。
本轮交付保持开关默认false，是否达到全部准入条件单独裁决，不自动将实验成功等同上线。

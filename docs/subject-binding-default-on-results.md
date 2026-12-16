# 主体绑定默认开启复验：20261202-default-on

分支：`feat/subject-binding-default-on`，起点 `1ee14a5`。
人工上线决定先提交为 `278e9cf`；默认值及测试调整随后独立提交为 `5faa8f8`。
上线理由、C05代价、HE-001/HE-002/F04未解决项、监控与回滚见 `subject-binding-rollout.md`。
本文件记录独立批次实测，不改写此前实验结论或预注册。

## 结论与限制

代码默认已开启，显式false的关闭路径保留。666项后端及37项评估测试全过。
默认难例两轮均回答13/30、主体错配0、近邻误答0、多版本回答5/5、题均误引2/13；
完整答案两轮均为8，上一批C1为9。差异题H04属于 `1ee14a5` 已登记的选句/完整性抖动，逐题证据如下。
因此精确数字复现检查保留 `all_checks_pass=false`，没有把8写成9或放宽检查。
用户完成标准允许已登记模型抖动；本次按该既定例外披露H04，不能称为无差异复现。

旧集两轮均通过原四项非回归，且相对上一批开启态同样无新增answer→refuse。
显式关闭一轮的逐题动作、发布引用、完整性、召回、入模、覆盖及置信信号均与上一批C0一致。
本轮C1与O1各自两轮之间，以上逐题签名差异均为空。

## 全量单测

后端：在backend目录执行 `..\.venv\Scripts\python.exe -m unittest discover -s tests`，666项，OK。
评估：在仓库目录执行 `.venv\Scripts\python.exe -m unittest discover -s eval/tests`，37项，OK。
原始日志及SHA见 `eval/baselines/subject-binding-20261202-default-on-{backend,eval}-unittest.log`
及同前缀 `-validation.json`。

仅将依赖旧关闭状态的测试改为显式false；保留全部原断言、全部测试。
原主体测试中增加无环境变量时默认开启的断言，以及开启→关闭→开启的真实HTTP缓存隔离验证。
`confidence.Settings` 构造器的缺失字段仍恢复为false，这是历史checkpoint的兼容语义；
新请求的 `Settings.from_env()` 与检索/选证读取的运行时默认均为true。

## 难例两轮：默认配置

两轮均未传主体绑定、T1、T2、T3或时效功能开关环境变量；脚本先移除继承的覆盖值，
再记录 `settings` 中的null和 `effective_features` 中实际生效的true/false。
缓存与去重按任务要求显式false，其他冻结参数不变。
SQL置信事件均记录 `confidence-v13-subject-binding` 及主体绑定true，证明默认值实际生效。

第1/2轮均为：回答13、拒答17、完整答案8、正确引用25/27、误引2、
引用准确率 `0.9259259259259259`、题均误引 `0.15384615384615385`、主体错配0、近邻误答0、
V01–V05全部回答5/5、旧源引用0。所有边界按原始分数比较。
原六项条件相对对应历史C0参考均通过；这不是重新构造了两轮新C0配对实验。

### H04：已登记的完整性波动

题目：“计划请假须提前几个工作日发起？请假交接包括哪些事项？转岗时系统和文档权限怎样处理？”

上一批C1两轮均发布4条引用；本轮两轮均发布其中3条，仍answer。
本轮缺少的有效引用是：“离职或转岗须重新核定系统及文档权限。”
原有附加误引“员工转岗由管理员更新部门，旧登录失效后重新登录。”仍存在、仍计误引，未改标注。
H04完整性由true变false，要点覆盖由1.0变 `0.6666666666666666`。
整集完整答案由9变8，正确引用由26变25、总引用由28变27，误引总数仍为2。

`1ee14a5:docs/subject-binding-results.md` 已登记“与冻结参考的H04选句/完整性波动”。
本轮逐轮离线重建后，上一批显式true、本轮不设开关、本轮显式true三者的检索结果、模型指纹及
prompt/schema均一致，输入SHA256均为 `de95d215e480008ffe9b115e67bacfd9970feaa0f70c002110a7463e580b581b`。
这支持生成选句波动的归因，排除了默认值未生效、功能环境变量残留和本题生成输入改变。
原始前后引用、注册来源、模型指纹及重建证据见同批次 `-generation-drift.json`。
没有为获取9个完整答案而补跑、挑轮或改参数。

### L01/L04/L05：内部信号差异，逐题披露

这三题两轮相对上一批C1，最终均仍refuse、无发布引用、完整性及所有集级验收指标不变。
但内部置信信号并非完全一致，保留于 `-analysis.json` 的 `changes_vs_previous`：

- L01：重复句的内部chunk归属变化，关联retrieval/rerank证据数量、分数、最弱片段等信号变化。
- L04：与L01相同类型的重复句归属及retrieval/rerank信号变化。
- L05：拒答前的subject_binding selected证据列表变化。

这三题也已逐轮重建，上一批、本轮默认、本轮显式true的prompt/schema、检索和模型指纹一致。
它们此前没有按具体题号登记为抖动例外；本轮完整披露，不把它们新增成准入豁免项，
也不声称全部内部信号精确复现。输出验收指标的唯一偏差题仍为已登记H04。

## 旧集两轮：默认配置

两轮均回答25/30、正确引用36/38，原始准确率 `0.9473684210526315 >= 0.9211`，
库外正确拒答5/5，无新增answer→refuse。逐题签名与上一批O1完全一致，旧题F04仍有既有错引。
非回归同时与上一批同轮O0及O1核对；本次没有另跑旧集关闭组，不将历史O0称为新配对批次。

## 显式关闭一轮

除 `KB_SUBJECT_BINDING_ENABLED=false` 外使用相同默认配置；SQL事件为
`confidence-v12-temporal-publication`，主体绑定字段按关闭态省略。
回答14/30、完整答案8、引用正确26/32、准确率0.8125、误引6、主体错配4、近邻误答0、
多版本回答5/5、题均误引 `0.42857142857142855`，逐题签名与上一批C0第1轮完全一致。
C05在关闭态仍answer，开启态两轮均refuse，符合人工接受的代价，没有新增动作变化。

另以 `eval/check_subject_binding_compatibility.py --baseline 1ee14a5` 对360组候选执行2520次
选证、prompt/schema、置信评估及snapshot等精确比较，全过。结果见 `subject-binding-default-on-off-compatibility.json`。
缓存测试验证两态命名空间不同、切换后不跨态命中、切回后可复用各自缓存。

## P95与重新评估记录

本轮默认C1第1/2轮P95为2441.469 / 2537.772 ms。
相对历史对应C0（复现3be2063关闭行为）2437.5 / 2326.035 ms，差值为3.969 / 211.737 ms，均<=300。
相对历史对应C1则为-147.207 / 200.496 ms。

本轮显式关闭C0的P95为2957.479 ms，相对历史C0第1轮增加519.979 ms，超过300，单列复核。
关闭路径2520次精确比较及本轮逐题结果均一致，因此没有发现关闭逻辑回归；
仅凭本轮时延不能确定漂移原因，也不把该增加归因为主体绑定开销。
默认C1相对本轮这一个C0为-516.010 / -419.707 ms，但这不是两轮新配对结果，
不能用它替代上面相对历史参考的监控比较。上线后继续按裁决文档监控与重新评估。
旧集O1第1/2轮P95为2523.118 / 1326.931 ms，相对历史O1为207.726 / -107.258 ms。

## 独立证据与汇总

本轮独立运行难例2轮、旧集2轮、显式关闭难例1轮，共150条评分请求及10条追问锚点请求。
使用3个全新KB_DATA_DIR及独立Qdrant集合；单Uvicorn worker，进程退出后保留日志。
完整核验150条评分SSE的SHA、10条锚点SSE、162条发布引用的SQL源文、冻结文件及模型/代码指纹。
新conversation ID、SQL事件和采集时间证明请求为本批产生；相同内容的SSE可以有相同SHA，
不能把新数据库里从相同整数起算的message ID误当作复用历史SSE。

以下为同批次 `-summary.csv` 的原始值；空complete_answers表示旧评估器无该指标。

```csv
group,repeat,answered,complete_answers,citation_count,correct_citations,citation_errors,citation_accuracy,errors_per_answer,out_of_scope_wrong_answers,subject_mismatches,multi_version_answered,p95_ms,historical_citations
C1,1,13,8,27,25,2,0.9259259259259259,0.15384615384615385,0,0,5,2441.469,0
C1,2,13,8,27,25,2,0.9259259259259259,0.15384615384615385,0,0,5,2537.772,0
O1,1,25,,38,36,2,0.9473684210526315,0.08,0,1,0,2523.118,0
O1,2,25,,38,36,2,0.9473684210526315,0.08,0,1,0,1326.931,0
C0,1,14,8,32,26,6,0.8125,0.42857142857142855,0,4,5,2957.479,0
```

运行命令（仓库根目录；重跑必须使用新batch，脚本拒绝覆盖现有目录）：

```powershell
.venv\Scripts\python.exe -B eval/run_subject_binding.py C1 --defaults --repeats 2 --batch 20261202-default-on
.venv\Scripts\python.exe -B eval/run_subject_binding.py O1 --defaults --repeats 2 --batch 20261202-default-on
.venv\Scripts\python.exe -B eval/run_subject_binding.py C0 --defaults --repeats 1 --batch 20261202-default-on
.venv\Scripts\python.exe -B eval/check_subject_binding_compatibility.py --baseline 1ee14a5 --output eval/baselines/subject-binding-default-on-off-compatibility.json
.venv\Scripts\python.exe -B eval/subject_binding_default_drift.py
.venv\Scripts\python.exe -B eval/verify_subject_binding_default.py
```

`verify_subject_binding_default.py` 返回成功表示证据校验并生成报告成功；应读取JSON中的检查结果，
不能将进程退出码等同精确复现通过。未知引用缺少独立审计时直接报错，不以运行时绑定器充当正确性标注。
冻结难例SHA仍为 `b05a1def9cebc9f2833364c2656634710276a226b08954395ae2940416c463d5`；
旧30题SHA仍为 `03d26c3285935909690beb759e616a42ec085432681ea925db5842761718323e`。
stash `b80ac0a2747dcd7a1a684b01ccebb1440afcd255` 未动，
`fix/hard-eval-decisions` 仍指向 `3be20632aa61b03d7add7b868e7af4665a963dfa`。

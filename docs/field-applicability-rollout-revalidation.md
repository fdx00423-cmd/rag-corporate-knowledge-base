# 字段默认开启：独立复验记录

本记录使用首个完整采集批次 `rollout-20261203`，判定为**未通过**。没有修改冻结题集、标注、主体绑定或时点适用性实现，没有重跑评分请求以挑选有利结果。

## 顺序与配置

从33afc92切出feat/field-applicability-rollout；先提交人工决定01e0d9f，再提交默认值与回滚测试2e2cbd3，最后提交串行采集/校验入口8807d4e。全部评分请求的应用代码HEAD为8807d4ece431649ee92de29c628f83ec9f1feaf5，运行前及组间工作树均干净，见 [batch.json](../eval/baselines/field-rollout-20261203/batch.json)。

默认态未传任何功能开关环境变量，包括缓存开关。代码默认缓存开启、去重关闭，与历史field-order-v2显式关闭缓存的实验配置存在这一已披露差异。每个默认轮次新建SQL目录和Qdrant集合，避免跨轮复用；评分题与前置请求均未出现缓存命中。保留非开关控制参数：temperature=0、reasoning=none、limit=12、distance=0.75、阈值80/60，以及可重复参考日2026-12-02。实际采集日期为2026-12-03（上海）。模型摘要与field-order-v2一致。

三套题各两轮默认态共160道及10个前置请求；显式false三套各一轮80道及5个前置请求；9868ef9基线再跑80道及5个前置请求。关闭态就绪后、评分前克隆SQL，基线共享该组Qdrant集合；其SQL文档和分块摘要一致。总计320道评分请求、20个前置请求，全部串行。SQL库保留在work/field-rollout-20261203，仓库归档逐题结果、原始SSE、直接读取的confidence_events及SHA清单。

运行前无其他评估/推理任务或GPU计算负载；未触碰既有驻留监测进程。它们的8000端口目标离线，采集窗口内记录的调用均为连接失败，没有发起推理；常驻监测和系统背景活动未暂停，不能称为操作系统完全无负载。见 [预检](../eval/baselines/field-rollout-20261203/collector-preflight.json) 和 [监测观察](../eval/baselines/field-rollout-20261203/ambient-monitor-observations.json)。

## 原始指标与逐题差异

完整指标见 [summary.csv](../eval/baselines/field-rollout-20261203/summary.csv)，比较详情见 [drift.json](../eval/baselines/field-rollout-20261203/drift.json)。浮点展示值未用于门槛，所有引用准确率同时保留整数分子/分母。

- 字段默认两轮均19/20，错字段0，未知字段0，双字段5/5，缺失拒答5/5。与field-order-v2开启态逐题的正文、引文、动作和完整性无差异。FN04仍拒答。P95为1.994300000660587和1.915299999382114 ms。
- 难例第1轮回答13、完整8、误引3、主体错配1；第2轮回答13、完整9、误引3、主体错配1。相对field-order-v2，第1轮差异为H04、C01，第2轮仅C01。H04第1轮少引“离职或转岗须重新核定系统及文档权限。”，完整性由true降为false；第2轮与历史相同。C01两轮均将原第二条VPN段落改为“紧急出差可先留存负责人书面同意，并在返回后2个工作日内补齐申请。”，错用于外出拜访登记，按既有独立审计计1条主体错配。
- 旧集两轮均25/30、37/39（0.9487179487179487），库外拒答5/5、无新增拒答；两轮差异题均为S05、X03、D01。S05仅调换两条正确引用的顺序；X03将正确的合同定稿单句扩为同段完整原文，仍按冻结标注计正确。D01仍回答“发现重复发票号或重复支付凭证时财务如何处理？”，保留正确的暂停核查句，但将疑似篡改票据的处理句换成资料缺失退回句，新增1条误引。F04修复保留；旧S03/F05及难例V02均保留冻结正确引文。

H04的选句/完整性波动已见1ee14a5:docs/subject-binding-results.md；C01的同类出差错引已见57ca9c4:docs/temporal-applicability-decision-v2.md及docs/temporal-applicability-results.md。X03也有历史选句登记。S05、D01未找到对应的事先登记，尤其D01造成质量指标退化，不增设豁免，不将本次失败写成准入通过。

[输入重建证据](../eval/baselines/field-rollout-20261203/generation-input-proof.json) 验证上述5题各两轮的检索及prompt/schema与历史开启态相同；重建过程只读、不调用模型。默认缓存路径会额外请求stream_usage，不能把prompt/schema相同扩张成完整HTTP请求相同，也不能据此确定输出差异的根因。后续应独立定位这项配置差异，不能改冻结评分或针对D01补规则以放行本次批次。

显式false与同批新跑9868ef9逐题零差异（80题+5前置），见各false目录rollback.json和 [SQL基线证据](../eval/baselines/field-rollout-20261203/rollback-sql-proof.json)。相对历史field-order-v2关闭态有漂移，已在drift.json逐题保存，不将“同批兼容性通过”描述为“逐字复现历史存档”。当前关闭态字段完整9/20、错字段13；难例13答/9完整/3误引/1主体错配；旧集25答、36/39（0.9230769230769231）。

任务所述92.31%可追溯到历史 [sb8旧集r1](../eval/baselines/subject-binding-20261202-sb8-O0-r1/results.json) 及r2的36/39；field-order-v2直接配对实际为37/39→38/39，当前独立默认态实际为37/39。三种口径分别保留。

## 运行时、测试与后处理

[运行时证据](../eval/baselines/field-rollout-20261203/runtime-confidence-events.json) 直接读取SQL并逐条与新请求匹配：170条默认事件均为confidence-v15-field-binding且同时包含subject_binding、temporal_applicability、field_binding；85条关闭态事件为v14，另验证85条基线事件。全部SSE哈希、SQL检索轨迹、引用来源及原文定位通过核对，主体审计待审0，归档引用277条。

应用默认值改动在rollout分支通过后端694项（93.952秒）及评估45项测试，见 [后端日志](../eval/baselines/field-rollout-20261203/branch-backend-tests.log) 和 [评估日志](../eval/baselines/field-rollout-20261203/branch-eval-tests.log)。缓存测试保留关闭态原断言，并增加默认=开启、开启≠关闭、重新关闭=原关闭的验证。

全部请求完成后，关闭态比较器因前置请求没有citation_checks字段而报错；120f50c修复后仅重新比较已采集原始结果，没有重新发请求。d182404修复校验器在难例与旧集同名S03之间的题号归属，避免把难例S03当成旧集S03；修复不改变评分数据或断言。最终校验器正常完成，质量门槛退出码1，validation.json的passed=false。原采集器异常日志和后处理修复提交均保留，不能把异常退出隐去或当作模型失败。

main无分叉、可快进，但准入未满足，未执行git switch main/merge；main前后HEAD相同，合并后测试及main默认态冒烟均未执行。见 [合并状态](../eval/baselines/field-rollout-20261203/merge-status.json)。feat/environment-monitor保持29f9e42；未push、未部署、未强推或改写历史。源码改动及全部证据保留在rollout分支，后续修复应另起可审查批次。

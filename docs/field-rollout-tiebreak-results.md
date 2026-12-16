# 字段排序交替配对：决胜实验结论

**按先行预注册规则，C01与D01均归为“模型漂移，不构成功能回归”。本批两项差异均未复现，不支持字段排序引起真实回归。** 本次只归因，不更改默认值、实现或main。

## 结果与判据

2026-12-03（上海）17:12:40–17:28:38，严格按 `H-on1, H-off1, H-on2, H-off2, H-on3, H-off3, O-on1, O-off1, O-on2, O-off2, O-on3, O-off3` 完成12轮。12个新SQL目录、12个独立Qdrant集合；360道评分题及30个追问前置请求。全部首次轮次有效，**无中断、无无效轮次、无重跑**。

- **C01主体错配：on 0/3，off 0/3。** 六轮均未把紧急出差补申请当作外出拜访登记证据，所发布三条引文的独立主体审计均通过。
- **D01额外错误引用：on 0/3，off 0/3。** 六轮均未发布“资料缺失时在系统中明确退回原因及补充清单；”，实际均引用暂停该笔报销并核查、疑似篡改票据提交财务负责人的两条正确原句。
- 两项均满足预注册第1条“on少于2次、off为0”；第2条“on至少2次、off为0”的真实回归条件均未触发。0/0的准确含义是本轮未复现，不能推断任意环境均不存在该问题。本轮不触发真实回归后的最小排查分支。

每轮回答数、完整答案、引文总数/正确数、原始准确率、主体错配数、目标差异出现、原始P95及环境有效性，见 [12行交替轮次结果表](../eval/baselines/field-tiebreak-20261203/rounds.csv)；两项差异的频次见 [频次表](../eval/baselines/field-tiebreak-20261203/frequencies.csv)。单轮指标未用于上述裁决。

- H六轮均回答13/30、完整8/30、引文27、正确25，准确率原始值 `0.9259259259259259`（25/27），主体错配0。
- O三个on轮均回答25/30、正确37/38，原始准确率 `0.9736842105263158`，主体错配0；三个off轮均回答25/30、正确36/38，原始准确率 `0.9473684210526315`，主体错配1，均为既有F04咨询转引错误。旧集没有冻结的完整答案计数标注，表内完整答案留空表示N/A，不能写成0或25。

## 逐题与模型调用证据

[逐轮C01/D01原文证据](../eval/baselines/field-tiebreak-20261203/target-evidence.md) 保留全部12轮的问题、实际发布正文、引用顺序、文档ID、定位、原句、来源SHA和审计；另有 [机器可读证据](../eval/baselines/field-tiebreak-20261203/target-evidence.json)、[全部360题action与引用签名](../eval/baselines/field-tiebreak-20261203/cases.json)、[180行逐题配对](../eval/baselines/field-tiebreak-20261203/pairs.csv) 及 [主体错配明细](../eval/baselines/field-tiebreak-20261203/subject-mismatches.json)。

三个H配对的30题发布签名均零差异；三个O配对均仅F04改变，从不提供住宿额度的咨询转引，改为《出差申请与差旅标准》中含“其他城市每人每晚350元”的正确原段。所有配对action均相同，各状态内部三轮也没有发布签名变化。见 [配对汇总](../eval/baselines/field-tiebreak-20261203/paired-comparison.json)。

C01和D01各自的六次**实际模型调用边界输入**（prompt、response_format、stream_usage=false）完全相同，原始模型输出也各只有一种；并非事后改排序重放。C01输入摘要为 `edcf296b4707f49043d3c284705ebef4ed0698a307b78f78296e4edb41b312e3`；D01为 `e96fd455709e34e9196db70b7d58e384bf91ad508e8e1f102adc4993aed606ca`。见 [调用比较](../eval/baselines/field-tiebreak-20261203/target-model-comparison.json) 及各轮target-model-calls.jsonl。它支持本批这两题的字段开关未改变模型所见输入与发布结果。

## 环境、完整性和边界

预注册先独立提交 `f6901a1`，采集入口随后提交 `2c07100`；所有轮次均以干净工作树2c071002d623c45047852c22925ff184eb4c4574运行，应用源码与ad36029逐字相同。缓存和去重关闭，温度0、reasoning=none、limit12、distance0.75、阈值80/60、参考日2026-12-02；沿用相同预热、模型和辅助功能。聊天/嵌入模型摘要每轮前后均与历史冻结指纹一致，参数未变。

运行前记录CPU采样38%、GPU计算队列空闲、可用内存4762332 KiB；不能称机器CPU完全空闲。运行中没有执行其他重负载任务，采样未观测到外部评估/模型客户端或外部GPU计算，未达到预注册环境失效条件。既有驻留监测进程保留，其目标8000端口离线，窗口内调用均在连接阶段失败。完整CPU、内存、进程、模型连接及GPU采样见 [batch.json](../eval/baselines/field-tiebreak-20261203/batch.json) 和各轮experiment.json；[驻留监测记录](../eval/baselines/field-tiebreak-20261203/ambient-monitor-observations.json) 单列。

390份新SSE、390条SQL confidence_events及检索轨迹、390条发布引文原文均核对通过；on运行时为v15、off为v14。F04出现新的完整段落引用跨度，另增一条只读来源审计记录，不改冻结题集或正确性标注，最终待审0。见 [机器裁决](../eval/baselines/field-tiebreak-20261203/decision.json)、[运行时SQL证据](../eval/baselines/field-tiebreak-20261203/runtime-confidence-events.json) 和 [补充来源审计](../eval/baselines/field-tiebreak-20261203/supplemental-subject-audit.json)。

本次按要求关闭缓存；上一轮真实默认配置开启缓存并请求stream_usage。这次频次裁决与相同输入证据可以排除本批可复现的字段排序回归，不能单独证明上一轮差异必然来自模型随机性，或分离缓存调用路径与模型波动。该归因结论不是新的上线许可，也不改变上一轮复验失败的历史记录。

字段实现、默认值、所有冻结题集与标注均未改变；main仍在9868ef9，rollout仍在ad36029，环境监测分支仍在29f9e42。未合并main、未push、未部署。见 [约束核验](../eval/baselines/field-tiebreak-20261203/constraints.json)。

[先行判定规则](field-rollout-tiebreak-decision.md) · [归档SHA清单](../eval/baselines/field-tiebreak-20261203/sha256.json)

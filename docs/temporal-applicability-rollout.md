# HE-001 上线决定

**本轮保持 `KB_TEMPORAL_APPLICABILITY_ENABLED=false`。** 在首个完整批次 `he001-v2-1` 中，冻结难例首轮 P95 从 2490.013 ms 变为 2101.814 ms，配对差值为 −388.199 ms，绝对值超过预注册上界 300 ms。这是耗时下降，按已冻结的绝对值口径仍未通过准入。

## 配对依据

- 冻结难例两轮逐题 action、有序发布引文和完整性零差异。开启与关闭均为 13/30 回答、9/30 完整，逐轮均有 3 条误引。原先将 `2/13` 对比 `0.1538` 的口径无法区分同轮功能差异，旧结论与原记录保留。
- 时点集两轮均由 11/20 完整答对提升到 20/20，开启后回答 20/20，错时点引文由每轮 9 条降至 0 条。明示历史正确回答 5/5，现行题旧版引用 0，`unknown_intervals=0`。
- 旧 30 题两轮均回答 25/30，引用准确率 `37/39 = 0.9487179487179487`，库外正确拒答 5/5，无新增回答转拒答。
- T、H、O 的两轮 P95 差值分别为 +192.679/+68.866、−388.199/+92.373、+116.283/+259.868 ms。仅冻结难例首轮超过 300 ms 的绝对值上界。两臂的 P95 取位分别落在 H03 和 C03。
- 显式关闭与 `5931674` 在原索引的独立 SQL 副本上均重新发出请求。两轮共 160 道次及 10 个追问前置请求的动作、答案文字和发布引文完全一致。 后端 680 项、评估 42 项单测全过。开启态与关闭态的缓存命名空间隔离由现有集成测试确认。

## 适用边界

**时点过滤只对声明了生效区间的来源生效。** 时点集发布引文中 `unknown_intervals` 为 0。真实语料多数文档缺少生效日期，本批次载入的 111 份普通背景文档也均未解析出有效期。实验支持声明了生效期的文档按提问时点选源。字段级适用性（含旧题 F04）、仅用别名或依赖上下文指代制度的历史追问、多时点比较仍待覆盖。

## 开启后的监控与回滚

- 抽样核对按提问时点选源的命中率，按明示历史、现行和相对时点分组，另记录来源有效期未知的占比。
- 统计因时点不匹配或无法证实历史版本导致的拒答数和占比，与同题型的关闭态对照。拒答率显著上升则回滚。
- 在同题型及同等负载下记录 P95 相对 `5931674` 的漂移。
- 显式设置 `KB_TEMPORAL_APPLICABILITY_ENABLED=false` 即恢复关闭行为，无需数据迁移。

[预注册 v2](temporal-applicability-decision-v2.md) · [裁决记录](../eval/baselines/temporal-he001-v2-1/admission.json) · [分组汇总](../eval/baselines/temporal-he001-v2-1/summary.csv) · [逐题配对](../eval/baselines/temporal-he001-v2-1/paired-cases.csv) · [P95 配对](../eval/baselines/temporal-he001-v2-1/paired-p95.csv) · [逐条引用证据](../eval/baselines/temporal-he001-v2-1/citation-audit.csv)

[关闭复验 T](../eval/baselines/temporal-he001-v2-1/5931674-identical-index/T0/comparison.json) · [关闭复验 H](../eval/baselines/temporal-he001-v2-1/5931674-identical-index/H0/comparison.json) · [关闭复验 O](../eval/baselines/temporal-he001-v2-1/5931674-identical-index/O0/comparison.json) · [验证记录](../eval/baselines/temporal-he001-v2-1/validation.json)

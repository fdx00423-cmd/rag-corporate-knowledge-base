# HE-001 上线决定（v3 复验）

**保持 `KB_TEMPORAL_APPLICABILITY_ENABLED=false`。** 本轮使用首个完整批次 `he001-v3-1`。时点集第二轮有 3/20 题增加超过 300 ms，高于预注册的 10% 上界。两轮中位数均低于 200 ms。旧上线决定和原始记录保留。

## 四项功能准入

- **冻结难例。** 两轮各 30/30 道题的 action、有序发布引文和完整性一致。两态每轮回答 13/30，完整答对 9/30。
- **时点集。** 两轮关闭均完整答对 11/20，开启均完整答对并回答 20/20。每轮错时点引文从 9 条降到 0 条，明示历史正确回答由 0/5 到 5/5，现行题旧版引用为 0。
- **旧 30 题。** 开启两轮均回答 25/30，引用准确率为 `37/39 = 0.9487179487179487`，库外正确拒答 5/5，较同轮关闭无新增回答转拒答。
- **关闭路径。** 与 `5931674` 同索引新请求逐题核对。显式 false 的两轮共 160 道次和 10 个前置请求，动作、答案文字和引文完全一致。

## 逐题延迟判定

- 时点集第 1 轮中位数 +121.28855 ms，P90 +174.5820 ms，最大 +206.5368 ms（TH01），超过 300 ms 的题 0/20。
- 第 2 轮中位数 +105.76715 ms，P90 +341.8746 ms，最大 +405.9254 ms（TC03）。超标题为 TC01（+369.6029 ms）、TC03（+405.9254 ms）、TN01（+341.8746 ms）。
- 三个超标请求的耗时增加主要出现在生成阶段。三题的发布引文均由 1 条增至 2 条。各阶段原始耗时和 SSE 哈希均保留，分析未纳入准入计算。
- H、O 的逐题中位数、P90 和最大值逐轮留作监控。旧评估器在 30 个请求上取集级 P95 的第 29 顺位。v2 冻结集首轮的关闭与开启分别由 H03、C03 决定。v3 按同题号相减，使用中位数和正向超标题占比裁决。

## 适用边界

**时点过滤只对声明了生效区间的来源生效。** 本批次时点集发布引文的 `unknown_intervals=0`，载入的 111 份普通背景文档均无可解析的生效区间。真实语料多数文档没有生效日期，本轮只证明声明了生效期的文档可按提问时点选源。字段级适用性（含 F04）、仅用别名或上下文指代制度的历史追问、多时点比较仍待覆盖。

## 开启后的监控和回滚

按现行、明示历史、相对时点分组抽样核对选源命中率，统计因时点不匹配或无法证实历史版本而拒答的数量和占比。在同题型、同负载下监控逐题延迟中位数漂移。拒答率显著上升或逐题延迟中位数上升超过 200 ms 时，显式设置 `KB_TEMPORAL_APPLICABILITY_ENABLED=false` 回退，无需数据迁移。

后端 680 项、评估 45 项单测全部通过。另在隔离的 `cf76dfe` 后端副本重跑了时点集成测试，缓存两态的命名空间隔离与有效期复核通过。

[预注册 v3](temporal-applicability-decision-v3.md) · [旧上线决定](temporal-applicability-rollout.md) · [机器可读裁决](../eval/baselines/temporal-he001-v3-1/admission.json) · [逐题配对与耗时](../eval/baselines/temporal-he001-v3-1/paired-cases.csv) · [延迟汇总](../eval/baselines/temporal-he001-v3-1/paired-latency-summary.csv) · [引用证据](../eval/baselines/temporal-he001-v3-1/citation-audit.csv) · [超标题阶段耗时](../eval/baselines/temporal-he001-v3-1/latency-tail-evidence.json)

[分组汇总](../eval/baselines/temporal-he001-v3-1/summary.csv) · [关闭对照 T](../eval/baselines/temporal-he001-v3-1/5931674-identical-index/T0/comparison.json) · [关闭对照 H](../eval/baselines/temporal-he001-v3-1/5931674-identical-index/H0/comparison.json) · [关闭对照 O](../eval/baselines/temporal-he001-v3-1/5931674-identical-index/O0/comparison.json) · [验证记录](../eval/baselines/temporal-he001-v3-1/validation.json)

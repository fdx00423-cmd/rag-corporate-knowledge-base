# HE-001 时点适用性复验结论

**保持 `KB_TEMPORAL_APPLICABILITY_ENABLED=false`。** 时点集和旧 30 题通过，冻结难例两轮均未达到全部预注册门槛。 代码在 `feat/temporal-applicability`，基线为 `cd2dea2`。先冻结 20 题与五对虚构版本文档，再预注册准入，最后实现和运行实验。正式批次使用 2026-12-02（上海）作为冻结参考日，六组使用独立 SQLite 目录和 Qdrant 集合，发出新请求。

## 时点集

- T0 两轮均回答 20/20，完整答对 11/20，明示历史正确回答 0/5。每轮 9 条引用的有效区间未覆盖题设日期，涉及 TH01–TH05 和 TR02–TR05。两轮均无现行题旧版引用。
- T1 两轮均回答并完整答对 20/20，明示历史 5/5 均答且引用当时版本，现行 5/5 均正确，错时点引用和现行旧版引用均为 0。每轮发布 37 条引用，均满足时点条件，其中 20 条命中冻结的逐字答案引文。
- 两轮 P95 分别由 1106.448 和 799.008 ms 变为 1004.501 和 981.52 ms。配对漂移为 −101.947 和 +182.512 ms，均在 300 ms 上界内。

## 冻结集与关闭路径

- 冻结难例 H0/H1 两轮各回答 13/30，完整答对 9/30，近邻误答 0，V01–V05 保留 5/5。开关两态在同轮的发布答案和引文逐题一致。C01 把外出拜访登记错引为紧急出差补申请，计 1 条主体错配。H03、H04 各有 1 条误引，合计题均误引 `3/13 = 0.23076923076923078`，高于 `0.1538`。历史基线的 `2/13` 也严格高于此上界。
- 旧集 O0/O1 两轮各回答 25/30，引用准确率 `37/39 = 0.9487179487179487`，库外拒答 5/5，无新增回答转拒答。F02 与 F04 各有 1 条误引。
- 显式关闭与未设开关的 80 题固定输入比对均与原始后端一致。历史存档与本轮 H0 的 H04、C01，以及 O0 的 X03、F03 有发布文本或引文差异，动作一致。采用相同原始语料字节、相同 Qdrant 索引和独立 SQL 副本重跑后，原始后端与本轮关闭态逐题发布动作、答案文字和引用一致（80/80，另有 5 个前置请求一致）。L04、L05 的内部主体绑定选句记录有差异。
- 后端 680 项、评估 39 项单测通过。正式批次核验 320 道题、20 次追问前置请求和 382 条发布引文。前两次尝试因中断和 Qdrant 启动恢复失败保留原始记录，正式裁决采用唯一完整批次 `he001-3`。

## 覆盖边界与证据

生效期以来源的明确声明为准。未覆盖来源区间无法证实的历史问答、仅用别名或上下文指代制度的历史追问、多个时点的比较，以及字段级适用性（含 F04）。关闭开关可沿用原行为，无需迁移数据。

[准入口径](temporal-applicability-decision.md) · [正式汇总](../eval/baselines/temporal-he001-3/summary.csv) · [逐题结果](../eval/baselines/temporal-he001-3/cases.csv) · [逐引用证据](../eval/baselines/temporal-he001-3/citation-audit.csv) · [逐题差异](../eval/baselines/temporal-he001-3/case-differences.csv) · [机器可读准入裁决](../eval/baselines/temporal-he001-3/admission.json)

同索引关闭复验 [时点集](../eval/baselines/temporal-he001-3/cd2dea2-identical-index/T0/comparison.json) · [冻结难例](../eval/baselines/temporal-he001-3/cd2dea2-identical-index/H0/comparison.json) · [旧集](../eval/baselines/temporal-he001-3/cd2dea2-identical-index/O0/comparison.json) · [固定输入校验](../eval/baselines/temporal-he001-3/off-deterministic.json) · [单测与输入指纹](../eval/baselines/temporal-he001-3/validation.json)

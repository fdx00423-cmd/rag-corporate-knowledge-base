# 字段判定裁剪顺序复验

`order-v2-context` 两轮全部通过。`KB_FIELD_BINDING_ENABLED` 保持默认 `false`。正式运行使用干净工作树 `b0976ab3582ccc375bef430410641ac7dc56f3eb`，缓存与去重关闭。六个开关评估组各有独立 SQL 目录和 Qdrant 集合。`9868ef9` 对照使用独立 SQL 克隆和同一索引，以便直接核对关闭态输出。 [运行元数据](../eval/baselines/field-order-v2/batch.json) · [环境检查](../eval/baselines/field-order-v2/collector-preflight.json) · [验证记录](../eval/baselines/field-order-v2/validation.json)

## 两轮结果

- **字段集**每轮完整正确处置 19/20，包含 14 道完整回答和 5 道缺失题正确拒答。错字段引文 0，双字段完整 5/5。专用开销 P95 为 2.0218000026943628 ms 和 2.092799993988592 ms。FN04 仍因检索支持与覆盖不足拒答。
- **冻结难例**每轮回答 13/30、完整 9/30、主体错配 0、题均误引 `2/13`。V02 两轮都回答并引用「霜桥复核的封存材料须保存43个自然日。」
- **旧题**每轮回答 25/30，引用准确率 `38/39`，库外正确拒答 5/5，新增回答转拒答 0。S03 引用最终定稿及用印申请，F05 引用真实有效的发票及抬头、纳税人识别号依据。F04 两轮都回答，改选了《出差申请与差旅标准》的住宿额度原段，引用「其他城市每人每晚350元」。
- **显式关闭**三套题两轮共 160 道次及 10 个前置请求，发布动作、答案正文、引文及完整性均与 `9868ef9` 逐题一致。题集与标注的原始字节通过校验。后端 694 项、评估 45 项单测全过。

[准入明细](../eval/baselines/field-order-v2/admission.json) · [汇总](../eval/baselines/field-order-v2/summary.csv) · [逐题结果](../eval/baselines/field-order-v2/cases.csv) · [配对差异](../eval/baselines/field-order-v2/pairs.csv) · [逐条引文](../eval/baselines/field-order-v2/citation-audit.csv) · [S03、F05、V02 的冻结引文核对](../eval/baselines/field-order-v2/regressions.json) · [F04](../eval/baselines/field-order-v2/f04.json)

## 归因与改法

- S03 被宽泛标题「用印与交接」误导，可选片段由 2 降为 1，正确的定稿及用印申请段落被移除。F05 被「不予报销与咨询」误导，可选片段由 3 降为 1，两条正确发票要求均被移除。两题的模型原始输出均为 `{"segments":[]}`。
- V02 的正确片段一直存在，模型也选中了它。目录辅助检查标题被当作字段触发冲突门禁。三个问题各自对应的权威文档都只有一处相关要求，没有同形态并列歧义。诊断先于实现提交。 [逐题诊断](../eval/baselines/field-order-diagnosis/diagnosis.json) · [诊断表](../eval/baselines/field-order-diagnosis/diagnosis.csv)
- 字段来自可核验的局部标签、字段标题或表格归属。只有同一文档出现同单位或同形态的并列具名字段时，才会提高匹配片段的排序，候选完整保留。偏好生成返回合法空数组时，以完整候选的原顺序重试一次。在找到了匹配候选且选中的引文全属于其他具名字段时才触发 `field_mismatch`。字段未知的引文保留既有处置。
- 当正文从「该项」等指代起句、其字段归属由小节标题确认，且只有一条匹配引文时，模型会看到完整的首选引用选项。其他候选仍可选择。

## 中间批次

首批在关闭态 H04 第一轮观测到一条引文变化后中止。隔离复放中两版发出的提示与响应结构哈希一致，两版各两次均返回同样的四段原文。随后每轮统一增加一次题集外预热，以新 SQL 目录、新 Qdrant 集合和新请求跑配对。 [中断记录](../eval/baselines/field-order-v2-interrupted/collector.log) · [H04 复放](../eval/baselines/field-order-v2-interrupted/off-environment-probe/probe.log)

第一版偏好排序仍使 FN02 多附一条销毁期限，两轮字段集均 18/20 完整、各 1 条错字段引文。为所有同形态竞争字段补充提示后，FN02 改为正确引用，但 FN01、FN03、FN05 另外引用了错误文档，两轮均为 16/20、各 3 条错字段引文。最终把额外提示收紧到唯一匹配且依赖小节标题解释指代的情况。 [偏好排序批次](../eval/baselines/field-order-v2-priority-only/admission.json) · [宽提示批次](../eval/baselines/field-order-v2-broad-hints/admission.json)

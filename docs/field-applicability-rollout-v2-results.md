# 字段级适用性 v2：一页交付结论

**新请求默认开启，已快进合入main；未push、未部署。复验按用户允许、运行前登记的漂移例外通过，不能表述为原始门槛全部通过。** 决定独立提交为`9126ba0`，默认配置整理与回滚测试提交为`b7bc638`。

**历史一：单批失败，仍是失败。** ad36029的默认复验曾出现C01主体错配、D01额外误引，难例主体错配1、旧集37/39，未达当时门槛，未合main。该 [失败记录](field-applicability-rollout-results.md) 及原始结果完整保留，没有改为通过。

**历史二：新增12轮交替归因。** 3c798e7的12轮严格有效、无重跑，C01/D01均on 0/3、off 0/3，按先行规则判为漂移。旧集on三轮37/38、主体错配0，off三轮36/38、主体错配1，三对均只修正F04且action不变；H六轮一致。该 [独立归因结论](field-rollout-tiebreak-results.md) 保留原样。本次据新增归因证据作人工裁决，不是把单批失败重跑到通过。

**本次独立默认复验**使用干净工作树、新SQL/集合、新请求和SSE，不传功能开关。字段两轮均19/20、错字段0、双字段5/5、缺失拒答5/5；字段专用P95原始值为`1.8188000030932017`及`1.8236999967484735` ms。

H两轮均回答13/30，完整8/9、误引3、主体错配1，均为已登记C01；O两轮均25/30、37/39（`0.9487179487179487`），F04正确、无新增拒答，未达≥37/38的原始门槛。直接捕获输入与只读重建、来源、定位和发布签名核对确认，仅为同一已登记C01/D01，H04落在已登记选句范围；没有其他新误引或新增拒答。因此标记`accepted_with_registered_drift=true`，同时保留`raw_all_passed=false`，没有删引文、改标注或制造修正分数。见 [原始分数表](../eval/baselines/field-merge-v2-20261203/summary-v2.csv)、[例外判定与输入证据](../eval/baselines/field-merge-v2-20261203/validation-v2.json)。

**兼容性与运行时**：显式false三组共80题及5个前置请求，与同索引9868ef9新请求逐题一致；另核验85条基线SQL事件。独立默认态170条、main冒烟35条SQL事件均为v15，同时含field_binding、subject_binding、temporal_applicability、temporal_guard四项。不是仅检查环境变量。

**main验收**：合并前领先28、落后0，`9868ef9 → 793fff5`为ff-only快进。main上后端694项、评估45项全过；全新请求的旧集冒烟25/30、37/39、主体错配0、F04正确、无新增拒答，准确率按同一已登记D01例外通过。测试和冒烟均运行于793fff5，之后仅追加本交付文档与证据。见 [合并记录](../eval/baselines/field-merge-v2-main-20261203/merge-record.json)、[后端日志](../eval/baselines/field-merge-v2-main-20261203/main-backend-tests.log)、[评估日志](../eval/baselines/field-merge-v2-main-20261203/main-eval-tests.log)、[冒烟原始判定](../eval/baselines/field-merge-v2-main-20261203/validation-v2.json)。

**边界、监控、回滚**：只对结构化字段有效，依赖小节标题、字段标签、表格表头；没有明确结构的自由文本无效果。FN04仍因检索与覆盖不足拒答，与本功能无关，不得说“字段问题全部解决”。抽样核验field_mismatch，监控旧集/难例拒答率、功能P95及主体错配合计；本次默认复验主体错配原始合计2（两次C01）仍计入监控。拒答率显著上升或功能P95超过50 ms即显式设`KB_FIELD_BINDING_ENABLED=false`并重启，无需迁移；缓存两态隔离已复验。字段、主体及时点实现、冻结题集/标注、模型参数及environment-monitor分支未改；默认值修改之外未扩大实现范围。

[修正后的先行决定](field-applicability-rollout-v2.md) · [SQL兼容性证据](../eval/baselines/field-merge-v2-20261203/rollback-sql-proof.json) · [main运行时证据](../eval/baselines/field-merge-v2-main-20261203/runtime-confidence-events.json) · [全组功能开销原始P95](../eval/baselines/field-merge-v2-main-20261203/feature-costs.json)

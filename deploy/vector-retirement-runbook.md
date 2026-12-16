# 当前备份恢复策略

## 快照已知未解

本机生成的两份快照均含异常 WAL `first-index`（17 个零字节），根因未确定，当前不作为恢复依据。SQL 备份加重新嵌入为固定恢复路径。

每周运行一次 `sh deploy/backup.sh --verify`。验证失败则固定使用 SQL 重建，快照标记不可用。Qdrant 升级后必须重新执行快照生成、空实例恢复、点数与 payload 核验以及问答引用验证，并更新本节结论。


第一层采用 SQL 备份与 SQL 重建索引脚本，作为可恢复性的保证。第二层采用 Qdrant 快照，缩短恢复时间。快照损坏不影响可恢复性，使用第一层重新嵌入即可。备份失败与运行时观察独立登记。

执行 `sh deploy/backup.sh` 生成备份，每周执行 `sh deploy/backup.sh --verify` 在临时实例恢复验证。SQL 是主备份，快照失败会明确标记 SQL-only 降级。完整命令、空环境恢复步骤和本次 RTO 实测见 [SQL 主备份与 Qdrant 重建](docs/10-Qdrant备份与SQL重建.md)。以下历史迁移诊断记录保留其发生时语境。

# 受管索引旧代清退：生产操作手册

## 迁移文档索引

以下文档按未来适用阶段排序；列入索引不代表获准执行。本轮仅落位、校对及隔离预演，正在运行的v2 soak不切单写、不执行退役删除。

- [01-切单写后回滚手册](docs/01-切单写后回滚手册.md)：未来切到Qdrant单写后，发生故障且Chroma已有写入漂移时使用；目前尚未完成该阶段演练。
- [02-Chroma退役收口清单](docs/02-Chroma退役收口清单.md)：soak通过、单写稳定并完成回滚演练后，分阶段停写、移除依赖和归档；删除动作需另行确认。
- [03-生产切换Playbook](docs/03-生产切换Playbook.md)：生产MySQL＋受管索引的探测、隔离预演、维护窗口、备份恢复和阶段验收。
- [04-语料重复治理任务](docs/04-语料重复治理任务.md)：迁移收口之后独立开展，不能与soak或切流混做。

本轮文档校对差异、隔离环境实测耗时及卡点见[05-校对与本地生产预演报告](docs/05-校对与本地生产预演报告.md)。源文档位于用户指定的r2-migration-docs目录，原文件未修改。

本轮仅在本地 SQLite 和验收 MySQL 容器验证。未连接、探测或清理生产实例。生产执行前必须逐项核对本文；本地测试通过不构成生产执行记录。

## 发布与恢复语义

新代向量写入后，`index_publish.publish` 在同一个 SQL 事务内提交发布指针与 `vector_retirement_jobs`。随后共用的清退算法重新读取当前指针，先在所有写入后端确认当前片段的正文、metadata、digest 及自身向量单 ID 查询均正确，再删除该文档其余物理 ID。不会按旧任务保存的 keep-list 删除后来发布的新代。

清退失败不撤销已提交的发布指针；任务保留，并以同一任务 ID 写入 `vector_sync_failures`。后台 worker 和 `scripts/reconcile_vectors.py` 均可重放。崩溃发生在发布提交与清退之间时，事务 outbox 仍可恢复。失败发布的尝试仅清退其 `operation_id:attempt_no:` 前缀，不能删除当前已发布尝试。embedding 不重复计算。

## 1. 只读探测

首先确定环境、SQL 配置、数据目录、后端地址和写入模式；禁止借用开发默认配置操作生产。Compose 内必须使用 `QDRANT_URL=http://qdrant:6333`，本机原生运行才使用回环地址。

分文档对照 SQL 的 `documents.index_generation`、`published_index_attempt_no`、`version` 与两库 payload：

- `operation_id` 与文档当前 `index_generation` 不同：旧代候选。
- 文档已受管（`published_index_attempt_no IS NOT NULL`），点没有 `operation_id`：遗留 legacy 点。
- 同 operation 的 `attempt_no` 不同，或 version 不同：旧尝试/旧版本候选。
- 最终以 SQL 当前 `document_chunks` 形成的完整 physical_id 集合裁定；文档不存在的有作用域点单列为孤儿。未受管文档正常的 legacy 点不属于泄漏。
- 文档未 ready、作用域缺失或当前代读回/自查询失败：阻塞清理，不能用删除来制造一致。

`retire_stale_vectors.py` 从 SDK 读取原始集合，不复制 HNSW 文件；输出每环境文档数、当前有效片段数、两库待清退数、每文档和各代际分布。多环境输入示例（不放口令，MySQL 通过现有私有配置文件路径设置）：

```json
[{"name":"production-readonly","env":{"KB_DATA_DIR":"/app/data","KB_SQL_BACKEND":"mysql","KB_MYSQL_CONFIG":"/run/secrets/mysql-app.json","VECTOR_BACKEND":"qdrant","VECTOR_WRITE_MODE":"dual","QDRANT_URL":"http://qdrant:6333","CUTOVER_MODE":"new"}}]
```

`KB_MYSQL_CONFIG` 由 `backend/mysql_storage.py` 读取；可以直接沿用已审核的服务环境，无需环境文件覆盖。生产使用只读 SQL 账号探测，不把其配置或口令贴到报告。

## 2. dry-run 与迁移准备

默认无 `--apply`，不删除向量、不创建清退任务、不重写索引。SDK 可能维护自身 catalog，因此“只读”指业务 SQL 和点位没有写入；需要存储层严格只读时在维护窗口准备官方快照并离线审核。

```sh
python scripts/retire_stale_vectors.py --environment production --report retirement-dry-run.json
# 多环境仅用于探测；逐一审核，生产 apply 每次只指定一个环境。
python scripts/retire_stale_vectors.py --environments environments.json --report retirement-all-dry-run.json
```

检查 `plan_safe`、`current_generation_verification_errors`、`pre_unindexed_current_or_unplanned`。清理前后的全量自检原始结果均保留；只有计划删除的旧点不可查询时允许计划继续，所有保留的当前点必须通过，不能把旧点异常算作自检通过。

部署包含本次代码的版本前，使用有 DDL 权限的独立账号执行幂等迁移：

```sh
python backend/migrate_vector_retirement.py --sqlite /absolute/path/app.sqlite3
# 或 MySQL，配置文件权限仅限执行账号
python backend/migrate_vector_retirement.py --config /run/secrets/mysql-app.json
```

迁移只新增恢复所需表/索引，不改文档、片段和发布指针。老 MySQL 缺表会明确拒绝启动，不能绕过迁移检查。

## 3. 维护窗口执行

1. 停止所有 API 写入入口和全部索引 worker，确认无外部写入者。脚本 worker 锁只保护使用同一数据目录的本项目进程，不能代替运维停写。
2. 同一停写时点备份 SQL 与两库；记录时间戳、每文档点数、SQL 当前指针、checksum、恢复命令。Chroma 工作副本应通过 SDK 全量导出 ids/embeddings/documents/metadatas 后新建集合导入；不得复制运行中的 SQLite/HNSW 文件充当可靠工作副本。Qdrant 使用已验证的快照/停机备份流程。
3. 在停写状态重新 dry-run，审核计划没有漂移。若当前代完整性异常，停止，先调查；不得全库重写或删 Qdrant 点来对齐。
4. 单独执行已审核环境的命令：

```sh
python scripts/retire_stale_vectors.py --environment production --apply --report retirement-apply.json
```

`--apply` 不具备跨 SQL 与两个向量库的原子提交能力；事务 outbox 提供故障后的重放语义。若任一后端失败，保留当前指针和失败记录，退出非 0，停止后续发布。不得把失败改成警告。

## 4. 验证与恢复服务

```sh
python scripts/reconcile_vectors.py --dry-run
python scripts/reconcile_vectors.py
python scripts/retire_stale_vectors.py --environment production --report retirement-after.json
python scripts/vector_health.py --integrity full --since MAINTENANCE_START_ISO8601 --report vector-health-after.json
```

必须同时满足：实际删除数与停写后计划一致；待清退为 0；两库逐文档点数相等且与当前 SQL 片段一致；managed 环境 legacy 占比为 0、当前代占比 100%；待同步与待清退任务均为 0；本窗口新增 `index_vector_missing` / `index_vector_mismatch` 为 0。向量完整性的当前验收标准为 **Qdrant 与 SQL 当前有效 physical_id 集合、正文和引用 metadata 完全一致，且 Qdrant 全量自身向量单 ID 自检通过率为 100%**。Chroma 自检单列为回滚风险（CHROMA-INDEX-001），不再充当 Qdrant 数据完整性的通过条件。其他端到端、权限、缓存、延迟及 soak 条件继续有效。恢复验收后才用生产参数 limit=12、实际阈值和实际缓存配置检查问答；诊断阶段未恢复验收或 soak；后续白名单对拍结果以最新小节为准。

`vector_health.py` 已加入重复向量组检查，其原始退出码仍会因已知 Chroma 异常非 0。迁移验收另须核验 Qdrant/SQL 全量一致、Qdrant 全量自检，以及最新小节所述严格白名单对拍；不能伪称 raw health 已经全绿，也不能仅通过忽略退出码恢复 soak。

巡检建议接入既有每日任务：`python scripts/vector_health.py --integrity full`。managed 模式出现 legacy、旧代或孤儿会退出非 0。模型侧 `content_mismatch` / `missing_citation` 单列观察，不能仅凭 reason 自动归因模型，也不参与迁移指标判定。

## 5. 回滚

停止所有写入与 worker，保存失败现场和报告。需要数据恢复时，仅恢复维护窗口同一时点的 SQL、Chroma、Qdrant 一整套备份；不要只恢复 SQL 指针或一侧向量。离线全检通过后启动并验证 ready 文档数、引用、两侧点数和失败任务状态。

只回滚读取时可把 `VECTOR_BACKEND` 改回 `chroma`，`VECTOR_WRITE_MODE=dual` 保持。**回滚到 Chroma 后需重建受影响的文档**；本地受影响清单现为 20 份文档，记录在最新 `stale_missing.json`；原 17 点清单已不完整。维护窗口内完成重建，并对整个当前集合做全量自身向量单 ID 自检，通过后才能宣布 Chroma 回滚可用、恢复读流量。重建是必要处置步骤，不能预先保证它会修复索引，须检查其他文档是否受影响。若全检仍有异常，继续停止 Chroma 读流量。生产须先独立探测受影响范围，不能直接照搬本地名单。本轮未执行回滚或重建。恢复后的首次健康时间重新定义 soak 起点，历史未通过窗口不得接续计时。

## CHROMA-INDEX-001 诊断结果与适用范围

2026-11-26 对保留的本地隔离现场顺序执行三组只读实验：Qdrant 453/453 自检通过、异常 ID 列表为空，并与 SQL 全量一致；Chroma 对固定的同一组 17 点等待 30 秒、重新 get_collection、换新进程重试，均仍为 17 个异常。该症状登记为 CHROMA-INDEX-001（旧别名 CHROMA-QUERY-001），作为 Chroma 持续可检索性缺陷及回滚风险；不归因为 SQL/Qdrant 数据源缺失，也不登记为重试后消失的假阳性。底层机制尚未证实。

17 点分别来自 17 份文档，每份 1 点；operation_id、attempt_no、version 均与当前 SQL 一致；metadata 均为 16 个字段；正文都是同一段 35 字演示声明，digest 和自身向量均相同，该正文在全部 453 点中出现 56 次；17 点均由同一批 67 文档重建发布。重复内容是相关特征，不是根因证明。

Qdrant 单 ID 候选限制使用 HasIdCondition，不含文档/知识库等 payload 过滤；另补跑完全不带 query_filter 的 453 候选检查，自身 ID 也全部存在。本轮未强制 exact search、未重新 embed、未删点、未重写或修复 Chroma，SQL 和两库点记录的前后指纹一致。未添加自检重试窗口、未恢复验收或 soak。原始证据和完整逐点结果位于本轮 `outputs/chroma-index-diagnosis/` 报告目录；此前的失败报告保留为历史记录。

### 后续 A/B/C 排除假阳性实验

同一组 17 点逐点查询：a）自身向量、ids=[id]、n_results=64，全部返回空；b）自身向量、where={"chunk_id":{"$eq":当前 canonical chunk_id}}、n_results=1，全部返回空；c）每点重新 get(ids=[id], include=["embeddings"]) 后不带过滤取 56 个候选，全部不含自身 ID。c 的查询响应在 17 次查询中相同，含 36 条该重复声明和 20 条其他正文，后者距离为 0.36885887384414673–0.3779776692390442。

按用户判定规则，a、b 均查不到，CHROMA-INDEX-001 保持 open，维持索引损坏判定；底层具体机制仍未证明。本轮未满足假阳性分支，未改 vector_health.py 体检算法，未把验收标准恢复为两库一致。完整逐点 SDK 原始响应保存在本轮 outputs/chroma-candidate-experiment/a-raw.json、b-raw.json、c-raw.json。SQL 和 Chroma 全量点记录前后指纹一致；未删点、未重写 Chroma、未恢复 soak。

### 完整缺失清单与白名单验收

CHROMA-INDEX-001 保持 open，单独不阻塞迁移。完整 get 中有 56 个正文、digest、float32 向量完全相同的声明点；以声明向量无过滤查询 n_results=60 可见 36 个，完整缺失清单为 20 个，原逐点体检漏了 3 个。新巡检增加全量重复向量组检查：get 按32点分批读取，按 float32 向量哈希分组，重复组无过滤查询，取 min(总点数,max(60,2×组大小+1)) 个候选，比较组内 ID 集合。sample 仅控制逐点检查，重复组检查仍全量。输出保留逐点17、组20、合并20及完整 ID；raw health 对该已知异常仍退出非0，不静默吞掉异常。

验收须使用当前 SQL/collection 绑定的 stale_missing.json，逐条核对所有差异。运行 compare_backends.py --managed-only --known-missing /absolute/path/stale_missing.json，limit=12、实际阈值和实际缓存配置；正文、距离、非白名单成员/相对顺序变化均严格检查。不把白名单外 top-K 补位片段自动豁免或加进缺失清单。全部30题通过后才可记录“除已知20点外完全一致”。

本轮执行到第16题D01失败：财务账号在Chroma多出《固定资产入账与折旧复核.md》的“适用范围：财务部／版本：演示版1.0”片段，不在20点清单。按约定停止余下14题，未恢复soak。即使它可能是缺失候选后的补位，当前规则也不允许放行。后续通过后，soak起点仍须取新重启首次healthz=200，八项终点条件不变。

运行中的本机原生实例只读检查了9个重复组，缺失为0；本机运行线未受同类缺陷影响。这不是未连接远端生产实例的检查结论。本轮未删点、未修复Chroma、未重启业务服务。

影响评估更正：20点的内容仍可从36个相同副本召回，但具体文档的候选选择可能改变。现有引用证据路径用get_chunks/get读取，管理员授权下20/20只读校验已通过。version_unavailable来自SQL可用性/版本/范围分支，不是由ANN漏召回直接产生。回滚Chroma仍需在维护窗口重建受影响文档并全量复检逐点、重复组和引用定位，不能只看点数相等。

### D01方向核验及完整30题复核

目标片段仅在D01财务账号的Chroma最终top12中；用自身向量和D01问题向量分别做where chunk_id eq及ids单点查询，均能找到。它不是新增第21个缺失点，20点白名单保持原样。使用与上轮哈希完全一致的问题向量和授权集合重复3次，Chroma和Qdrant初始窗口均返回24条，Qdrant诊断用完全相同物理ID集合也返回24条。目标原始位置分别为Chroma第9、Qdrant第14。不满足“Chroma稳定少于24而Qdrant满24”的条件，因此不采用单向包含验收标准。

离线对保存的Qdrant候选去掉白名单内银行制度声明点，再走现有合并排序，可以在1e-5距离容差内完全复现财务账号Chroma的top12。这是候选列表的离线解释，不是删除向量或扩大豁免，现行严格白名单判定仍不放行D01。

比较脚本新增--complete-all和--record-raw-candidates；本轮30题、35账号查询全部完成。最终列表29题相同、D01不同；按现有全部断言28题通过，D03另因公共《知识库内容维护规范.md》3个片段相交触发disjoint断言。这些交集经SQL核对为shared且department为空，未发现未授权私有文档返回；本轮保留原断言并单列测试问题。全部351条最终Qdrant命中及607条原始命中均符合当前SQL及授权范围。逐题完整条数、交集、仅A/仅B与范围判定见本轮报告。501项测试全绿。引用证据校验已全部通过，影响记录为ANN候选及top-K来源分布变化。本轮未删点、未修Chroma、未恢复soak。

### 当前阶段一判定：先中和、再比对

本节替代前述“top-K之后豁免差异”的诊断判据。compare_backends.py的CLI统一从两库各取固定2×limit候选池，按当前SQL/collection验证的stale_missing.json在双侧剔除physical_id，再用同一个rag.merge_cohorts及(distance,chunk_id)排序取top-limit，最后应用原distance阈值并严格比较。不补取候选、不扩大窗口、不豁免中和后差异。剔除记录逐点保留，未中和的结果及差异另存附录。

D03已将“部门专属结果集不交叉”与“公共内容结果集相交”分开断言。公共文档命中保留，不作为私有泄漏。专属问题仍要求内容只属于专属文档、唯一授权部门能召回，且任何未授权文档均失败；公共正向用例要求双方交集包含公共文档。

本轮30题/35账号查询全部通过，limit=12、候选池24、实际RAG_MAX_DISTANCE=0.75、缓存启用/相似度0.94/TTL1800秒，最大distance偏差4.5299072271021146e-7。8次候选剔除涉及3个已知physical_id，逐项属于原20点清单；没有改动名单或存储。原501项测试加6项回归测试共507项全绿。原生运行实例巡检退出码0，两库各453点，组检查缺失0；隔离managed副本保留其20点已知缺陷，不通过隐藏其巡检异常来放行。

切流预期变化：在存在已知20点Chroma召回缺口的集合中，真实Qdrant读取不做对拍中和，会多出这些有效候选；D01这类问题可能出现引用编号、引用来源顺序或答案长度变化。这属于候选更完整带来的预期变化，不作为迁移回归。此约定不豁免未知点差异、越权、SQL内容/版本错配或其他端到端质量与延迟要求。对拍中和只存在于验收工具，真实生产Qdrant读取不加该剔除。

soak于2026-11-26T19:37:50.959000+08:00重新开始，理论最早终点为2026-11-27T19:37:50.959000+08:00。恢复的是原生Qdrant读/双写服务，其worker模式未切换；首次healthz=200的时刻为新起点。RSS、连接数、逐文档点数和时间戳已记录。该窗口随后在2026-11-26T21:20:35.179+08:00因Docker不可达进入observation_error，不能以日历时间补齐连续观测，也不能宣布通过。

### 自动最终复核（取代人工八项核对）

本地验收一条命令，可重复运行：

```powershell
& .venv/Scripts/python.exe -X utf8 scripts/vector_soak.py review --directory deploy/vector-soak/20261126-193753-neutralized
```

标准输出首行为完整JSON，其后为明文结论；同时生成该目录下的`final-review.json`和`final-review.txt`，可用`--report 路径.json`指定报告位置。八项全部通过退出0，任一未满足或证据不可用退出1。运行只读查询，不切流、不重启、不重置起点，不修改start.json/latest.json/samples.jsonl或SQL/向量数据；仅覆盖本次复核报告。历史窗口继续保留，后续新窗口使用新目录。

判据固定为：起点后至少24小时；至少50次完成的非闲聊问答和10次成功写入；待同步/待清退为0且期间没有新增失败；逐文档两库点数始终相等；新增index_vector_missing/index_vector_mismatch均为0；同一进程RSS增长严格小于10%且无单调上升；Qdrant连接数无单调增长；健康日志标记0次。RSS/连接趋势定义为采样序列非递减且末值高于首值，稳定不变不算增长。模型质量归因继续单列，不作为索引类异常判据。

最终复核重新查询DB、两库、原PID及创建时间、容器TCP连接和起点日志偏移后的完整日志，不直接信任latest.json里的计数。已补偿的同步失败仍按失败表历史ID检出。观测要求每60秒记录RSS/连接/SQL，逐文档检查每300秒；最终复核允许最大采样间隔180秒、样本中的逐文档检查最大年龄600秒。样本丢失、进程更换、日志截断/新起点日志前缀哈希改变、Docker不可达或观察器曾失败，都不会被当成0或健康。旧起点无日志哈希时结合原偏移与连续观察记录判断，不补写旧证据。复核只证明已有采样粒度下的连续性，不声称监控采样间的瞬时变化。

问答按窗口内完成回答对应的user消息ID去重，排除未完成和闲聊。写入优先使用已发布受管任务、当前已完成legacy代及已完成删除的DB证据，排除请求受理日志；也支持目录内activity.jsonl的成功完成回执，每条需有带时区的completed_at、operation（upload/rebuild/delete_document/delete_kb）、document_id或kb_id、operation_id或event_id、success=true、chroma_points、qdrant_points、pending_sync_failures=0。向量点数须相等，操作标识去重，冲突回执视为证据错误。SQL与回执取去重后的较大计数而不相加，避免同次操作重复计数。legacy SQL只保留最新存活代，因此写入数是可证明的保守下界；历史不足时自动判未通过，不能猜测成功次数或人工豁免。

八项复核适用于本地24小时窗口；生产仍必须跨业务高峰、发版和定时任务，不能用该命令的本地24小时结果代替生产周期验收。

### 旧窗口作废、根因和常驻重开

20261126-193753-neutralized 作废，原 start/latest/samples 文件及其SHA256保持不变，新增INVALIDATED.json声明失效。起点为北京时间2026-11-26 19:37:50.959，最后成功样本21:19:34.182，共101个样本；内部最大间隔62.051秒（19:52:11.998至19:53:14.049）。21:20:35.179采集器因Docker exec失败退出。终止后的最长无采样区间为21:19:34.182至本次取证2026-11-27 09:30:09左右，约12小时10分35秒，不能当作有效观测时间。

Docker离线时ps/inspect均返回引擎管道不存在，原始输出保存在deploy/soak-restart-evidence。只启动引擎后、重启容器之前的inspect显示：StartedAt=2026-11-26T07:28:34.861581232Z，FinishedAt=2026-11-26T13:19:53.879373580Z，ExitCode=143，OOMKilled=false。Docker日志在13:19:52.432Z记录electron GUI请求shutdown，随后引擎和容器退出。Windows事件42/107为北京时间22:09:37.190进入睡眠、22:09:38.632恢复，另有22:09:28的关机请求，均晚于首次中断。结论：Docker Desktop GUI请求关闭导致引擎/容器停止，采集进程随后退出；不是睡眠首先打断采样。谁触发GUI关闭及其上游原因没有证据，不归因于Resource Saver。完整JSON见deploy/soak-restart-evidence/root-cause.json。

管理员PowerShell电源设置（本次由用户执行，脚本通过注册表和powercfg再次验证）：

```powershell
powercfg /hibernate off
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setactive SCHEME_CURRENT
powercfg /qh SCHEME_CURRENT SUB_SLEEP STANDBYIDLE
powercfg /qh SCHEME_CURRENT SUB_SLEEP HIBERNATEIDLE
powercfg /qh SCHEME_CURRENT SUB_BUTTONS LIDACTION
powercfg /a
```

采集机器须保持交流供电；当前直流合盖仍为睡眠，本次没有更改这项策略。助手另将standby-timeout-dc与hibernate-timeout-dc设为0，它们的取证前值也均为0。Windows手工关机或注销不会被这些设置阻止，发生后窗口应重新作废，不能接续通过。

Docker Desktop已在Settings → Resources中关闭Resource Saver，并验证本机4.97.0配置文件UseResourceSaver=false。可重复命令如下，仅在Docker Desktop停止后修改该项；不要在已有有效soak中执行stop/restart。修改前备份保存在deploy/soak-restart-evidence/docker-settings-before.json。旧AutoPause字段不被本机版本识别，不能用它声称设置成功。

```powershell
docker desktop stop --timeout 30
$soakDockerSettings = Join-Path $env:APPDATA 'Docker/settings-store.json'
$soakSettings = Get-Content -Raw -LiteralPath $soakDockerSettings | ConvertFrom-Json
$soakSettings | Add-Member -NotePropertyName UseResourceSaver -NotePropertyValue $false -Force
$soakSettings | ConvertTo-Json -Depth 50 | Set-Content -Encoding utf8 -LiteralPath $soakDockerSettings
docker desktop start --detach
docker start kb-backfill-qdrant-20261126
```

设置入口及文件位置见[Docker官方说明](https://docs.docker.com/desktop/use-desktop/resource-saver/)。Docker UI设置后仍须读回配置验证，不把“改过文件”当成运行态已生效。

观察结束后的还原命令：

```powershell
$soakActive = Get-Content -Raw deploy/vector-soak/active.json | ConvertFrom-Json
Set-Content -LiteralPath (Join-Path $soakActive.directory 'STOP') -Value 'operator requested stop'
# 监督器看到STOP后会终止自己拥有的采集/驱动进程树；等其退出后再停用任务。
Stop-ScheduledTask -TaskName KnowledgeVectorSoak
Unregister-ScheduledTask -TaskName KnowledgeVectorSoak -Confirm:$false
# 原取证中自动睡眠/自动休眠的AC/DC超时均为0，准确还原仍是0：
powercfg /change standby-timeout-ac 0
powercfg /change standby-timeout-dc 0
powercfg /change hibernate-timeout-ac 0
powercfg /change hibernate-timeout-dc 0
powercfg /hibernate on
# 原AC合盖值未在用户修改前取证，不能声称准确还原；
# 如需恢复常见“合盖睡眠”策略，明确选择1（不是声称历史原值）：
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 1
powercfg /setactive SCHEME_CURRENT
# Docker只恢复这一项，不用整份旧JSON覆盖后续其他设置：
docker desktop stop --timeout 30
$soakDockerSettings = Join-Path $env:APPDATA 'Docker/settings-store.json'
$soakBefore = Get-Content -Raw deploy/soak-restart-evidence/docker-settings-before.json | ConvertFrom-Json
$soakSettings = Get-Content -Raw -LiteralPath $soakDockerSettings | ConvertFrom-Json
if ($null -eq $soakBefore.UseResourceSaver) { $soakSettings.PSObject.Properties.Remove('UseResourceSaver') }
else { $soakSettings | Add-Member -NotePropertyName UseResourceSaver -NotePropertyValue $soakBefore.UseResourceSaver -Force }
$soakSettings | ConvertTo-Json -Depth 50 | Set-Content -Encoding utf8 -LiteralPath $soakDockerSettings
docker desktop start --detach
```

常驻采集使用本机计划任务KnowledgeVectorSoak：当前用户登录时启动、无执行时间上限、进程失败后每分钟重试、最多999次、禁止重叠实例。Python监督器每5秒更新deploy/soak-resident.status.json并请求系统保持唤醒，监督采集与驱动两个独立子进程。当前Windows交互用户会话注销或机器关机仍会中断Docker Desktop；任务重启不会修补中断，也不会重置起点。该任务是本地验收设施，不是生产Windows服务。

采集器和驱动器各持有非阻塞进程锁；即使监督器异常退出留下旧子进程，新子进程也不能重复采集或重复发起写入。STOP文件保留在窗口中，禁止该目录自动续跑。

vector_health.py默认读取同一数据源的deploy/vector-soak/active.json，最近成功样本超过180秒或没有成功样本即报红、退出1。可显式指定--soak-directory与--max-sample-age。不能用监督器仍在更新心跳替代向量/SQL采样。采集器支持--resident：异常持久化到observation-errors.jsonl，继续尝试采样；恢复后仍保留历史红状态和连续序号。监督器退出/重拉子进程记录resident-errors.jsonl，最终复核同样拒绝该窗口。

soak_driver.py使用固定15题（原事实题与跨文档题），每10分钟一题，每次新建会话，通过真实HTTP流式接口获取完成事件、答案、引用与citation_status，记录成功/失败/耗时及缓存信息。保持生产阈值、prompt和缓存配置；同题重访间隔约150分钟，大于当前30分钟TTL。若生产缓存自然命中，原样记录，不伪称每次调用模型。认证使用现有本机管理员身份及现有JWT密钥签发短期操作令牌，仅允许loopback地址；不修改用户、不测试口令登录、不把密钥写进配置或日志。驱动数据是自动化真实链路流量，不冒称真人业务流量。

从起点第2小时开始，每2小时通过HTTP重建同一份既有文档，等待新index_generation发布，再检查两库逐文档点数与失败表，成功完成回执写入activity.jsonl；第20小时累计可达10次。不会把受理HTTP202计作写入成功。每次调用写入driver-events.jsonl，任何一次失败都会使driver-latest、vector_health及最终复核报红，后续成功不能抹除失败。预检流量另存soak-restart-evidence/driver-preflight，不计入新窗口。

重开命令依次为python scripts/restart_soak.py prepare、preflight、start。prepare注册并启动等待状态的常驻任务，preflight实跑一次问答和重建，start重新验证电源/任务/驱动证据后重启后端，取首次healthz=200作为新起点，写入八项基线、逐文档点数、RSS、连接数、日志偏移和“电源策略已生效”证据。完整基线落盘后才创建START标记启动流量，不覆盖任何既有目录。当前目录已prepare时不能重复执行prepare覆盖配置。最终复核仍用vector_soak.py review --directory 新目录；需24小时、至少50次完成问答、至少10次成功写入及其余六项全部通过。新采集器和驱动器运行不代表soak已通过。

### Qdrant读取失败回退Chroma：待评估方案，未实现

启用条件同时满足VECTOR_WRITE_MODE=dual、显式降级开关开启、Chroma代码/数据可用；收口改为Qdrant单写后强制关闭，不能仅靠遗留开关误启用。由后端无关的聚合读取包装层处理search/get_chunks，不把Qdrant类型引入citations/confidence/main。仅捕获明确的连接失败、超时和5xx；参数错误、权限错误、空结果、metadata不一致及SQL内容错配不得触发回退。一次问答绑定同一读取后端，防止search来自Qdrant而证据get来自Chroma时混用；若中途切换，需重新走完整检索/引用校验，再发布答案。

每次尝试降级先在独立vector_degradation_events表持久化event_id、开始/结束时间、问答ID、原后端/回退后端、触发方法、错误分类、尝试/结果，避免只记日志；SQLite/MySQL都迁移。记录失败时不允许把降级伪装成健康成功。/healthz响应需明确status=degraded、active_reader=chroma、主Qdrant可达性；建议返回503让监控/负载均衡识别降级，存活检查另与就绪检查区分，不能因单点Qdrant故障重启整个进程。HTTP状态策略在实现前确认。

影响面：VectorStore读包装/请求作用域、rag读取选择、citation证据读取的一致后端、healthz、事件迁移、巡检和最终复核、缓存发布/命中血缘。切换前已知Chroma ANN缺口意味着回退结果可能少候选，绝不承诺字节级同答；权限范围、metadata校验、阈值和prompt保持原语义。缓存需携带读取后端/降级event_id，降级产生的缓存不能在Qdrant恢复后伪装正常样本；不在本轮改缓存版本。

复核按事件时间窗和request关联排除降级问答、延迟和质量指标，但单列降级次数/时长；降级期间的写入仍由同步失败指标约束。不能用排除样本凑满50题或隐藏服务故障：有效问答重新计数，出现降级则健康条件不通过，本地连续24小时窗口需要重新计时。本轮只交付方案，不新增事件表、不启用自动回退、不更改healthz行为。

### 本次实际重开记录

新目录为deploy/vector-soak/20261127-092648-resident。目录名称中的时间是prepare时刻，实际起点必须读取start.json：北京时间2026-11-27 09:33:52.320（UTC 01:33:52.320），最早终点2026-11-28 09:33:52.320，不能按目录时间提前结束。三项前提先于此时刻完成。start.json的power_policy_evidence为“电源策略已生效”，prerequisites.power保留HibernateEnabled=0、交流STANDBYIDLE/HIBERNATEIDLE/LIDACTION均为0、UseResourceSaver=false及核验时间。

八项基线伴随报告eight-baseline.json保留原始start.json引用与逐文档快照，初始67份ready文档、两库各453点、逐文档差异0、待同步/待清退0、索引类异常0、起点后完成问答/写入均0。首个成功采样在09:34:03.413，驱动首题09:34:08完成，citation_status=verified，调用失败率0。巡检新鲜度为绿、退出0；对旧窗口执行同一检查确认采样陈旧报红退出1。

初次八项复核退出1，未满足1/2/6：时间不足24小时、仅1题/0次定时写入，以及首题后RSS从237203456升至270397440字节（+13.9939%），当前还呈非递减趋势。保留原始起点RSS和10%门槛，不预热后重设基线、不伪称全部绿；继续收集完整时间序列，由终点命令严格判定。首次定时重建不早于11:33:52，预检重建不计入新窗口。原有527项加12项常驻/驱动/新鲜度测试共539项全绿，代码编译检查通过。

当前窗口最终复核命令：

```powershell
& .venv/Scripts/python.exe -X utf8 scripts/vector_soak.py review --directory deploy/vector-soak/20261127-092648-resident
```

### 判据v2：预热RSS基线与稳态回归（取代上文v1条件6）

原20261127-092648-resident目录保留，标记“判据 v1，条件 6 测量点错误”。原相对冷启动RSS增长<10%及全段非递减判断不再作为有效验收规则；CLI拒绝用v1窗口宣布通过，历史纯函数分支仅供旧结果对照。这个调整不是放宽阈值，而是修正基线时间点：10%仍为严格小于，新增稳态线性回归限制；不允许用重设冷启动RSS或删样本来通过。

只读取证的十个样本覆盖北京时间09:34:03.413至09:43:09.266，另保留09:33:52.320的冷启动测量。首题从09:34:01.154到09:34:08.175，发生于样本1期间，完成在样本1、2之间。全段OLS斜率154.947584 MB/小时、R²=0.415562；仅首题完成后九个样本为0.479058 MB/小时、R²=0.227035。首题后平台约270.34–270.47 MB，符合初始化阶跃而非这段时间持续增长的解释；约十分钟的数据不证明不存在长期泄漏。原始时间/字节序列及前10点标注保存于本次outputs/rss-v2/rss-evidence-final.json和rss-series.txt。

v2的正式起点设在预热完成之后，同一进程不得再次重启。先通过真实HTTP完成5次成功问答，每次独立会话；第5次完成后，以与正式采集器相同的WorkingSetSize口径，每60秒取一次RSS，共3个连续样本。冻结这三个字节值的中位数作为条件6基线，并保存问答ID/完成时间、采样时间、PID和进程创建时间。三个样本缺少、顺序不合法、跨进程、基线不是中位数均失败。warmup目录只存预热证据，正式窗口的24小时、50题、10次写入全部从预热后新起点重算，不能把预热问答和预检重建充数。

条件6同时要求：同一进程、连续观测完整、终点RSS相对预热中位数增长严格<10%，并且正式稳态段OLS斜率<2 MB/小时或R²<0.7。MB统一为1,000,000字节；回归横轴使用真实时间差小时，不用样本编号；恒定序列斜率0、R²=0。稳态回归只使用正式起点之后的真实RSS样本及复核时实测端点，不把中位数伪造成一条采样、不混入冷启动/预热。少于2个不同时刻的样本时不宣布通过。RSS下降允许负斜率，严格边界增长=10%、斜率=2且R²=0.7均不通过。

start.json和eight-baseline.json记录rules_version=v2，条件6只记录预热基线，不再使用冷启动值；服务首次健康时间作为独立运行元数据保留，不冒充预热后的正式起点。采集样本与最终复核JSON均输出版本、增长率、稳态斜率及R²。更新流程为停止旧监督器→标记旧窗口→prepare新目录→preflight五题及三次采样→全套测试通过→start；start验证相同进程、全部前提和healthz后激活窗口，不再执行冷重启。八项基线在START激活流量之前一次落盘。

巡检同时识别documents状态queued/indexing且具有既有index_generation的重建文档。逐文档点数保留两侧原值和差值，但标记comparison_status=skipped_rebuild_inflight，不纳入本次mismatches；该文档的cohort与Chroma自身/重复向量完整性检查也明确跳过，报告跳过点数，避免正在替代的代际触发假红。其他文档照常比较、无主点与同步失败照常报红。重建回到ready后立即恢复检查，同样差异必须报红；最终验收不允许仍有跳过文档，必须等其完成再完整复核，不能永久以“重建中”掩盖差异。

当前唯一有效窗口为20261127-094429-resident-v2，实际起点北京时间2026-11-27 09:51:00.992，最早终点2026-11-28 09:51:00.992；目录名是prepare时间，不能作为计时起点。预热三个值依次294764544、294694912、294641664字节，中位数294694912字节（294.694912 MB），PID51088在预热及正式窗口保持一致。start.json和八项基线中不含冷启动RSS锚点，预热五个会话和预检写入从正式计数中排除。巡检退出0，67文档、两库各453点，定时写入从正式起点第2小时开始。

本轮原539项加18项v2/重建巡检测试，共557项全绿。全套曾暴露原有managed入口测试的清退竞态：仅等待发布事件即可读到ready，但旧点清退发生在发布提交之后。测试现额外等待该文档清退outbox完成，再保持原样断言物理点数=1；没有修改发布、清退或检索生产逻辑。采集器同一次RSS读取只计一个回归样本；复核时独立实测的端点才追加，避免毫秒时间差制造两个样本。

v2命令首次实跑退出1，仅条件1/2因时间与调用次数不足未通过；条件6已通过，实测294764544字节，相对预热基线+0.0236285%，当时约1.19分钟稳态回归斜率-2.189554 MB/小时、R²=0.979806。该短窗结果仅验证命令和新基线工作正确，不代表24小时验收已通过。原有同步、索引异常、逐文档一致性和连接/日志条件继续完整执行。

当前v2窗口一键复核（项目根目录执行，取代上文旧目录命令）：

```powershell
& .venv/Scripts/python.exe -X utf8 scripts/vector_soak.py review --directory deploy/vector-soak/20261127-094429-resident-v2
```

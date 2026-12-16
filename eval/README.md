# 30题固定评估集

## 难例 v1 与开关复评（2026-12-02）

新增 `cases/eval_cases_hard_v1.json`，六类各5题，共30题、68条逐字支持句。
两份合成制度分别49682/49679字节，明确标注虚构演示数据，未加入原111份 manifest。
设计、指标与事前留存门槛在 `cases/README.md`，于首次实跑前以 `910d41b` 提交冻结。
SHA：`b05a1def9cebc9f2833364c2656634710276a226b08954395ae2940416c463d5`。

prepare/run 支持 `--dataset`，默认仍为旧30题。原文SHA和支持句由 dataset_support.py
校验；不固定30题才汇总，manual_review 独立排除。新题集另报片段级 recall@8、
完整要点覆盖和分类指标，原文档级 recall@5、旧标注及引用评分函数没有改。
启动时可设置 `QDRANT_COLLECTION_NAME`；默认仍为 enterprise_documents_v2。
hard prepare 要求全新 eval_hard_ 前缀集合，拒绝复用已有集合或数据库。

复现：`.venv/Scripts/python.exe -B eval/run_hard_experiment.py baseline|t2|t3`
每组独立SQLite、独立Qdrant集合，113篇全部ready，单worker、原模型/参数、缓存去重关闭。
手动启动须同时将 QDRANT_COLLECTION_NAME 传给 prepare 和 uvicorn。
兼容性实跑：`... run_hard_experiment.py compat --dataset eval/eval_cases.json --repeats 1`。
旧集回答25/30、recall@5=100%、库外正确拒答5/5、引用35/38=92.11%、P95=1978.992ms；
回答数与原 deep-optimization 的 T1 后基线相同，引用条数存在真实模型波动，没有重写结果。

难例 baseline 两轮均回答5/30、引用12/14=85.71%、recall@8=81.33%、近邻误答0/5，
P95=2643.806/2251.607ms。T2 两轮质量指标均相同，P95=4381.855/4207.765ms，
恶化1738.049/1956.158ms，保持默认关闭。T3 两轮均回答14/30、引用25/33=75.76%、
recall@8=81.33%、近邻误答0/5，P95=2281.298/2225.570ms；完整回答由2题增至7题。
同样9题从拒答转回答：H01、V01–V05、C01、C02、C05，无回答转拒答。
原预注册程序仅按近邻误答口径判定T3通过；用户随后明确“误答”包含旧版错误，
因此T3暂保持关闭，原门槛判定JSON保留，不回写事前规则，不把近邻0误答称为整体无误答。

长文类 recall@8=40%；槽解析未识别“谁”，四项要求只算两槽，实际预算8。
两轮已保存候选上的离线预算8/12消融，gold入模宏平均40%→70%，不是在线回答率A/B。
没有触发 workflow_context 的补全，不能据此声称相邻补全有效。同义类目标片段入模100%
却回答0/5，原信号显示 coverage=0，后续需分别验证同义覆盖和更密集的近义干扰，
不能只靠重排提高分数。T2的60次重排59次完全不变，语义耗时1937.293–2015.825ms。

### 问题记录 HE-001：历史制度内容被当作当前适用事实

逐条问题：V02“霜桥复核…保存21个自然日”、V03“星港封存…保存25个自然日”、
V05“岚谷验收…保存33个自然日”，两轮各发布一次，均来自2024制度的相同旧源片段。
旧源文档ID `64e60723f65b753905ea67e83384b0d6`，现行制度ID
`a27c5cfcb664f1ff0f1289855f30b5ce`。这是两份不同SQL文档，各自 chunk.version=
documents.version=1、usable=True；没有绕过 current_version 校验。
入口均为普通向量 retrieval；identifier rescue 未命中、workflow 未补入、cache关闭。
源首部明确写于2026-10-31废止、由2026版替代，但该适用性声明不在被选中的事实片段里。
归类为“适用条件/有效期判定问题”，不改检索、不对文件名年份或项目名做硬编码过滤。

基线两轮也记录了这三个旧源chunk的 generated 依赖和通过的引用检查，最终因
conflicting_evidence 拒答而未发布。潜在选源问题已存在；T3改变门禁后把它暴露为发布风险，
不是T3新增了旧版召回。历史stream原始模型span未持久化，不能逐字断言同一span，
只确认同一旧源片段被模型选择且通过核验。完整SQL身份、路线、依赖与检查证据见
`baselines/hard-v1-temporal-attribution.json`。后续时效发布门禁作为独立路径再测，不覆盖本轮数据。

### 用户追加第三条路径：时效发布硬门禁

事前四条件在 cases/temporal_guard_acceptance.md，首次新路径实跑前已提交于 b486817。
KB_TEMPORAL_PUBLICATION_GUARD_ENABLED 默认 false，仅在T3启用时生效。根据SQL源正文
首部的效力声明/日期形成proof，不读取payload权限，不按文件名年份、项目名或gold过滤。
只在发布核验中移除选中的失效片段，重算剩余覆盖；有缺口时新增temporal_coverage_gap硬拦截。
缓存复用也重验源声明；日期冻结在Settings/检查点，规则升级为confidence-v12-temporal-publication，
缓存隔离随之变化。支持明确首部效力声明，未知或非结构化适用条件仍需单独处理。

独立新库/新集合 `run_hard_experiment.py t3_guard` 两轮：均回答14/30，引用25/31=80.65%，
recall@8=81.33%，近邻误答0/5，逐条SQL来源核对后的旧版/过期发布引用均0，
P95=2357.196/2419.414ms。通过0旧源、至少12题、0近邻误答三项；未通过引用准确率
不低于基线85.71%一项。T3与新门禁继续默认关闭，不放宽标准。完整验收及proof见
baselines/hard-v1-guard-acceptance.json；最终决定另存hard-v1-final-decisions.json。

### 独立问题 HE-002：当前制度内的主体/字段适用性

V04问云汀恢复的封存期限55天，却额外引用当前2026制度中的星港封存49天。
引用所在文档和SQL版本均有效，属于主体/字段错配；时效门禁保留它是预期行为，
不是旧版本校验缺陷。不以硬编码项目名或新增检索过滤追指标。其他未命中包括
不对应主题的当前事实和短选项未命中冻结支持句，严格计分保持，后续单独处理。

最终检查：634项后端unittest、28项评估unittest、12项pytest通过；8轮难例240个SSE
及旧集35个SSE核对，原30题、评分、授权、距离转换、uuid5规则保持。原Qdrant集合
enterprise_documents_v2 的points_count前后均667。`render_hard_report.py --output <HTML>`
生成单页结论、全部8轮与分类CSV；原始结果不覆盖。

## 深度优化对照（2026-12-02，T1）

T1 保留整段原文选项，stream 按请求槽数分配 8～12 段证据。原始分支基线
`deep-optimization-t1-off-r1/r2` 回答均 23/30，引用均 30/34（88.24%），
P95 为 2777.950/3213.808ms；T1 `deep-optimization-t1-on-r1/r2` 回答均
25/30，引用均 37/41（90.24%），P95 为 2796.204/2190.567ms。
四轮 recall@5 均为 100%，库外误答均 0/5、正确拒答均 5/5，无 error/pending。
配对 P95 差异 +18.254/-1023.241ms；两轮不足以断言稳定性能收益。
X05、D01 从拒答变为回答；X04 的发布内容及引用变化，未改 gold。

固定参数为 qwen3.5:4b / qwen3-embedding:0.6b、temperature=0、
reasoning_effort=none、limit=12、distance=0.75、阈值80/60，缓存和去重均关闭。
每组独立新建 SQLite 目录、单 worker，确认 111 篇 ready 后才评估；原始 SSE、
轨迹、置信度事件保存在各轮目录。T1 基线使用改动前已启动且不热重载的服务。

后续组可用 `.venv/Scripts/python.exe -B eval/run_deep_optimization.py <新组名>`
建立新夹具并连续执行两轮；`--semantic`、`--v2` 分别开启 T2、T3。
该脚本拒绝覆盖已有夹具/输出，随机生成的密码仅传给子进程。
`eval/summarize_deep_optimization.py --output <csv路径>` 从冻结结果汇总
回答率、引用准确率、recall@5、库外误答数、发布引用数、P95及异常数，
并核对 30 题完整性和数据集 SHA-256。汇总见 `baselines/deep-optimization-summary.csv`。

## T2 语义重排对照（2026-12-02）

`KB_SEMANTIC_RERANK_ENABLED` 默认 false。启用时按相同 chat 模型批量给候选打
0～100 的语义相关性分，融合为 `max(lexical, 0.5*lexical+0.5*semantic)`，
写回 `rerank` 供选证据和置信度门禁消费；外层 retrieval/rerank 的 0.55/0.45
权重不变。任何异常、超时或不完整/重复/越界/非数值 JSON 整批回退原词面分。
调用者总等待上限 2s（含调度开销实测约 2000～2016ms），后台最多一个无重试的
provider 请求；异步入口在线程池执行。耗时写入已有 request_timing。
缓存启用态加入算法版本，关闭态命名空间保持原值；检索分与去重共用一个函数。

`deep-optimization-t2-off-r1/r2`：回答均 25/30，引用均 37/41（90.24%），
P95=2521.934/2547.459ms。`deep-optimization-t2-on-r1/r2`：回答均 25/30，
引用 37/41（90.24%）与 37/40（92.50%），P95=4347.517/4507.832ms。
四轮 recall@5=100%，库外误答 0/5、正确拒答 5/5，无 error/pending。
两轮配对 P95 恶化 **1825.583/1960.373ms**，超过 300ms，故不启用。
70 次请求（含追问首轮）重排分数及顺序与关闭态完全相同；语义阶段
min/median/max=2000.338/2008.486/2015.422ms，符合超时回退表现。
没有保存 provider 结果状态，不能逐次断言是超时还是刚好同分；不能把第二轮少一条
未命中引用归为重排收益。在本机模型和该延迟预算下未证实质量收益。

验证：611 项 unittest 通过，覆盖正常融合、异常、严格 JSON、超时、并发占位回退、
耗时、关闭态和缓存隔离；另将原始 rerank 函数与新关闭态比较 500 组固定随机
候选（6000 段、5类问题）得分、顺序、字段完全相同。T1 的 12 项 pytest 也已通过。

## T3 置信度对照（2026-12-02）

`KB_CONFIDENCE_V2_ENABLED` 默认 false。按用户进一步明确的方案 2：
软门禁 incomplete_coverage / scope_mismatch / conflicting_evidence 保留 raw_score、
等级最高 medium，不再重复惩罚 coverage 已计入的缺口；覆盖为 0 或至少两个明确
子问题未覆盖时升级硬门禁。missing_evidence / invalid_citation 维持
`min(raw_score, medium-1)` 并拒答；硬门禁优先，没有硬门禁时 ambiguous_query 独立澄清。
未覆盖例外会保存 zero_coverage / multiple_uncovered_slots 以及 gate_policy，便于复核。

检索/重排信号对每个独立已引用 chunk 计一份权重（各文档权重等于其证据条数），
重复引用同一 chunk 不增加权重。最弱分、chunk_id 和告警另存 signals，不再用于压分。
新规则为 confidence-v11-tiered-evidence-mean，关闭态保留 v10；开关在本轮 Settings
和图检查点中冻结，缓存 namespace 随版本/开关隔离，历史事件不重算，未新增表或埋点。

`deep-optimization-t3-off-r1/r2`：回答均 25/30，引用均 37/40（92.50%），
P95=3141.208/2346.536ms；`deep-optimization-t3-on-r1/r2`：回答和引用相同，
P95=3206.262/1879.647ms。配对 P95 差异 +65.054/-466.889ms。
四轮 recall@5=100%，库外题 **误答均 0/5**、正确拒答 5/5，无 error/pending。

逐题处置变化：第 1 轮拒答→回答无，回答→拒答无；第 2 轮两个方向也均无。
30 题的双轮处置/分数/覆盖/门禁清单见 `baselines/deep-optimization-case-changes.json`。
X05 两轮为 74.29→75.36 分；D01 两轮为 71.95→78.58 分；均回答且覆盖 1/1 槽，
没有触发例外 3。不存在为了发布放宽覆盖例外的情况。
T1 后本集合已回答全部 25 道正例，T3 未测出额外回答率或引用收益，继续默认关闭。
本轮没有用反馈数据拟合阈值或宣称已完成标定；80/60 保持不变。

## 最终检查与复现

最终全量 unittest **625 项通过**；单独收集的 pytest 函数测试 **12 项通过**。
新增测试精确验证单项缺口保留 raw_score、medium 不继续降级、两项缺口/零覆盖
硬拦截、引用硬门禁优先、独立澄清、按证据条数均值、重复引用不加权、旧事件不变、
缓存切换隔离；既有测试没有删除、跳过或放宽。
T1 的三处旧选项列表断言按需求更新为完整精确列表，另加强整段原文来源核验。

`verify_deep_optimization.py --output <JSON>` 只读核对 12 轮、360 道计分题、420 个
原始 SSE 哈希、冻结题目与标注、重新计算的指标、limit=12、80/60 和规则版本。
最终硬门禁优先分支补充后，对 420 个已保存事件重放最终处置，均与实测一致。
`check_deep_optimization_compatibility.py --output <JSON>` 提取原始 `6a08427` 的
实际 rerank/assess 函数，与新关闭态比较 500 组固定随机样本：6000 个重排候选、
500 组置信度的字段、数值及顺序完全一致。各核验结果 JSON 位于 baselines。
`render_deep_optimization_report.py --output <HTML>` 生成完整 A/B 表和 T3 全部逐题对照。

冻结数据集 SHA-256：`03d26c3285935909690beb759e616a42ec085432681ea925db5842761718323e`。
Qdrant、SQL 授权、distance 转换、uuid5 point ID、单 worker 和应用事务规则未改。

## 当前v2及分批对照

当前默认`eval_cases.json`为enterprise-eval-30-v2。只给S01、D01增加`citation_judgement`语义点规则：每个点的概念须同时满足，各概念允许同义表达，且文档ID与原文核验仍须通过。规则位于`judgement.py`，不调用模型当裁判。其余28题仍使用原支持短语。`datasets/enterprise-eval-30-v1.json`及旧时间戳基线保留，expected_doc_ids与expected_answer_points未改。

修正规则对旧响应单独复核为26/29=89.66%，这只是标注效应；第一批真实重跑也为26/29。随后每批单独重跑30题（含5对追问共35轮），采用批次为batch1、batch2、batch3p、batch4d。引用准确率为89.66%→89.66%→90.91%→91.89%，回答率70%→73.33%→76.67%→83.33%，拒答率30%→26.67%→23.33%→16.67%，P95为2065.782→2182.999→2192.480→2223.312ms，recall@5始终100%。每次均为冷缓存真实模型；重跑期间保持limit=12、distance=0.75、阈值80/60与模型参数不变。

各批结果存于`baselines/quality-20261128-204636-batch1`、`quality-20261128-205048-batch2`、`quality-20261128-213213-batch3p`、`quality-20261128-213450-batch4d`。第三批中间失败版本及第四批复测也保留，没有用后一次结果覆盖前一次。第四批相对最终第三批仅confidence.py变化，prompt和v2标注字节一致。

最终34/37的3条未匹配引用为X03的预算/询价与禁止先下单条件、F02的超标事前审批；它们有原文且与问题相关，但未命中冻结短语集，因此仍按未匹配记录，不追加修改标注或重算指标。下文v1说明与旧去重试验数字作为历史口径保留。

最初v1集合按现有 `backend/example_documents` 人工标注，原件见`datasets/enterprise-eval-30-v1.json`：单文档事实10题、跨文档5题、部门专属5题、库外拒答5题、追问5题。v2保留同一批问题、文档ID与答案要点。追问题各带首问与承接关系；30题运行共35轮。

每条有固定 `expected_doc_ids`、`expected_answer_points`、期望处置与部门；正例另有支持短语、原文路径与SHA-256。拒答题的文档集合为空。语料是原有111份演示文档，不代表正式业务67份文档上的效果；文档级权限沿用原manifest。库ID固定，原有导入器可重建相同文档ID。

## 指标口径

- recall@5：按现有rerank取前5个chunk，统计每题命中的期望文档比例，再对25道正例宏平均。是前5片段对应的文档级召回，不是前5份去重文档，也不是原始向量召回率。拒答题排除。
- citation_accuracy：引用必须同时通过原文接口200、`match == excerpt`、包含该题预先标注的任一支持短语；正确数/全部发布引用数。是严格短语匹配的引用精确率，不代表全部要点完整；可能低估其他等价原文，故逐题保留文本供人工复核。
- refusal_rate / answer_rate：最终refuse / answer轮数各除以30。异常另计error，不当拒答。追问只统计末轮，首轮证据另存。另报5道库外题正确拒答数。
- P95：30个末轮从stream请求开始到完整SSE结束的耗时，最近秩 `ceil(30*0.95)=29`；不含登录、建会话、引用核对与追问首轮。首次请求热身耗时保留。

## 建立隔离夹具并重跑

准备独立Qdrant后，从项目根目录设置环境。使用新生成的随机密码。

```powershell
$env:KB_DATA_DIR='C:/path/to/new-eval-data'
$env:QDRANT_URL='http://127.0.0.1:16395'
$env:EVAL_PASSWORD='<独立随机密码，至少12字符>'
$env:KB_CACHE_ENABLED='false'
$env:KB_DEDUP_ENABLED='false'
.venv/Scripts/python.exe eval/prepare.py
.venv/Scripts/python.exe -m uvicorn main:app --app-dir backend --host 127.0.0.1 --port 18095
```

确认111份文档均ready后，另一个使用同样EVAL_PASSWORD的终端运行：

```powershell
.venv/Scripts/python.exe eval/run.py --url http://127.0.0.1:18095 --db C:/path/to/new-eval-data/app.sqlite3 --output eval/baselines/<新时间戳> --phase baseline
```

正式界面的evaluation_samples采用Badcase来源且不支持成对上下文；本集合不伪造Badcase入库，通过真实stream路径覆盖追问。prepare拒绝覆盖已有数据库，不清空任何业务数据。

## 首次去重任务的历史基线与字节比较（保留）

基线为 `baselines/20261128-202049`（Asia/Shanghai），含锁定集合副本、111文档清单、原始SSE、原始模型输入和逐题confidence_events/检索轨迹。模型qwen3.5:4b、embedding qwen3-embedding:0.6b。limit=12、distance=0.75、置信阈值与prompt保持原值，评估使用冷缓存。

recording_proxy.py在本机录制模型/embedding请求与响应；replay严格匹配，缺记录返回409。sandbox_app.py仅供隔离试验，记录原answer_prompt返回值并固定建会话UUID序列，生产继续导入main:app。同SQLite快照、向量实例与UUID序列重放，比较含ID的完整SSE体，排除HTTP Date等传输头；不删除或归一化响应体字段。关闭开关30题加5个首轮共35个SSE体字节全部一致。重放耗时不用于性能比较。

开启实测保留首次真实模型结果：recall@5=100%、citation_accuracy=23/28=82.14%、refusal_rate=30%、answer_rate=70%、P95=2278.926ms。基线为100%、24/29=82.76%、30%、70%、2199.742ms。35轮模型输入全部一致、文内折叠0次；不能声称质量或性能改善。`KB_DEDUP_ENABLED`保持关闭，不采用跨文档折叠。

最终处置结论：跨文档折叠会破坏文档独立可检索语义；单文档折叠对当前语料无效果（实测 0 次）。重复内容通过语料治理解决，不在检索层处理。

后续异常诊断保留首次基线的9条拒答及5条引用短语不匹配记录。人工相关性复核与原严格短语指标分开记录；不因人工认为补充原文相关而修改gold、expected_doc_ids、expected_answer_points或24/29原计分。

## 图回路评估

对相同隔离夹具分别设置 KB_REWRITE_ENABLED=false 和 true，运行 `eval/run.py --graph`，其余参数与上述 30 题评估一致。每个分组使用新的输出目录，保留原始 SSE 与 results.json。原始 stream 评估继续使用默认入口。新增子查询记录可在逐题 trace.rewrite_trace 查看。命中率按 candidate_count>0 的子查询数除以全部子查询数计算，新增片段率按 new_chunk_count>0 计算。质量指标继续使用冻结的 v2 标注。

## 逐题只读诊断

运行 `python eval/diagnose.py --a <baseline目录或results.json> --b <graph目录或results.json>`，标准输出为 Markdown。默认读取历史 batch4d 的 results.json 作对照，可通过 `--reference <历史目录或文件>` 指定其他结果。使用 `--report unanswered|citations|regression` 单独输出一份报告，`--format json` 输出结构化诊断。

脚本仅读取本地 JSON，沿用已保存的正确性标记。报告按末轮 cases 统计，库外正确拒答单列，未答题展示原始原因、已保存 gates、覆盖数和改写子查询。引用报告列出源校验失败、已验证但 gold 未命中、标记缺失或不一致三类，逐条保留原文和冻结支持短语。已知三条通过题目 ID、文档 ID、原句完全相同来识别。

results.json 未保存的 gates 或 retained_prior_answer 显示为“未记录”。`--audit-a`、`--audit-b` 可补充本地离线回放摘要，例如既有 self-rag-validation.json 的 rewrite_audits。补充前核对 dataset_sha256、answer_id 和 rewrite_trace。工具可显示 retained_prior_answer 已触发的题目，同时保留该值的来源。

## 单题深度归因

使用 `python eval/case_dive.py --case X05 --output <已有评估目录> --db <对应app.sqlite3>` 输出单题 Markdown，`--format json` 输出完整结构。--output 表示已有评估输入目录；报告写到标准输出。脚本只读打开 SQLite，核对置信度事件 ID、回答正文、检查点身份以及原始 SSE 哈希。

脚本优先读取 trace 的 excerpt，再取同轮 graph 检查点保存的候选全文，最后才使用数据库同版本 chunk；数据库补全文会明确标注来源及历史完整性限制。默认读取 --db 同目录的 graph_checkpoints.sqlite3，可通过 --checkpoints 显式指定。检查点仅解码 json/msgpack 的基础数据，忽略对象扩展，不启用 pickle 或动态对象重建。

逐支持短语判断 A（召回无期望句）、B（已召回但模型可选 span 无期望句）、C（模型提交期望句而保存的逐段 reports 判为无效）。当期望句已送入模型而模型漏选时，明确标为“三类之外：模型未选择期望句”。缺少原始生成或逐段 reports 时标记无法确定。citation_checks 不带 segment 索引，因此逐段结果以同轮检查点 reports 为准，数据库记录按 evidence number/chunk_id 展示关联，不重新调用引用或覆盖判定。

## 覆盖补全评估

沿用 `eval/run.py --graph`，分别设置 KB_COVERAGE_REPAIR_ENABLED=false 和 true，其余模型、阈值、标注和 KB_REWRITE_ENABLED 参数保持一致。为两个分组指定独立结果目录。逐题 trace.repair_trace 保存本轮原输出、反馈的槽及 evidence/span、模型返回、新增 segment 和 coverage_before/coverage_after，原始 SSE 同时保留。

补全只合并模型返回的选择和此前已核验片段。已核验片段仍可能未命中冻结支持短语，严格引用准确率按既有标注计算，保留每条引用供归因。

补全评估同时保留 kept-all 和受保护撤回两个分组。撤回分组逐条记录原句、doc_id、evidence/span、所有槽的 coverage_match 结果、gold_match，并用既有 citation_match 对撤回记录独立复核。gold 支持短语和 semantic_points 采用冻结文件原规则。若撤回复核中出现 gold 命中，必须停用相应撤回并保留 kept-all 结果；不通过改变标注掩盖引用回退。


图评估将 SSE `interrupted` 记录为 `action=pending`，保存 start/terminal 的 answer_id 和 decision。汇总独立输出 pending、refused、answered、errors，等待负责人处理不计入运行失败。拒答率、引用准确率继续使用原有公式，完整保留原始 SSE。

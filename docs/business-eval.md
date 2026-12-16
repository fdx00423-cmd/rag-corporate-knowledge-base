# 业务盘评估脚手架

> **无 gold 组不产生准确率，不参与任何准确率结论。**
> 无 gold 的业务题只能回答“答没答”，不能回答“答得对不对”；想得到后者必须先补支持原文。

本工具只负责一次可追溯的隔离实测，不自动生成或修改 gold，不把演示集成绩外推到业务盘。每次使用新 SQLite 数据目录、新 Qdrant 集合和新 HTTP/SSE，会保留失败批次。无需新依赖，使用现有 `.venv`。

## 题集格式（business-eval-v1）

题集是 UTF-8 JSON 对象，必需包含 `id`、`corpus_sha256`、`cases`。每题必填 `id`（唯一、安全文件名字符）、`question`（非空）、`department`（部门名或 null，null 表示公共员工）。可选 `expected_action`（answer/refuse）、`expected_doc_ids`、`expected_answer_points`、`supporting_quotes`、`notes`，以及 `category`（默认 business）、`anchor_question`（保持旧多轮集语义）。

```json
{
  "id": "my-business-eval-v1",
  "corpus_sha256": "用 --hash-only 得到的64位摘要",
  "documents": [
    {"path": "财务/差旅.md", "classification": "shared", "department": "财务部"}
  ],
  "cases": [
    {
      "id": "B01", "question": "住宿标准是多少？", "department": "财务部",
      "expected_action": "answer", "expected_doc_ids": ["财务/差旅.md"],
      "expected_answer_points": ["每人每晚500元"],
      "supporting_quotes": [{"document_id": "财务/差旅.md", "quote": "住宿每人每晚500元。"}]
    },
    {"id": "B02", "question": "流程如何办理？", "department": null, "notes": "待人工补支持原文"}
  ]
}
```

`documents` 可省略（全部公共 shared）；提供时必须覆盖所有文件，不能遗漏或多列。classification 为 shared/restricted；restricted 仅管理员可见，题目始终以员工账号提问，不提升权限。文档部门和题目部门须属于账号映射中的已登记部门，未知部门立即报错。相对路径使用 `/`，区分大小写；为配合原上传接口，文件 basename 必须唯一。

文档引用使用语料相对路径，不依赖每轮随机 SQL ID。为兼容旧集，可在 documents 条目提供 `aliases`，保留原 expected_doc_ids/gold_evidence；runner 将它们映射到本轮上传的 SQL ID。旧集的 expected_department 可以作为 department 的兼容输入；两者同时出现且不同会报错。既有题集无需修改，生成一份独立适配副本即可。

`supporting_quotes` 推荐上述逐文档对象格式；单一 expected_doc_ids 时也支持字符串数组。旧 `gold_evidence[].supporting_quotes` 同样支持，且旧 source_sha256 会核对。非空支持句必须能在导入后解析原文中逐字找到，否则停止。不得由模型回答回填支持句。只有确实提供支持原文的题才进入 **gold** 组；仅有 expected_action/expected_doc_ids/expected_answer_points 仍属 **no_gold**。gold 题缺省 expected_action=answer，缺省 expected_doc_ids 取支持句文档。

引用准确率直接复用 `eval/judgement.py:citation_match`：引用源核验 API 返回的 match 必须等于发布 excerpt，且通过原评分函数才算正确。旧题保留其已冻结的 citation_judgement（包括原 semantic_points），普通业务题默认逐字支持句判定，不增加宽松语义判断。expected_answer_points 只是供人工复核，不自动声明答案正确率。无 gold 题即使引用源可核验，也不产生 gold_match、correct、引用准确率或 recall。

## 语料和摘要

请将本批实际要测的文件复制到单独目录，不要直接指向业务共享盘。目录中只放 `.pdf/.docx/.md/.markdown/.txt/.xlsx`，递归导入；题集、报告和元数据放在目录外，符号链接拒绝。默认所有文件都导入，绝不静默忽略不支持的文件。

`corpus_sha256` 算法为 business-corpus-sha256-v1：相对 POSIX 路径的 UTF-8 字节排序（无换行/Unicode 归一化），哈希初始字节为 `business-corpus-sha256-v1\0`；对每个文件依次加入路径字节长度（8字节大端）、路径字节、原文件长度（8字节大端）、原文件字节。长度分帧防止连接歧义。移动根目录不变，更名、增删、任意字节变化都会改变摘要。manifest 同时记录逐文件摘要、大小及上传映射。题集 SHA-256 为 JSON 文件原始字节（包括空白），另记实际 limit 和选中题号。

- 单文件上限 **10 MiB**；超过时人工按有意义的小节拆分，并同步文档引用和支持句，不能截断冒充完整文档。
- PDF 最多 **300 页**；加密 PDF 拒绝，先由资料所有者合法解密后重新准备。扫描 PDF 走现有 OCR，最多 **35 个需 OCR 的页面**；本地 OCR 模型必须提前就绪，离线缺失时停止，不能联网临时下载。
- DOCX/XLSX 解压总大小上限 **40 MiB**；DOCX 表格不索引，应另存 XLSX。XLSX 最多 **20 张表**、单表 **10000 行/128列**、单格 **4000 字符**；仅可见表及已缓存的公式结果参与索引。
- 单页/单段超过 **700000 字符**会失败；建议文本 UTF-8。排版、OCR、拆分都会改变可核验原文，应重新制作 gold 与 corpus_sha256。
- 任一导入失败、索引 failed 或未在 ready 超时前就绪：停止并保留 error/manifest/server.log，不能跳过文档继续提问。

## 运行约定

先确保本地 Qdrant 与模型服务已经存在并运行，工具不安装依赖、不拉取镜像、不下载模型。模型配置使用现有环境变量（MODEL_BASE_URL、CHAT_MODEL、EMBED_MODEL 等），可以由操作者事先加载本地 `.env`；不要将密钥写入题集或报告。

runner 自己初始化并启动一个评估后端，`--url` 必须是空闲的 loopback HTTP 地址；`--db` 必须为新目录下的 `app.sqlite3`。父目录就是本轮 KB_DATA_DIR，不能使用 backend/data，不能复用任何已有目录。output 也必须全新且在语料目录外。集合自动生成 `eval_business_<uuid>` 并检查不存在，结束保留供复核。所有服务请求禁用 requests 的环境代理。

```powershell
# 先计算摘要，人工写入题集；不要把 cases.json 放入 corpus
.venv/Scripts/python.exe eval/run_business.py --corpus D:/eval/corpus --hash-only
$env:EVAL_PASSWORD = '至少12字符的本地临时口令'
.venv/Scripts/python.exe eval/run_business.py --corpus D:/eval/corpus --cases D:/eval/cases.json --output D:/eval/run-001 --url http://127.0.0.1:18120 --db D:/eval/data-001/app.sqlite3 --limit 3
# 完整批次必须换新 output / db，去掉 --limit
```

`--password` 可代替 EVAL_PASSWORD，但命令行可能留在 shell 历史中；不保存密码或登录令牌。`--emails accounts.json` 是部门到登录名的 JSON 映射（登录接口仍使用 username），必须含 `admin`、`public` 两个键，其余键为登记部门；全部在隔离库中创建，口令相同。例如 `{"admin":"operator@example.test","public":"public@example.test","财务部":"finance@example.test"}`。省略时复用 prepare 原有 eval_admin/eval_public/eval_finance/eval_dev/eval_hr/eval_purchase 账号；不在映射中的部门要显式提供账号。`--ready-timeout` 默认1800秒，`--request-timeout` 默认180秒。

## 报告解读

README.md 和 results.json 顶部都带醒目 no-gold 声明。summary.csv 按 `group`（gold/no_gold/all）和 `category`（具体类别及 overall）汇总；cases.csv 每题一行。无 gold 组只报告样本数、回答数/回答率、发布引用条数和耗时（均值、P95）；所有准确率列留空，JSON 中直接省略这些字段。混合批次的 all 组也只给这些运营指标，准确率只在 gold 子组内比较。全 gold 批次保留原 run.py 的 metrics 字段以便直接核对。

gold 的 citation_count 为进入评分的发布引用数；correct_citations 为源核验且通过 gold 判断的引用数。0 条引用时 accuracy 为 null/CSV空白，绝不写成100%。recall_at_5 与旧 runner 一样按预期 answer 题计算，检索排名来自 SQL trace。citation-audit.csv 只包含 gold 引用；全无 gold 时只有表头。no_gold 的引用源核验记录另保留在 evidence 中，无正确性标签。

原30题固定集中25题有支持原文，另5题库外拒答没有支持原文；适配副本会得到25题gold/5题no_gold。与旧 runner 对照时，将整体 answered/answer_rate 对齐 all，将引用准确率和 recall 对齐 gold；不把旧集的“预期拒答”标签擅自升级为支持原文，也不要求混合 all 组重新产生准确率。

每题保存原始 SSE（anchor 也单独保存）、retrieval trace、全部 confidence_events、引用核验响应。manifest.json 记录语料/题集摘要、代码 HEAD/工作区差异摘要、模型文件指纹或不可用原因、配置摘要、独立集合和阶段耗时；失败时 status=failed，不把部分结果标成完成。报告包含资料正文与引文，请按业务资料权限管理，不要随意提交。

不能跨 corpus_sha256、题集SHA、gold覆盖率/类别构成、模型指纹、功能配置、缓存策略、代码版本或硬件直接比较准确率/耗时。--limit 是冒烟，不能代表全量成绩。answer 是系统发布动作，不能推导答案完整、业务正确或适用性全部通过。

## 复用边界与自证

账号创建直接复用 prepare 的公共辅助函数；上传走产品原有 `/api/kbs/{id}/documents`，解析、OCR、切块、embedding、索引全由既有 worker 完成。SSE 解析和聚合分别复用 run.parse_stream/run.metrics，引用判定直接调用 judgement.citation_match。runner 只做隔离编排、路径映射、输入校验和报告，不另造 ingest 或评分算法。

### 2026-12-04 自证结果

证据目录为 [business-harness-20261204-v2](../eval/baselines/business-harness-20261204-v2/README.md)。只用了111篇虚构演示文档及本仓库自造的5篇迷你文档，没有打开真实业务资料。两套模型均来自127.0.0.1的现有 Ollama；Qdrant 为本机已有镜像 `qdrant/qdrant:v1.20.0`，以 `--pull=never` 启动在16333端口、关闭 telemetry。没有安装依赖、联网拉取或访问外部模型服务。

**30题：** 新 runner 与未修改的 `eval/run.py` 各自使用全新 SQLite、Qdrant 集合和会话，各发30题真实 HTTP/SSE。两者都是25/30回答、37/39引用正确（94.8718%）、recall@5=100%。[逐题对照](../eval/baselines/business-harness-20261204-v2/paired-cases.csv) 30行的动作、按语料路径归一后的有序引用、定位、源核验和评分完全一致，无需对本次两个runner的差异使用漂移豁免。新 runner 的39条引用还直接用未改动的旧题集标注重新评分，全部一致，见 [评分口径核对](../eval/baselines/business-harness-20261204-v2/scoring-parity.json)。P95分别为2134.8521/2244.534毫秒，独立批次的耗时不要求相等。

原口径未匹配的引用没有美化：[逐条记录](../eval/baselines/business-harness-20261204-v2/citation-errors.json) 留下D01“资料缺失时在系统中明确退回原因及补充清单；”和F02“超出标准须在预订前取得部门负责人和财务负责人的书面批准。”。前者属于 [既有D01登记](field-applicability-rollout-v2.md)，后者在 [旧评估说明](../eval/README.md) 中已经登记为“有原文且相关，但未命中冻结短语”，不能直接称为业务错误，也不是新增豁免。两条在两套新请求中相同，都保留在39条分母及逐题核验里。本次证明脚手架与当前原runner水位相同，不声称达成旧上线规则的37/38原始门槛，更不代表真实业务题已正确。

全部30题的运行时 confidence_events 为 `confidence-v15-field-binding`；保留实际 signals、检索trace及anchor原始SSE。模型名称与文件digest见两侧manifest。独立数据库中的数字message ID可以相同，五道确定性拒答的SSE字节也恰好相同；新请求的证据是不同数据目录、集合、会话及各自服务日志，不能以“SSE哈希必须不同”替代新请求证明。

**迷你集：** [5篇文档和3题](../eval/fixtures/business-mini/cases.json) 中M01/M02各发布1条正确引用，有gold组2/2、100%；M03回答并发布1条引用，但没有任何准确率或正确性标签。再对“会议申请.md”增加一行虚构说明，使用新数据目录/集合完整重测3题：语料摘要由 `6a10c809afb2de0b1f25299b62e68a55b2b8443de8e35af7472cdbbc410f5851` 变成 `ea2bf0c4c89e7d48cf52051b8e0ab9152dea511b688efef8e9d43474b64e3560`，题集摘要也随记录的语料摘要变化，见 [mini-validation.json](../eval/baselines/business-harness-20261204-v2/mini-validation.json)。

[真实失败边界验证](../eval/baselines/business-harness-20261204-v2/guardrails.json)：未知部门即使在limit之外也退出1；旧语料摘要与新目录不符退出1；损坏文本索引failed后退出1并保留manifest，提问数0。另用全无gold的M03加 `--limit 1` 新跑，准确率字段全部省略/CSV空白，citation-audit.csv仅表头。单测还覆盖queued/缺文档超时停止，不能跳过。

首个迷你预检曾因Windows继承的空 `GIT_CONFIG_VALUE_0` 在显式子进程环境中丢失而退出，尚未发问；来源读取现已独立处理宿主注入的Git配置三元组。演示预检又发现原6账号映射未覆盖行政等部门，明确退出，随后为该批显式提供完整账号映射。两次都未复用失败批次的数据库或SSE，失败说明保留在证据目录。

测量时的HEAD、dirty状态和实际源文件哈希均在manifest，不能仅凭HEAD推断未提交源码。收集后仅针对同一批结构化证据重新导出报告，收紧混合all各类别的空白准确率；没有读取/回放旧SSE或重发请求，`report_export` 单独记录导出源码SHA和时间，不伪称新的一轮。

### 时长估算与复现

本机小型Markdown、单worker、相同本地模型条件下，111篇索引/启动32.803秒，30题（含5次anchor）37.224秒，总计70.030秒；5篇/3题首次19.809秒，另一新集合13.040秒。经验规划可先按 **8–12秒固定开销 + 每篇小文本约0.2秒 + 每次实际提问约1–1.5秒** 估算，anchor另计。不是承诺或全格式吞吐基准；长文、扫描/OCR、模型冷启动、不同GPU/并发会显著增加时间，先对本批 `--limit` 冒烟再估时。limit仍会导入全部语料，不能用它估算只导入部分文档的时间。

自证驱动为 `eval/verify_business_harness.py`；只接受loopback模型地址，不触碰业务盘。先自行启动16333端口的本地Qdrant；每次换一个batch名，顺序执行（mini包括修改语料后的新跑）：

```powershell
.venv/Scripts/python.exe -B eval/verify_business_harness.py --batch my-business-proof --phase mini
.venv/Scripts/python.exe -B eval/verify_business_harness.py --batch my-business-proof --phase demo
.venv/Scripts/python.exe -B eval/verify_business_harness.py --batch my-business-proof --phase reference
.venv/Scripts/python.exe -B eval/verify_business_harness.py --batch my-business-proof --phase compare
.venv/Scripts/python.exe -B eval/verify_business_harness.py --batch my-business-proof --phase guardrails
```

Windows新克隆为复现冻结字节应使用 `git clone -c core.autocrlf=false`；换行符变化也是真实哈希变化，不能自动归一掩盖。CI验证使用预热的本地npm缓存、`npm_config_offline=true`/`npm_config_audit=false`，强制GBK初始输出后直接执行 `python -B scripts/ci.py --strict`，无需 `-X utf8`。

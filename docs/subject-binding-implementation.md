# 主体绑定实现与复现

事前口径为独立提交 `7aba99b` 的 `subject-binding-decision.md`，不随迭代修改。
`KB_SUBJECT_BINDING_ENABLED=false` 为默认值；T3和时效门禁的既有默认true不变。

## 三态与源文结构

`backend/subject_binding.py` 复用 confidence.normalize、terms、short_topic_parts，
按短子句提取对象和字段；纯时间条件、无法消解的回指、过长的不确定描述不当作主体。
问题回指先沿用 question_memory.current_request 的既有继承结果。没有主体不干预模型输入。

候选已经通过 SQL 授权及当前存储版本检查后，才附加该源文的结构上下文。
段落明确所有者优先，回指沿同段最近明确主体或所属章节回溯；不把主体名必须在span中
作为合法引用的条件。XLSX和Markdown表格按行找主体，无法定位唯一单元格时为unknown。
不读取向量payload权限、不增加召回文档，不改变distance/point ID规则。

输出bound、unbound、unknown。unbound需要同字段和明确的其他所有者；仅缺少主体词不足以
确认为unbound。通用阶段标题与部分主题重合保留unknown。字段及主体分别比较；不从答案数值
反推归属。量化问题的优先提示只复用已有数值/单位检查来判断字段是否有直接答句。

## 选择、发布及缓存

选择前稳定优先bound候选，保留原retrieval/rerank分数及原有预算。模型首轮将明确错误主体的
选项置入私有备选快照，unknown仍可选；现有时效规则判失效的同主体来源也作为备选，避免
主体优先排序把旧源推回模型。没有正向绑定且整个上下文将被删空时恢复原选项。
单字段存在干预时，额外给出词面重合最高、同分时最短的直接答句preferred_spans提示；unknown仍在同一响应schema，
不以主体未知拒答。普通无竞争请求沿用原提示与顺序。

发布门禁只在同一字段存在bound候选而所选同字段引用全部unbound时记subject_mismatch，
沿既有低置信动作处理，不新增动作类型。混合bound/unknown不能触发这条一票拒答。
主体绑定规则使用confidence-v13-subject-binding；关闭时原规则版本及snapshot不变，
历史事件不重算。graph检查点保存开关，新开启模式与原缓存namespace隔离。

所有绑定信息为私有选证/诊断数据；公开引用仍来自SQL逐字校验的源句。
request_timing记录结构上下文、选择与门禁耗时；端到端P95仍包含全部工作，不扣除开销。

## 可复现命令

在仓库根目录使用 `.venv/Scripts/python.exe -B eval/run_subject_binding.py <组名> --batch <全新标签>`。
C0/C1为难例关闭/开启，O0/O1为旧30题关闭/开启；每组自动两轮，拒绝覆盖旧目录。
全部组固定T3、guard和两个T1开关true，T2/缓存/去重false。每组新DB及新Qdrant集合。

实验后逐条审核发布引用，保存独立审计ledger（问题、源ID、locator、逐字原文、实际主体、
被问主体、依据）。它不是运行时三态的输出，不改任何gold或原results.json。
`eval/subject_binding_metrics.py --batch <标签> --audit <ledger>` 复算旧指标，核对原始SSE、
模型指纹、所有运行时代码SHA、预注册先后及SQL原文，再输出六项判定与旧题非回归。
`eval/subject_binding_attempts.py --audit <ledger>` 登记全部开发迭代、失败和中断，不挑选轮次。

## 适用边界

这是保守的词面和文档结构绑定，不是通用实体识别器；无显式归属或复杂语义仍可能unknown。
主体对齐也不等于字段完整：原评估器仍完整计入无关字段、冗余原句及缺答。
是否满足准入必须以实际两轮结果为准，不能用单个问题修好代替整套验收。

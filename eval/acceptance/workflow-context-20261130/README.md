# 完整流程类拒答修复验收（2026-11-30）

## 改了什么

B：仅对显式命名单一文档的完整流程请求，保留同文档章节正文并按原文顺序选材；拆分办理步骤、复核、记录/归档覆盖槽。标题只定位，覆盖必须来自已验证正文；流程必须覆盖所需正文阶段，记录更新不自动视为归档。

C：已有召回命中且经SQL授权、版本和发布状态核验后，在同一文档已有向量中做一次有界章节补召回，记录独立workflow_context轨迹，保留原始召回序列及真实distance。

不改gold、阈值、依赖、schema、切分或现有向量。无需重建索引。可在重启应用后以`KB_WORKFLOW_CONTEXT_ENABLED=false`关闭新增路径；或回滚本次独立提交。修复只覆盖代码中列明的两种显式请求句式，不宣称泛化到全部流程问法。

## 已测证据与边界

- 提交前在backend执行`python -m unittest discover -s tests`：578项通过，含R01–R16。退出码、耗时和完整本地日志SHA见acceptance.json。
- 业务133题：31/133（23.31%）→84/133（63.16%），观测+39.85pp；57改善/4退化，净增53。发布引用原文核验242/242，未见标题冒充正文。
- 前后已记录生效开关、模型参数、题集及文档/向量一致。100道命名流程题的请求改变，33道其他题请求SHA与处置均相同。两个未启用MAX_ROUNDS的历史原始值未留存；逐轮完整依赖/逐调用模型digest未留存，不能倒填为已知快照。
- 演示冻结响应重放30题/32次判定，修复前后与历史一致。补全前23/30、补全后25/30。演示收尾25/30与后续22/30还受补全开关差异和X04选句波动影响，不能直接判为本修复回归。
- 业务缺gold，recall@5和citation_accuracy不可计算；242/242不等于答案正确率。A类6条只做缺口交接，其中B073/B078/B090三条归档边界待业务确认，不擅自改判。
- 模型波动未独立量化；+39.85pp是同生效配置A/B的代码修复后观测净收益，不能宣称已精确剔除随机性。4条退化B063/B067/B086/B110已计入净数。
- 67份文档带演示/虚构标记，不能作为真实生产数据验收。业务原文、业务133题和运行数据库未纳入版本库；仅提交汇总/哈希及既有演示响应夹具，均不是新gold。

## 可复现：后端回归

在项目根目录使用现有环境，不升级依赖：

```powershell
Push-Location backend
& ../.venv/Scripts/python.exe -m unittest discover -s tests
Pop-Location
```

## 可复现：演示固定响应判定重放

以下命令从本次提交的父提交导出旧backend到忽略的work目录，只读历史，不切换或改写当前分支；本次修复需为HEAD。若已继续开发，请将HEAD^替换为acceptance.json的baseline_commit。输出均为评估产物，放在work目录。

```powershell
$fixture = 'eval/acceptance/workflow-context-20261130'
$scratch = 'work/workflow-context-replay'
New-Item -ItemType Directory -Force -Path $scratch | Out-Null
git archive --format=zip --output="$scratch/before.zip" HEAD^ backend
Expand-Archive -LiteralPath "$scratch/before.zip" -DestinationPath "$scratch/before" -Force
& ./.venv/Scripts/python.exe -B "$fixture/replay_assessments.py" --backend "$scratch/before/backend" --input "$fixture/demo-assessment-inputs.json" --output "$scratch/A.json"
& ./.venv/Scripts/python.exe -B "$fixture/replay_assessments.py" --backend backend --input "$fixture/demo-assessment-inputs.json" --output "$scratch/B.json"
Get-FileHash "$scratch/A.json", "$scratch/B.json", "$fixture/demo-expected-replay.json" -Algorithm SHA256
```

预期三个输出SHA相同，且输出32次判定与历史相同、initial_answered=23、final_answered=25。此重放冻结已验证reports，只执行confidence.assess，不重新生成、不重新核验引用、不连接Ollama/Qdrant，不是业务133题实时重跑。

## 业务实时A/B证据在哪里

acceptance.json列出本机交付目录及三个证据包的文件名、大小、SHA256。workflow-fix-delivery.zip含逐题结果、失败样本、16场景与578测试历史日志、引用和标题护栏；demo-drift-evidence.zip含冻结重放及漂移证据；business-attribution-evidence.zip含36项配置对照、133题请求SHA对齐、67文档content/453向量一致性证明。

要重跑真实业务A/B，须另外取得经授权的同一67份只读content副本、冻结133题及权限/历史、上述模型digest与依赖环境；按acceptance.json控制项建立仓库外独立app DB/Qdrant实例，经现有prepare流程入库后逐题运行。该原始业务数据不在仓库，因此新克隆仅靠本目录能复现工程回归与演示判定重放，不能独立复算业务实时指标。不能用模型生成gold替代缺失标注。

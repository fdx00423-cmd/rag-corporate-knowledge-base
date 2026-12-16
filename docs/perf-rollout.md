# MySQL 性能优化上线与回滚

本说明适用于已运行的 MySQL 8.4 知识库。A/B 加速使用事务内的派生修订标记，C 的向量分片与该迁移独立。迁移脚本是 [migrate_snapshot_cache_mysql.py](../backend/migrate_snapshot_cache_mysql.py)，性能及行为验收见 [性能结论](perf-results.md)。

## 停写和迁移

1. 安排停写窗口。暂停 API、索引 worker、批量导入和其他写入者，等待写事务结束。保留目标库的一致性备份，核对迁移配置指向预定库。连接 JSON 放在仓库外，字段为 `host`、`port`、`user`、`password`、`database`。
2. 使用迁移账号。该账号需要对目标库的派生表执行 `CREATE`、`SELECT`、`INSERT`、`UPDATE`、`DELETE`，对父表具备 `SELECT`、`REFERENCES`，并对 `knowledge_bases`、`documents`、`document_chunks` 具备 `TRIGGER`。脚本以执行账号作为触发器 `DEFINER`。保留该账号及触发器执行所需权限，应用账号只需为新增读取授予三张派生表的 `SELECT`，继续用原来的应用写权限。启用二进制日志的实例请由 DBA 检查触发器创建权限和现有复制方式。开启 binlog 且 `log_bin_trust_function_creators=0` 时，创建触发器可能还需要 `SUPER`。触发器用 `RANDOM_BYTES` 生成标记，复制采用 `ROW` 或 `MIXED`，由 DBA 确认现行策略。[MySQL 触发器权限与 DEFINER](https://dev.mysql.com/doc/refman/8.4/en/create-trigger.html) · [MySQL 二进制日志规则](https://dev.mysql.com/doc/refman/8.4/en/stored-programs-logging.html)
3. 从仓库根目录使用已安装项目依赖的 Python 执行迁移。

```powershell
.\.venv\Scripts\python.exe backend\migrate_snapshot_cache_mysql.py --config 'C:\secure\mysql-migration.json'
```

脚本以库级命名锁串行执行。它先清除就绪标记，再补齐辅助表、触发器和存量修订，最后重新写入 `snapshot_cache_ready.id=1`。同一版本的命令可重入，遇到中断可在停写窗口内重跑。DDL 分步提交。保持停写，直到就绪标记、触发器和回填校验齐全。

完整未迁移的实例由应用捕获派生表缺失并走原读取路径，正常问答，不获得 A/B 加速。就绪标记缺失时同样走原读取路径。KB 摘要加速在 `REPEATABLE-READ` 或 `SERIALIZABLE` 的事务中生效。保持现有应用隔离级别，先核对 `@@transaction_isolation`。

## 迁移后验收

先通过与应用同一配置的读取账号执行以下只读检查。预期就绪行存在，七个 `perf_` 触发器齐全，两项缺行计数均为 0。

```sql
SELECT id, @@transaction_isolation AS isolation_level FROM snapshot_cache_ready WHERE id = 1;

SELECT trigger_name, event_object_table, action_timing, event_manipulation, definer
FROM information_schema.triggers
WHERE trigger_schema = DATABASE()
  AND trigger_name IN ('perf_kb_insert', 'perf_doc_insert', 'perf_doc_delete', 'perf_doc_update',
                       'perf_chunk_insert', 'perf_chunk_delete', 'perf_chunk_update');

SELECT COUNT(*) AS missing_kb_revisions
FROM knowledge_bases k LEFT JOIN kb_snapshot_revisions r ON r.id = k.id
WHERE r.id IS NULL;

SELECT COUNT(*) AS missing_document_revisions
FROM documents d LEFT JOIN document_parse_revisions r ON r.id = d.id
WHERE r.id IS NULL;
```

触发器清单也可由拥有 `TRIGGER` 权限的迁移账号查询。应用账号如只读校验目标表无误，但看不到触发器元数据，使用迁移账号完成该项校验。

在与目标库同配置的验收库选一个稳定的测试 KB，用同一个应用 Python 进程按下方方式采样。运行前在进程环境设置 `KB_SQL_BACKEND=mysql`、`KB_MYSQL_CONFIG`（应用账号 JSON）和 `PERF_CHECK_KB`（测试 KB ID）。从仓库根目录启动 Python，加载以下代码后调用 `sample()`。每次读用新连接，计时从 `BEGIN` 后开始。记录首次耗时、后续十次中位数、`change_seq` 与摘要。迁移前采同口径的参照，迁移后同一快照的新旧摘要应一致，后续读耗时应下降。具体幅度以 MySQL 实测为准。

```python
import os
import sys
from statistics import median
from time import perf_counter_ns

sys.path.insert(0, 'backend')
import db
import freshness
import semantic_cache

def sample():
    kb = os.environ['PERF_CHECK_KB']
    runs = []
    for _ in range(11):
        with db.connect() as connection:
            connection.execute('BEGIN')
            start = perf_counter_ns()
            revision = semantic_cache.knowledge_revision(connection, kb)
            snapshot = freshness.capture_knowledge(connection, kb, 'user')
            elapsed_ms = (perf_counter_ns() - start) / 1_000_000
            runs.append((revision, snapshot, elapsed_ms))
    assert runs[0][1]['fingerprint'] is not None
    assert all(run[:2] == runs[0][:2] for run in runs)
    print({'first_ms': runs[0][2], 'repeat_median_ms': median(run[2] for run in runs[1:]),
           'knowledge_revision': runs[0][0], 'snapshot': runs[0][1]})

sample()
```

验收库恢复受控写入后，保持探测进程运行，使用正常应用流程修改一份公开测试文档的原文并等待索引发布。再调用 `sample()`，核对 `change_seq`、修订摘要与生成指纹变化，新请求引用更新后的原文。单独将测试文档移入受限部门，确认普通用户的范围指纹变化且原答案不会从语义缓存复用。用同版本应用对该测试文档重复请求引用上下文，检查引用原文、定位及 `before/match/after` 一致。需要核对缓存与回滚的本地入口可用 `python eval/check_perf_mysql.py`，它使用独立的临时 MySQL 容器。正式恢复流量前再执行一轮旧集冒烟，并检查触发器写入错误和索引状态。

## 回滚

快速回退读路径时，在受控窗口使用迁移账号执行 `DELETE FROM snapshot_cache_ready WHERE id = 1;`。提交后，新事务回到原始读取，既有事务按自身 SQL 快照结束。触发器和修订表保留，因此写入仍维护标记。需要恢复时按上述迁移步骤重跑。

完整回滚在停写窗口执行。使用具备触发器 `TRIGGER` 权限及派生表 `DROP` 权限的迁移账号。先撤掉就绪标记，再删除本功能的触发器，最后删除三张派生表。仅删除表会留下仍尝试写入派生表的触发器，可能导致原文或分块写入失败。确认连接所选数据库正确后执行以下命令。只清理派生对象，保留原文、索引、用户答案和语义缓存表。

```sql
DELETE FROM snapshot_cache_ready WHERE id = 1;

DROP TRIGGER IF EXISTS perf_kb_insert;
DROP TRIGGER IF EXISTS perf_doc_insert;
DROP TRIGGER IF EXISTS perf_doc_delete;
DROP TRIGGER IF EXISTS perf_doc_update;
DROP TRIGGER IF EXISTS perf_chunk_insert;
DROP TRIGGER IF EXISTS perf_chunk_delete;
DROP TRIGGER IF EXISTS perf_chunk_update;

DROP TABLE IF EXISTS document_parse_revisions;
DROP TABLE IF EXISTS kb_snapshot_revisions;
DROP TABLE IF EXISTS snapshot_cache_ready;
```

以应用账号验证原文读取、测试文档更新与索引发布，再恢复业务写入。C 的向量分片继续由当前应用实现提供。若一并撤回 C，需按应用版本回滚流程切回原版本。[MySQL DROP TRIGGER](https://dev.mysql.com/doc/refman/8.4/en/drop-trigger.html)

本地 MySQL 8.4 临时库已验证同版本迁移重跑、就绪标记回退、重新激活和上述完整清理。完整清理后，测试文档及分块仍可更新，指纹与原文读取回到原路径。

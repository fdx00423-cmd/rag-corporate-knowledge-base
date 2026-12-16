# 向量存储约定

- 距离语义统一在适配器出口转换。Qdrant 相似度 score 转为 `distance = 1 - score`，调用方继续使用越小越相似的距离语义。
- Qdrant point ID 固定使用 `str(uuid.uuid5(uuid.NAMESPACE_URL, physical_id))`，保留 SQL chunk ID 和 physical ID 的原始生成规则。
- payload 可包含 classification 等原始元数据，用于记录与调试。
- 任何授权判断只允许走 SQL（access.predicate），不得读 payload 权限字段。

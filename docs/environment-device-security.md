# 环境设备安全协议 v1

适用环境采集 `/api/environment/devices/{id}/telemetry` 和问答 `/api/device/ask`。后台报警指导继续使用账号 JWT、报警负责人 SQL 和知识库 SQL 授权，不需要把设备密钥交给浏览器。

## 签发方式

总管理员创建 live 设备时，指定 `credential_account_id`（不指定则绑定管理员本人）；建议绑定专用普通员工账号。服务器用 `secrets.token_urlsafe(32)` 产生 256 位随机秘密，仅在创建/轮换响应中返回一次，响应设 `Cache-Control: no-store`。`POST /api/environment/devices/{id}/key` 可带 `{"account_id": 2, "ttl_seconds": 86400}`，为原设备重新绑定账号并签发新键。该操作不会启用已停用设备。

## 有效期

默认 86400 秒，可在轮换时设置 300–2592000 秒。数据库保存 `key_expires_at`，每次请求都使用当前服务器时间核验，不依赖固件自行判断。请求时间戳最多落后服务器 60 秒、最多提前 5 秒；设备必须同步 NTP。账号 JWT 沿用 8 小时有效期，不能替代设备 HMAC。

## 撤销入口

`DELETE /api/environment/devices/{id}/key` 立即清除摘要、密文和到期时间，返回 204。轮换立即使旧签名失效。`PATCH /api/environment/devices/{id}/status`，请求 `{"enabled":false}` 停用设备，旧键不能继续采集或提问；启用不会恢复被撤销的键。服务器日志只输出稳定拒绝原因码，不输出密钥、JWT、签名、请求体或逐字节比较结果。

## 绑定关系

每个凭证绑定设备 ID、SQL 知识库的 `tenant_id`、账号 ID 和签发时的 `token_version`。账号停用、删除或版本变化（密码重置、权限变更等）后，设备凭证立即无效，重新启用账号不会修复旧版本的凭证。设备问答还要求 JWT 与绑定账号一致；SQL 检查该账号当前 KB 权限、设备所属租户、配置的 KB 和会话所有者，不信任向量 payload 权限。总管理员可重新签发给另一个启用账号，但不能用配置更新跨租户移动设备。

服务器需要验证 HMAC，因此除摘要外还保存 Fernet 加密的秘密；加密键由至少 32 字符的 `JWT_SECRET` 使用域隔离 SHA-256 派生。轮换 `JWT_SECRET` 会使账号 JWT 和已存设备密文一同失效，必须重新签发设备键。应用数据库备份和 `JWT_SECRET` 应分别控制访问。

## 签名格式与来源判定

请求头为 `X-Device-Id`（32 个十六进制字符）、`X-Device-Timestamp`（Unix 秒）、`X-Device-Nonce`（32–64 个小写十六进制字符）、`X-Device-Signature`（64 个小写十六进制字符）。不要发送密钥本身。

签名明文为以下六行，最后没有换行：

```text
env-v1
POST
/api/environment/devices/<id>/telemetry
<timestamp>
<nonce>
<lowercase SHA256 of exact raw UTF-8 body>
```

签名是以上字节的 HMAC-SHA256，键为签发的 43 字符密钥的 UTF-8 字节。问答的第三行为 `/api/device/ask`；如有查询串，第三行也必须包含原样 `?query`。签完后不得重新序列化 JSON。Python 参考实现为 `environment_security.signing_headers`，两套 ESP32 固件共用相同算法并用硬件随机数生成 128 位 nonce。

SQL 事务核验账号/设备状态、摘要、签名后，用 `(tenant_id, device_id, nonce)` 唯一键阻止重放；SQLite 使用 `BEGIN IMMEDIATE`，MySQL 使用既有共享写保护锁，多个应用进程共享状态。缺少/错误签名、错误时间、重放及失效凭证返回 401，账号不匹配返回 403。拒绝请求不修改业务表；已验证但被模型校验拒绝的请求可能消耗安全计数和 nonce。

硬件请求不接受 Origin、Referer、Forwarded、X-Forwarded-For 声明，也不允许遥测混入账号 Authorization。来源真实性依据密钥签名，不依据可伪造的 IP/Origin。浏览器后台写入拒绝非同源 Origin，身份仍由 JWT 验证。使用 `uvicorn --no-proxy-headers`；限流来源 IP 来自 ASGI 连接的 `request.client.host`，没有自行信任客户端转发头。反向代理场景会按代理连接地址计数，需在部署设计中确认预算。

## 写入频率与请求大小

范围是本次环境监测及硬件新增的全部写接口（含撤销、状态管理），不改变原知识库其余 API。每个 SQL 派生租户、账号、设备/资源、连接 IP、操作使用独立 60 秒固定窗：遥测与模拟采样 30 次，其余 12 次；另有同租户账号所有资源合计 120 次、同租户 IP 所有账号合计 240 次。返回 429 时提供整数秒 `Retry-After`。采样另保留 0.75 秒最小间隔，也返回 `Retry-After`。窗口计数及 nonce 在 SQL 中共享，超预算流量不继续增长 nonce 表，定量清理过期项。

原始字节上限（读取时计数，支持分块，不信任 Content-Length）：遥测/模拟 1024 字节，问答 16384 字节，其他环境写入 4096 字节。超限 413，JSON 解析前拒绝。

- 问答：仅 `kb_id` 1–64 字符、`question` trim 后 1–2000 字符、可选 `conversation_id` ≤64 字符，未知字段 422。
- 设备设置：name trim 后 1–80、location 1–120、kb_id 可选 1–128；温度 -40–85、湿度 0–100、持续时间整数 0–600。创建另接受 live/demo 和可选正整数 credential_account_id。
- 遥测/模拟：仅 temperature、humidity，两者有上述范围且必须有限、不能为 bool。
- 处置：仅 note，trim 后 1–500 字符。
- 通知：owner_id 正整数或 null，recipient_email 最多 254 且单邮箱校验，reminder_seconds 15–86400 或 null。
- 轮换：可选 account_id 正整数、ttl_seconds 整数 300–2592000；状态：仅 enabled 布尔值。
- 上述输入均为标量，不接受输入数组（数组最大项数为 0），顶层数组和代替标量的数组返回 422。设备响应引用数组最多 8 项，原固件显示最多 6 项。

## 升级与验收

SQLite 启动 `db.init()` 自动增列/建安全表。现有 MySQL 先执行 `python backend/migrate_environment_mysql.py --config <migration-account-config>`，可重复执行；它增加 6 个设备生命周期列及 nonce/限流表，保留环境读数、报警和通知。旧的仅摘要凭证没有加密秘密与账号绑定，必须重新签发，不能降级接受旧明文头。先完成迁移、重新签发、更新固件签名与 CA，再恢复设备流量。

本地复现：`python -B scripts/verify_env_security.py`（真实合并代码、隔离 SQLite）和 `python -B scripts/verify_env_security_mysql.py`（全新本地 MySQL 测试容器，结束后停止）。保留证据见 `docs/env-monitor-security-evidence/`。主机还应提供 HTTPS；HMAC 验证来源与完整性，不提供传输机密性。物理硬件烧录、长期运行和生产代理配置必须另行验收。

# ESP32-S3 问答终端接入

把一块 ESP32-S3 变成企业知识库的桌面问答终端：输入一个问题，屏幕上给出经过引用核验的答案和来源。
后端不需要理解任何硬件，终端也不需要理解 SSE 或向量检索。

## 架构

```
ESP32-S3  ──HTTPS/JSON──▶  FastAPI  ──▶  检索 / 重排 / 生成 / 引用核验
   │                        │
   │                        └─ 与网页端完全相同的权限、消息记录、置信度
   └─ 串口终端（默认），或按需接显示屏
```

终端只做三件事：登录拿 JWT、签名调用 `POST /api/device/ask`、显示返回的 JSON。
**权限完全由后端决定**：终端用哪个账号登录，就只能看到该账号所属部门可访问的文档，请求参数里没有可以扩权的字段。

## 后端：新增的 `/api/device/ask`

网页端走的是 SSE 流式接口（`POST /api/conversations/{id}/stream`），事件里带完整引用、置信度和原文片段。
设备端不适合背这个协议：SSE 分块解析占内存，`done` 事件动辄几十 KB，纯 ESP32-WROOM 很容易解析失败。

因此新增了一个紧凑的 JSON 接口，内部复用同一条流水线（`begin_answer_turn` / `answer_events`），
**不改变网页端任何行为**，只是把流式事件在服务端收拢成一次 JSON 响应。

### 请求

```http
POST /api/device/ask
Authorization: Bearer <token>
X-Device-Id: <设备 ID>
X-Device-Timestamp: <Unix 秒>
X-Device-Nonce: <随机数>
X-Device-Signature: <签名>
Content-Type: application/json

{
  "kb_id": "0f3c...",
  "question": "出差前怎么申请？",
  "conversation_id": "可选，复用同一会话以支持追问"
}
```

- `question`：1–2000 字，首尾空白会被去掉。
- `conversation_id`：可选。省略或已不属于该账号/该知识库时，后端自动新建一个会话。
- 提问需要登录令牌和与该账号绑定的设备签名。

### 响应

```json
{
  "conversation_id": "3d9f...",
  "message_id": "81",
  "answer": "出差前需在系统提交出差申请……",
  "truncated": false,
  "citation_status": "verified",
  "confidence": { "level": "high", "score": 88 },
  "citations": [
    { "number": 1, "filename": "差旅管理办法.md", "location": "第三章 出行申请" }
  ],
  "disposition": "answer",
  "elapsed_ms": 2231.4
}
```

字段说明：

| 字段 | 含义 |
|---|---|
| `answer` | 已核验的答案文本；超过 `DEVICE_ANSWER_MAX_CHARS` 时截断并置 `truncated` |
| `citation_status` | `verified` 引用已核验 / `withheld` 资料不足保留意见 / `no_evidence` 库中无依据 / `unavailable` 依据已下线 |
| `confidence` | `level`（high/medium/low）与分数，与网页端一致 |
| `citations` | 最多 8 条，只给序号、文件名、位置；**不含原文片段、locator、下载链接**，避免设备侧泄露正文 |

答案本身仍然写进消息表，所以这个终端的历史记录和管理端的反馈、引用审计照常工作。

### 配置项

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `DEVICE_ANSWER_MAX_CHARS` | `1200` | 单条答案返回上限，取值会被夹在 200–4000 |

屏幕小就把这个值调小；用串口看完整答案可以调到 4000。

### 联调

管理员登记 live 设备并将凭证绑定到终端账号。在固件中填写设备 ID、签名密钥、账号和知识库，校准设备时钟后从串口提问。使用 HTTPS 时须配置服务器证书对应的 CA，固件会校验证书。签名格式和错误码见 [环境设备安全协议](environment-device-security.md)。

## 设备账号与权限

1. 管理员在「管理工作台 → 用户管理」新建一个账号，例如 `device_terminal`，部门选该终端应该覆盖的部门。
2. 这个账号的部门就是终端的权限边界：部门专属文档只有同部门账号可读，公共文档全员可读，仅管理员文档设备读不到。
3. 建议一个终端一个账号，便于按账号查看会话、反馈和审计记录；也便于单点停用（停用后 token 立即失效）。

不要用管理员账号跑终端：管理员的可见范围最大，而设备放在公共区域。

## 固件

目录：`firmware/esp32-s3-terminal/`

```
platformio.ini          # 板型、依赖
include/config.h        # WiFi / 服务器 / 账号 / 知识库，全部要改这里
include/kb_client.h     # 客户端接口
src/kb_client.cpp       # 登录、知识库列表、提问、错误解析
src/main.cpp            # 串口终端：连接、命令、问答
```

### 编译烧录

需要 [PlatformIO Core](https://docs.platformio.org/en/latest/core/installation/)（`pip install platformio` 或 VSCode 插件）。

```powershell
cd firmware\esp32-s3-terminal
pio run                     # 编译
pio run -t upload           # 通过 USB 烧录
pio device monitor          # 串口控制台，115200
```

### 必须改的配置（`include/config.h`）

```c
#define WIFI_SSID "your-ssid"          // ESP32-S3 只支持 2.4 GHz
#define WIFI_PASSWORD "your-password"
#define API_BASE_URL "https://kb.example.test"   // 替换为实际服务地址
#define DEVICE_USERNAME "device_terminal"
#define DEVICE_PASSWORD "change-me"
#define DEVICE_ID "<已登记设备 ID>"
#define DEVICE_SIGNING_KEY "<设备签名密钥>"
#define API_CA_CERT "<签发服务器证书的 CA PEM>"
#define DEFAULT_KB_ID ""               // 留空则开机列出可选知识库
```

`KEEP_CONVERSATION` 为 true 时，会话 id 存在 NVS 里，重启后仍能追问「那需要谁审批？」。

### 使用

开机后依次输出 WiFi 状态、登录结果、知识库选择，然后出现 `问题> ` 提示符：

```
问题> 出差前怎么申请？
正在检索并生成答案，请稍候…
------------------------------------------------------------
出差前需在系统提交出差申请，审批通过后方可订票……
来源:
  [1] 差旅管理办法.md / 第三章 出行申请
置信度: 高 (88)  状态: 引用已核验  耗时: 2231 ms
------------------------------------------------------------
问题>
```

命令：

| 命令 | 作用 |
|---|---|
| `/kbs` | 重新拉取知识库列表 |
| `/kb <序号>` | 切换知识库（会重置当前会话） |
| `/new` | 开始新会话，清空追问上下文 |
| `/help` | 帮助 |

串口控制台请用 UTF-8 编码（Windows Terminal、VSCode 串口监视器默认即可），否则中文会乱码。
`pio device monitor` 本身按 UTF-8 输出，显示中文没有问题。

## 屏幕与输入：还没做，取决于你的硬件

串口终端已经能完整验证整条链路（登录、权限、检索、引用、置信度），适合先跑通。
真要做成带屏的机器，还有两个具体问题要定：

**1. 中文显示。** ESP32 常用的 TFT_eSPI 内置字体只有 ASCII，直接把中文答案写屏会显示空白或乱码。可选路线：

- **LVGL + 中文点阵字体**：用 LVGL 官方字体转换工具从思源黑体等生成 16px/24px 子集，只保留常用字，约 200–500 KB Flash。交互、翻页、输入法都要自己做，工作量最大但最灵活。
- **服务端渲染成图片**：后端用 Pillow + 中文字体把答案画成 240×320 的单色/JPEG，设备只负责显示。设备端极简，ESP32-S3 解码 JPEG 要 PSRAM；代价是后端多一个渲染接口和字体依赖。
- **墨水屏（e-paper）**：静态显示、耗电极低、适合挂在墙上；刷新慢，不适合连续追问。

**2. 文字输入。** 触摸屏要自己实现中文输入法（很重），可选：

- USB 键盘：ESP32-S3 带 USB Host，接键盘最省事，输入体验也最好；
- 手机扫码/网页遥控：设备起一个热点配页，手机打字、屏幕显示（不需要输入法）；
- 实体按键 + 预设问题：固定在几个高频问题，做成按键直选。

这两块确定面板型号和输入方式后再做，我没有照着猜测去写驱动——写出来大概率点不亮。

## 安全注意

- 服务端校验请求签名、时间戳、随机数和调用额度。
- 一个终端一个普通账号，别用管理员账号。
- 账号停用或改密码会让 token 立即失效，固件收到 401 会自动重新登录一次，仍失败就明确报错。
- 固件把密码硬编码在 `config.h` 里，烧进 Flash 可以被读出来；能接受这点再用，或者后续改成配网时下发。
- `DEVICE_ANSWER_MAX_CHARS` 只影响返回长度，不影响后端存库的完整答案。

## 排错

| 现象 | 原因与处理 |
|---|---|
| `连接失败，检查 API_BASE_URL` | 服务器没监听 `0.0.0.0`，或防火墙拦了 8000，或板子和服务器不在同一网段 |
| `登录失败: 用户名或密码错误，或账号已停用` | 账号密码错，或账号被停用 |
| `HTTP 404 / 知识库不可用` | `kb_id` 不属于该账号可见范围，或知识库正在删除 |
| `HTTP 422` | 问题为空或超过 2000 字 |
| `HTTP 502 回答生成失败…` | 模型服务不可用或超时；看后端日志 `error_code=generation_failed` |
| `回答生成失败` 但网页端正常 | 该知识库没有已完成的索引文档，终端问的是空库 |
| 串口中文乱码 | 串口终端编码不是 UTF-8 |
| 一直 `WiFi 连接中` | SSID/密码错，或路由器是 5 GHz-only / 企业 802.1X |

## 后续可选

- **流式输出**：网页端已有 SSE，设备端可以改成边生成边显示，首字延迟从 2 秒降到几百毫秒，代价是固件要处理分块和断线重连。
- **语音**：麦克风 + 服务器 ASR/TTS。ESP32 本地做不了识别，正确分工是板子只负责录音上传和 PCM 播放。
- **配网**：用 WiFiManager 或蓝牙配网，免去改 `config.h` 重新烧录。

## 实机验收

烧录后用绑定账号提问，核对串口答复、引用来源和网页会话记录。断开网络再恢复，检查重新登录和后续提问。

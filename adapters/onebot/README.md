# Clonoth OneBot 11 适配器

NoneBot2 插件，通过 OneBot 11 协议（NapCat / go-cqhttp 等实现）将 QQ 消息接入 Clonoth。

当前项目已经提供项目内集成模式：Supervisor 可以自动拉起 OneBot 适配层和 NapCat。详细运行说明见 `adapters/onebot/INTEGRATED.md`。

## 目录结构

```
adapters/onebot/
├── __init__.py       # 插件主体：消息处理、附件收集、EventRouter 回调
├── config.py         # 环境变量配置
└── emoji_handler.py  # QQ 自定义表情处理（表情包名称索引）
```

## 前置依赖

- Python 3.11+
- NoneBot2
- nonebot-adapter-onebot（OneBot V11 适配器）
- httpx（附件下载）
- OneBot 11 实现端（如 NapCat、go-cqhttp、Lagrange 等）
- clonoth_sdk（项目根目录下的 SDK 包）

```bash
pip install nonebot2 nonebot-adapter-onebot httpx
```

## 环境变量

| 变量名 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `CLONOTH_BASE_URL` | 否 | `http://127.0.0.1:8765` | Supervisor API 地址 |
| `CLONOTH_WORKSPACE` | 否 | `<项目根目录>` | 工作区路径，用于 SDK 导入和附件存储 |
| `CLONOTH_ENTRY_NODE` | 否 | `qq.orchestrator` | 入口节点 ID |
| `CLONOTH_BQBS_PATH` | 否 | 空 | QQ 自定义表情名称索引文件路径 |
| `CLONOTH_ALLOWED_GROUPS` | 否 | 空 | 允许接入的 QQ 群号，逗号分隔。为空时不接入任何群 |
| `CLONOTH_ALLOWED_PRIVATE_USERS` | 否 | 空 | 允许私聊的 QQ 号，逗号分隔；为空或包含“好友”/`friend` 时允许好友私聊 |
| `CLONOTH_ADMIN_QQ_USERS` | 否 | 空 | 管理员 QQ 号（可审批、可用管理命令），逗号分隔 |
| `CLONOTH_QQ_OWNER_ID` | 否 | 空 | 项目所有者 QQ 号 |
| `CLONOTH_QQ_OWNER_NAME` | 否 | 空 | 项目所有者显示名称 |

## 部署步骤

### 1. 部署 OneBot 11 实现端

以 NapCat 为例：

1. 安装 NapCat 并登录 QQ 账号。
2. 配置反向 WebSocket 连接地址，指向 NoneBot2 监听端口。项目内集成模式使用 `ws://127.0.0.1:18080/onebot/v11/ws`。
3. 确认连接建立后 NoneBot2 能收到消息事件。

### 2. 配置 NoneBot2 项目

在 NoneBot2 项目中加载本插件。将 `adapters/onebot/` 目录作为 NoneBot2 插件加载：

```python
# bot.py 或 pyproject.toml
nonebot.load_plugin("adapters.onebot")
```

或将目录放入 NoneBot2 插件目录，使其自动发现。

### 3. 配置环境变量

在 NoneBot2 的 `.env` 中添加：

```bash
CLONOTH_BASE_URL=http://127.0.0.1:8765
CLONOTH_WORKSPACE=/path/to/clonoth
CLONOTH_ENTRY_NODE=qq.orchestrator
CLONOTH_ALLOWED_GROUPS=<GROUP_ID_1>,<GROUP_ID_2>
CLONOTH_ADMIN_QQ_USERS=<OWNER_QQ>
CLONOTH_QQ_OWNER_ID=<OWNER_QQ>
CLONOTH_QQ_OWNER_NAME=<OWNER_NAME>
```

### 4. 确保 Supervisor 已启动

本插件通过 Clonoth SDK 与 Supervisor 通信。启动前确认 Supervisor 已在 `CLONOTH_BASE_URL` 指定的地址上运行。

### 5. 启动 NoneBot2

如果已经有自己的 NoneBot2 项目，可以继续使用 `nb run`。

如果只需要启动本项目内置的 OneBot 入口，可以直接运行：

```bash
python -m adapters.onebot.app
```

如果当前环境中 `platform` 与 Python 标准库同名模块冲突，可以使用文件路径启动：

```bash
python adapters/onebot/app.py
```

默认监听地址为：

```text
ws://127.0.0.1:8080/onebot/v11/ws
```

NapCat、Lagrange 或其他 OneBot 11 实现端需要配置反向 WebSocket 连接到这个地址。

### 6. 项目内集成模式

本项目可以由 Supervisor 自动管理 QQ 接入。当前集成配置位于：

```yaml
supervisor:
  process_manager:
    spawn_onebot_adapter: true
    spawn_napcat: true
    onebot_host: "127.0.0.1"
    onebot_port: 18080
    onebot_entry_node: "qq.orchestrator"
    napcat_quick_login: "<BOT_QQ>"
```

项目内集成模式下，正常启动 `python main.py` 后会自动拉起 OneBot 适配层和 NapCat。

当前已验证的连接地址为：

```text
ws://127.0.0.1:18080/onebot/v11/ws
```

如果 NapCat 登录成功但没有连接 OneBot，应检查账号专用配置：

```text
data/onebot/napcat/onekey/NapCat.44498.Shell/versions/9.9.26-44498/resources/app/napcat/config/onebot11_<BOT_QQ>.json
```

更多说明见：

```text
adapters/onebot/INTEGRATED.md
```

## 功能说明

### 消息处理

- 群聊中 @Bot 触发回复（可改为前缀或全部消息），同时携带最近群聊历史作为上下文。
- 私聊消息直接触发回复，无需 @；`qq.debounce.private_seconds` 大于 0 时，首条消息先等这个窗口，窗口内连发的消息合并成一次提交。
- 私聊上一条还没回复时，新消息不另起任务，而是并入正在运行的任务（Preempt）：模型带着全部消息继续，只回复一次；已经生成但还没发出的回复作废重答。回复发完之后再来的消息是新一轮。群聊同一成员是否并入由 `qq.preempt` 决定。
- 支持引用消息解析。

### QQ 交互行为配置

触发方式、私聊防抖、回复分段与节奏、长回复合并转发、表情回执、语音回复开关与提示文案都在
`data/config.yaml` 的 `qq:` 段，字段与取值范围见根目录 `clonoth_qq_behavior.py`。在网页“设置 → QQ”
修改（`GET/PUT /v1/config/qq-behavior`，严格校验并记入配置审计），下一条消息生效，无需重启。
旧的 `ONEBOT_*` 行为环境变量（含 QQ 排队）已删除；启动时若仍在环境中会打一条告警。

- 分段：模型的 `[SPLIT]` 始终生效；超过 `chunk_chars` 的单元按空行、换行、句末切块，不截断。
- 合并转发：可见字数超过 `forward.char_threshold` 或分段条数超过 `forward.segment_threshold` 时整条回复以一条合并转发发出；转发被 QQ 明确拒绝时回退为分段发送。

### 附件处理

图片附件从 QQ 临时 URL 下载并保存到 `data/attachments/` 目录，与 Discord 适配器使用相同的路径格式。MIME 类型根据 URL 和响应头自动推断。

### QQ 表情

支持 QQ 自定义表情（face segment）的文本化。如果配置了 `CLONOTH_BQBS_PATH`，可将表情 ID 映射为可读名称。

### QQ 语音输入与语音回复

QQ 语音输入会自动调用 Supervisor 的 `/v1/audio/transcribe` 转写为文本。转写完成后，本地语音临时文件会被删除，会话中只保留转写文本。

如果用户本轮发送的是 QQ 语音消息，适配器会提示模型生成适合语音发送的 `<tts>...</tts>` 段，并在最终回复时调用 `/v1/audio/synthesize` 合成音频，再优先用 QQ `record` 消息发送。

如果用户本轮发送的是文字消息，默认仍发送文字回复。模型判断适合语音回复时，可以主动输出 `<tts>...</tts>` 段。用户不需要手动输入 `[TTS:auto]`。

### 任务状态反馈

群聊中，Bot 在触发消息上贴三态表情（`qq.receipt`，私聊不贴）：

| 状态 | 默认表情 ID | 含义 |
|---|---|---|
| 处理中 | 281 | 已提交到引擎 |
| 完成 | 空 | 撤销“处理中”，不另贴 |
| 失败 | 空 | 撤销“处理中”，并发一句文字提示（`qq.notices.task_failed`） |

状态只前进不回退，撤销只撤自己贴的表情。`qq.receipt.reactions: false` 关闭全部表情（含模型的 `[REACT:]`）。

WebUI 「设置 → QQ」的三个表情字段带选择器（搜索、点选，也可手填 id）。内置表 `adapters/web/frontend/src/components/settings/pages/qqFaces.json`
取自 [koishijs/QFace](https://github.com/koishijs/QFace)（MIT）的 `_index.json`：未隐藏的系统表情（id 即
`set_msg_emoji_like` 的 `emoji_id`）与单码点 Unicode emoji（id 为十进制码点），约 320 项、6 KB。图片不打包，
系统表情从 `koishi.js.org/QFace` 加载，失败时只显示名称；emoji 直接显示字符。并非每个系统表情都能用作回应，贴不上时换一个。

## Docker 注意事项

- NapCat 容器重启后会丢失 QQ 登录 session，需要用手机重新扫码登录。**不要随意重启 NapCat 容器**。
- `CLONOTH_WORKSPACE` 指向的路径需要在容器内可访问（挂载为卷或与 Supervisor 共享卷）。
- NoneBot2 与 NapCat 之间的 WebSocket 连接需在容器网络中可达。

## 与 Discord 适配器的区别

| 特性 | Discord | OneBot |
|---|---|---|
| 协议 | Discord Gateway (WebSocket) | OneBot 11 (反向 WebSocket) |
| 框架 | discord.py | NoneBot2 |
| 触发方式 | 所有消息 / @Bot | 群聊 @Bot / 私聊 |
| 审批按钮 | Discord UI Button | 不支持（Supervisor 端自动审批） |
| Bridge Server | 有（discord_manage 工具） | 无 |
| 附件上传 | Discord CDN 下载 → 本地保存 | QQ 临时 URL 下载 → 本地保存 |

<div align="center">

<img src="docs/assets/logo.png" width="360" />

# Clonoth

</div>

Clonoth 是一个模块化、可扩展的多平台 AI Agent 框架。面向长期运行的 Agent 服务场景，将任务调度、模型推理、平台接入、工具调用、技能注入和记忆管理拆分为独立模块。

> **关于本仓库**：本仓库基于 [inktree/Clonoth](https://github.com/inktree/Clonoth) 的新版代码，并迁入了旧版的 QQ（OneBot/NapCat）接入、人设与会话数据。
> 原名 `Clonoth-test`，2026-11 起改名为 `Clonoth` 并作为主仓库维护。
> 旧版代码（源自 HCPTangHY/Clonoth，与本仓库历史不相关）已归档为 [qianzhuowo/Clonoth-legacy](https://github.com/qianzhuowo/Clonoth-legacy)。

## 架构概览

Clonoth 采用 Supervisor + Engine + Bot Adapter 的多进程架构。

- **Supervisor** 负责进程管理、会话管理、任务路由、审批策略、事件记录、计划任务和管理接口。
- **Engine** 负责执行 AI 节点，包括上下文构建、模型调用、工具调用、Hook 执行、记忆处理、上下文压缩和节点切换。
- **Bot Adapter** 负责接入外部平台，例如 Discord 和 QQ，并将平台消息转换为 Clonoth 的会话与任务请求。
- **SDK** 为外部调用方提供客户端、回调、审批和事件路由等封装。

这种拆分方式使平台接入、运行时控制和模型执行可以独立演进，也便于在不同部署环境中按需组合。

## 核心特性

### Provider 插件化

`providers` 包提供统一的模型 Provider 接口。`ProviderRegistry` 负责发现和注册 Provider 实现，新增模型后端时通常只需要新增对应的 `providers/*.py` 文件，并按约定暴露实现类。

当前目录中包含 OpenAI、OpenAI Responses、Anthropic、Gemini 等 Provider 相关实现。

### Hook 系统

`engine/hooks` 提供 Hook 系统。Hook 处理器通过 `Handler`、`HookContext` 和 `HookResult` 与执行循环交互，可以在模型调用、工具调用或步骤执行前后插入检查、改写或拦截逻辑。

Hook 系统将运行时策略从主推理流程中拆出，便于测试和维护。

### 外部插件

`plugins` 目录支持外部插件。插件通过 `PLUGIN_META`（自动发现）或 `register(ctx)` 函数（收到 EngineContext 统一注册面入口）注册 hook handler、工具、HTTP 路由和前端贡献（面板/槽位/样式）。示例文件 `plugins/example_hook.py.disabled` 展示了基本协议，去掉 `.disabled` 后缀即可作为插件模板启用；运行时装卸见设置区「插件」管理页。

### 多平台接入

Clonoth 面向多平台 Bot 场景设计。当前项目包含 Discord 管理工具和 QQ/OneBot 相关数据与适配痕迹，平台接入层可以通过 Bot Adapter 将平台事件统一交给 Supervisor 和 Engine 处理。

### 工具系统

`tools` 和 `toolbox` 提供工具注册、运行和上下文支持。工具可以由 Engine 调用，用于文件操作、科学计算、图片处理、Discord 管理、网页读取、MCP 客户端接入等任务。

### 技能系统

`skills` 目录保存可注入的技能说明。技能可以按关键词或常驻策略注入上下文，用于给 Agent 增加特定领域能力、工具使用规范或平台交互规则。

### 记忆系统

Engine 包含记忆提取、记忆存储、上下文压缩和轮次摘要相关模块。记忆系统用于在长期会话中保存用户偏好、项目事实和可复用背景信息。

## 目录结构简表

| 路径 | 说明 |
| --- | --- |
| `engine/` | AI 节点执行核心，包含推理步骤、上下文、记忆、工具调用、Hook 和系统节点。 |
| `supervisor/` | 任务监督层，包含任务路由、会话、审批、安全策略、计划任务和管理 API。 |
| `providers/` | 模型 Provider 实现与 Provider 注册表。 |
| `clonoth_sdk/` | 适配器层 SDK，封装事件路由、审批和回调协议。 |
| `tools/` | 可由 Agent 调用的自定义工具。 |
| `toolbox/` | 工具运行时、注册表、MCP 和技能运行支持。 |
| `skills/` | 技能定义，用于向模型注入领域能力和行为规则。 |
| `plugins/` | 外部 Hook 插件目录。 |
| `adapters/` | 平台适配器（Discord、QQ/OneBot、Web 前端）。 |
| `remote_worker_sdk/` | 远程 Worker SDK，用于将工具执行卸载到远程机器。 |
| `config/` | 运行时、节点、工作流和模型路由配置。 |
| `docs/` | 架构设计、集成说明和演进文档。 |

## 快速开始

### 1. 准备环境

需要 Python 3.11 或更高版本。如需 Web 前端，还需要 Node.js 18+ 和 npm。

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -r requirements.txt
```

图片输入依赖 Pillow（已包含在 `requirements.txt`），用于提交模型前的图片解码和缩放。已有部署升级后，请在运行 Engine 的同一 Python 环境中重新执行 `python -m pip install -r requirements.txt` 并重启服务，避免缺少依赖时图片被替换为 `[Image unavailable]`。

### 2. 配置环境变量

复制 `.env.example` 为 `.env`，填入 LLM Provider 的 API Key 和端点：

```bash
cp .env.example .env
```

最小可运行配置只需填写三个变量：

```env
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_API_KEY=sk-your-key-here
OPENAI_MODEL=gpt-4o-mini
```

支持任意 OpenAI 兼容端点（本地 Ollama、代理服务等）。其他 Provider（Anthropic、DeepSeek、Gemini）的配置见 `.env.example` 中的注释。

### 3. 准备运行配置

```bash
mkdir -p data
cp config.example.yaml data/config.yaml
cp policy.example.yaml data/policy.yaml
cp config/prompts/fragments/persona.example.md config/prompts/fragments/persona.md   # QQ 机器人人设；不复制则直接用模板
```

三份配置文件的职责：

- **`.env`**：环境变量，存放 API Key 等敏感信息。不提交到仓库。
- **`data/config.yaml`**：Provider 选择、模型、base URL。支持 `${ENV_VAR}` 引用环境变量。不提交到仓库。
- **`data/policy.yaml`**：安全策略（文件读写权限、命令执行审批规则）。
- **`config/runtime.yaml`**：Engine 运行时参数（步数限制、上下文压缩阈值、worker 数量等）。可提交到仓库。
- **`config/prompts/fragments/persona.md`**：QQ 机器人人设片段，由 `qq.orchestrator` 预设的 `persona` 条目引用。不提交到仓库；缺失时自动使用模板 `persona.example.md`。节点提示词都在 `config/prompts/` 的预设里（规则见 [docs/configuration.md](docs/configuration.md)「提示词预设」）。

`data/config.yaml` 默认通过 `${OPENAI_BASE_URL}` 等引用 `.env` 中的变量，通常无需额外编辑。

### 4. 构建 Web 前端（可选）

```bash
cd adapters/web/frontend
npm ci
npm run build
cd ../../..
```

Supervisor 启动后会自动挂载 `adapters/web/frontend/dist/` 到 `/web/` 路径。如果不需要 Web 界面，可跳过此步。

### 5. 启动服务

```bash
python main.py
```

Supervisor 默认监听 `127.0.0.1:8765`。可通过环境变量修改：

```env
CLONOTH_HOST=0.0.0.0
CLONOTH_PORT=8765
```

启动后访问 `http://localhost:8765/web/` 进入 Web 界面。

生产环境使用 systemd，单元模板见 `deploy/systemd/`（替换 `@INSTALL_DIR@` 后安装）。

### 6. 一步部署（快捷命令）

以上步骤合并为一条命令：

```bash
python3.11 -m venv .venv && \
. .venv/bin/activate && \
python -m pip install -U pip && \
python -m pip install -r requirements.txt && \
cp .env.example .env && chmod 600 .env && \
mkdir -p data && \
( test -f data/config.yaml || cp config.example.yaml data/config.yaml ) && \
( test -f data/policy.yaml || cp policy.example.yaml data/policy.yaml ) && \
( test -f config/prompts/fragments/persona.md || cp config/prompts/fragments/persona.example.md config/prompts/fragments/persona.md ) && \
( cd adapters/web/frontend && npm ci && npm run build ) && \
echo "编辑 .env 填入 API Key，然后运行 python main.py"
```

### 7. 运行测试与自检

```bash
python -m pip install -r requirements-dev.txt

# 推送前门禁：后端测试 + 节点/配置自检（以入库的 config.example.yaml 为配置）
# 结果写到 test-results/check-<时间戳>/，只保留最近 5 次；改了前端时在开发机加 --with-frontend
python scripts/check.py

# 只跑部分测试
python scripts/check.py --suite backend tests/test_hooks.py

# 部署或改完配置后离线自检（查本机 data/config.yaml、节点、委派目标与渠道引用，
# 以及 .env、data/config.yaml 与其备份等含密钥/会话文件是否被其他用户可读）
python scripts/doctor.py
```

密钥只通过 WebUI 写入 `data/config.yaml`；这类文件由程序以 0600 写入、备份目录以 0700 创建。doctor 对 group/other 可访问的文件或目录报 warn 并给出 `chmod 600` / `chmod 700` 修复命令（上级目录已是 0700 时不报）；在 Windows 等权限位不反映 ACL 的平台上该项为 skip。

测试离线运行：`tests/conftest.py` 清理 `CLONOTH_*`、`OPENAI_*` 等环境变量，禁止测试进程及其 Python 子进程连接本机以外地址和服务端口（8765、18080，可用 `CLONOTH_TEST_FORBIDDEN_PORTS` 追加）。确需外网的测试标 `@pytest.mark.allow_network`，只在 `CLONOTH_TEST_NETWORK=1` 时运行。

### 环境变量参考

| 变量 | 用途 | 默认值 |
| --- | --- | --- |
| `OPENAI_BASE_URL` | 全局 LLM API 端点 | `https://api.openai.com/v1` |
| `OPENAI_API_KEY` | 全局 LLM API Key | 无（必填） |
| `OPENAI_MODEL` | 全局默认模型 | `gpt-4o-mini` |
| `ANTHROPIC_API_KEY` | Anthropic Provider Key | fallback 到全局 |
| `DEEPSEEK_API_KEY` | DeepSeek Provider Key | fallback 到全局 |
| `GEMINI_API_KEY` | Gemini Provider Key | fallback 到全局 |
| `CLONOTH_HOST` | Supervisor 监听地址 | `127.0.0.1` |
| `CLONOTH_PORT` | Supervisor 监听端口 | `8765` |
| `CLONOTH_LOG_LEVEL` | 日志级别 | `info` |
| `CLONOTH_ADMIN_TOKEN` | Admin API 认证 token | 自动生成 |

## 详细文档

更多设计和集成说明见 `docs/` 目录：

- [架构说明](docs/architecture.md)
- [Bot 集成指南](docs/bot_integration.md)
- [工具系统](docs/tools_and_evolution.md)
- [插件系统](docs/plugin-system.md)
- [Skill 系统](docs/skills.md)
- [配置说明](docs/configuration.md)

## 扩展入口

- 新增模型后端：在 `providers/` 中新增 Provider 实现，并接入 `ProviderRegistry` 约定。
- 新增 Hook：实现 `Handler`，通过 Hook 注册表注册到对应 Hook 点。
- 新增外部插件：在 `plugins/` 中创建插件文件，声明 `PLUGIN_META` 或提供 `register(ctx)` 函数。
- 新增工具：在 `tools/` 或 `toolbox/` 的约定位置实现工具，并完成注册。
- 新增技能：在 `skills/` 中添加技能说明文件，并配置触发策略。

## 许可

请以仓库中实际提供的许可文件为准。

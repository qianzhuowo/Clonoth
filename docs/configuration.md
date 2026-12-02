# 配置说明

本文说明 Clonoth 当前仓库中的主要配置文件：`config/runtime.yaml`、`config/nodes/*.yaml`、`data/policy.yaml`，以及常用环境变量。

## runtime.yaml 结构

`config/runtime.yaml` 是运行时调优配置，可以提交到仓库。敏感信息应放在环境变量或 `data/config.yaml` 中，不应写入此文件。

当前结构如下：

```yaml
version: 1
engine: {}
providers: {}
meta: {}
tools: {}
skills: {}
memory: {}
shell: {}
supervisor: {}
```

### engine

`engine` 控制引擎执行行为。

常用字段：

- `max_steps`：单个 AI 节点最多执行步数。
- `streaming`：是否启用流式输出。
- `history_limit`：加载历史消息数量上限。
- `poll_interval_sec`：轮询间隔。
- `max_workers`：并发 task 处理数。
- `model`：全局默认模型。为空时使用 provider 或配置中的默认值。
- `tool_mode`：全局默认工具模式，支持 `native`、`fake-native`、`json`。节点可以覆盖。

子结构：

- `compact`：上下文压缩配置，例如 `threshold_tokens` 和 `keep_recent`。
- `context`：单次请求上限 `request_max_tokens`（0 = `compact.threshold_tokens` × 1.25）。超限时只在发出的请求里折叠旧工具结果、必要时省略更早的完整任务，历史不变。所有走推理循环的节点（含 fallback 替代调用）都经过它；生图插件 draw agent 的独立调用循环暂不经过。本任务第一次折叠后才向模型提供 `read_tool_result`（按 call_id 分页读回原文，每页 ≤12000 字、每任务 ≤48000 字，只读本会话/子会话/父会话；节点 `control_tools` 可关闭）。
- `tool_catalog`：工具 schema 骨架化，`mode: off|auto|on`（默认 `auto`）、`auto_threshold_chars`（默认 24000，真实工具定义 JSON 字符数）。每个任务构建工具列表时决定一次；auto 超阈值时先折叠 MCP 工具（注册时带 `source: mcp`），仍超再折叠其他（大的先）。折叠的工具仍可直接调用，模型用伪工具 `tool_help(names)` 取完整定义（每次 ≤8 个 / 24000 字，只含本节点可见工具；只在确实折叠时注入）。节点 yaml 可写 `tool_catalog:` 覆盖、`tool_catalog_expand: [工具名]` 始终展开。
- `child_session`：子会话隔离配置，例如 `ttl_hours`、`max_per_parent`、`main_session_enabled`。
- `retry`：LLM 调用失败后的重试配置，例如最大重试次数、初始延迟、最大延迟和退避倍数。
- `http`：引擎 HTTP 客户端超时。
- `supervisor`：引擎访问 Supervisor 的健康检查和等待轮询配置。
- `tool_trace`：工具调用日志和进度参数截断长度。
- `signals`：进程内信号总线配置。

### providers

`providers` 保存 provider 相关运行时参数。目前示例中有：

```yaml
providers:
  openai:
    timeout_sec: 600.0
```

provider 实现由 `providers/` 包自动发现。新增 provider 文件时，类需要继承 `BaseProvider` 并声明 `provider_name`。

### meta

`meta` 控制内置元工具的一些限制：

- `execute_command.default_timeout_sec`：命令默认超时。
- `execute_command.max_output_chars`：命令输出最大内联字符数。
- `git.diff_max_chars`：Git diff 最大字符数。
- `search.max_file_size_bytes`：搜索时单文件大小上限。
- `search.max_matches`：搜索最大匹配数量。

### tools

`tools` 保存工具运行参数。当前配置包含：

```yaml
tools:
  command:
    default_timeout_sec: 60.0
```

脚本式自定义工具还会读取 `tools.script.default_timeout_sec`。如果未配置，代码默认使用 60 秒。

### skills

`skills.max_budget_chars` 控制 Skill 正文最大注入字符数。`0` 表示不限制。

### memory

`memory.max_budget_chars` 控制记忆最大注入字符数。`0` 表示不限制。

`memory.auto_extract` 控制会话结束后的自动记忆提取：

- `enabled`：是否启用。
- `node_id`：记忆提取节点。
- `min_messages`：会话消息数少于该值时跳过。
- `min_increment`：自上次提取后新增消息数达到该值才再次触发。

`memory.dream` 控制定期记忆整理：

- `enabled`：是否启用。
- `cron`：UTC cron 表达式。
- `node_id`：记忆整理节点。
- `min_sessions`：至少有多少不同 session 活动后触发。
- `conversation_key`：dream 使用的会话标识。

### shell

`shell` 是历史命名空间。内置 CLI/TUI shell 已移除，目前仅保留：

- `entry_node_id`：默认入口节点。

### supervisor

`supervisor.process_manager` 控制 Supervisor 拉起和停止子进程：

- `stop_wait_timeout_sec`：停止等待时间。
- `engine_workers`：引擎 worker 数量。

## 模型解析顺序

模型和 provider 的解析层级从高到低：

1. 会话级 provider override（`data/sessions.json` 中每个 session 的 `provider_override` 字段，通过 Web 前端或 API 设置）
2. 节点配置中的 `model` / `provider` / `api_key` / `base_url` 字段
3. `data/config.yaml` 中的全局 provider 配置
4. 环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL` 等）

早期版本中存在的 `config/model_routing.yaml` 已移除，当前不再使用。


## 节点配置

节点配置位于：

```text
config/nodes/*.yaml
```

系统内建节点由所属内置插件通过 PLUGIN_META.nodes 声明（声明文件在 `engine/builtin/nodes/`）；`config/nodes/` 为文件来源，优先级低于插件声明。

一个典型节点如下：

```yaml
id: bot_adapter
type: ai
name: MyMainNode
description: 通用节点
tool_access:
  mode: all
skills:
  mode: all
delegate_targets:
  - other_node
# 可选：换绑到另一套提示词预设；省略 = 与节点同 id 的预设（config/prompts/bot_adapter.yaml）
# preset: bot_adapter.alt
```

常用字段：

| 字段 | 说明 |
| --- | --- |
| `id` | 节点 ID。通常与文件名一致。 |
| `type` | 节点类型，支持 `ai` 或 `tool`。 |
| `name` | 显示名称。 |
| `description` | 节点说明。 |
| `preset` | 绑定的提示词预设 id，省略时为节点 id（见下「提示词预设」）。节点 YAML 不再有 `prompt` 字段：仍含 `prompt` 的节点加载时报错，需运行 `scripts/migrate_prompts_to_presets.py`。 |
| `model` | 节点专用模型。为空时使用全局默认。支持 `${VAR}` 和 `$ENV{VAR}`。 |
| `api_key` | 节点专用 API key。支持环境变量引用。 |
| `base_url` | 节点专用 base URL。支持环境变量引用。 |
| `provider` | provider registry key，例如 `openai`、`openai-responses`、`anthropic`、`gemini`。 |
| `provider_options` | 透传给 provider 的参数。 |
| `tool_mode` | 覆盖全局工具模式。支持 `native`、`fake-native`、`json`。 |
| `output_mode` | 输出模式，支持 `tool_only` 或 `hybrid`。 |
| `delegate_targets` | 允许委派的目标节点列表。 |
| `switchable` | 设为 `false` 时节点只能被委派调用，不能作为会话入口：switch_node、`/v1/inbound` 指定 `entry_node_id`、定时任务指定入口都会被拒绝（`system.*` 与不存在的节点同样拒绝）。委派消息不受此限。默认 `true`。 |

### 提示词预设 `config/prompts/`

AI 节点的提示词只来自预设文件，节点按 id 绑定（`preset` 字段，默认为节点 id）：

| 内容 | 位置 | 规则 |
| --- | --- | --- |
| 预设 | `config/prompts/<id>.yaml`（私有）/ `<id>.example.yaml`（入库模板） | 私有优先，缺失用模板（`clonoth_runtime.local_or_template`）。插件经 `PLUGIN_META.prompts` 声明的预设优先于两者，只读（内建 `system.*` 节点的预设在 `engine/builtin/prompts/`）。 |
| 片段 | `config/prompts/fragments/<name>.md` / `<name>.example.md` | 同上。人设是普通片段：部署机的私有人设在 `config/prompts/fragments/persona.md`，模板 `persona.example.md`；通用规则 `shared.example.md`。 |

```yaml
id: qq.orchestrator
name: QQ 综合入口
target: node
merge_adjacent_roles: true   # 默认 true：相邻同角色条目合并成一条消息
entries:
  - {id: shared, name: 通用规则, role: system, fragment: shared}
  - {id: persona, name: 人设, role: system, fragment: persona}
  - id: main
    name: 主提示词
    role: system          # system / user / assistant，逐条可改
    content: |
      你是 {{node_name}}（{{node_id}}）。当前时间：{{now}}。
      {{instruction}}
  - slot: section:draw.image_tools   # 把一个 static prompt section 放到这里
  - slot: history                    # 会话历史，必须且只出现一次
  - {id: tail, role: system, enabled: false, depth: 2, content: "历史后提醒"}
```

- 文本条目：`id`（预设内唯一，`[A-Za-z0-9_-]{1,64}`）、`name`、`role`、`enabled`（默认 true）、`content` 与 `fragment` 二选一、可选 `depth`（从末尾倒数第 N 条处插入）、可选 `scope: dynamic`（不放在前缀里，而是进本轮动态上下文，按内容去重；不能设 depth）。内容与片段都渲染 `{{变量}}`（`node_id node_name now instruction workspace_root os_name …`），片段内不再支持嵌套引用。
- `merge_adjacent_roles`（预设级，默认 `true`）：相邻、同角色的静态条目合并成一条消息。条目原文按顺序以**一个换行**连接，再去掉整条首尾空白；条目原文不去空白，所以片段文件末尾的换行会留下，形成空行（与旧版 `{{include}}` 内联展开的单条 system 逐字一致，也与 SillyTavern 的 squash system messages 用同一连接符）。槽位（`history`、`section:<name>`）打断合并；`scope: dynamic` 条目、停用条目、history 后带 `depth` 的条目不参与也不打断合并。设为 `false` 时每个启用的文本条目各自成一条消息（去掉自身首尾空白）。
- 槽位：`history`（必须一次；其后的条目在本轮输入与动态上下文之后，带 depth 的倒插）、`section:<name>`（只能在 history 前、不能停用）。没被槽位放置的 static section 按注册 order 排在 history 前。动态 section 与本轮输入固定紧跟历史，不能放置。
- 预设或片段缺失、校验失败时节点运行报错，`scripts/doctor.py` 用同一套解析检查（片段用模板代替报 warn）。

#### 插件 target（以绘图规划 `draw.planner` 为例）

被插件接管拼装的节点不用 `node` 词表，而用插件经 prompts face 注册的 target（`PluginPromptsFace.register_target(name, spec, preview=…)`，engine 与 supervisor 两个进程都注册；spec 格式见 `engine/prompt_presets.py`「registered targets」）。解析、校验、片段读取、相邻合并仍是同一套实现，target 只给出词表与约束：

- 槽位由插件定义，可声明 `required` / `max` / `can_disable`，`ordered_slots: true` 时槽位按词表顺序出现；没有 `history`，所以文本条目不能设 `depth` / `scope: dynamic`。
- 槽位的**片段位**：`fragments: {part: 片段名 | null}`，每个声明的 part 都要写，可选 part 写 `null` 即停用；part 可声明必需占位符，保存预设、保存被引用的片段时缺了返回 422（预览只给警告）。
- 节点要求的 target 由 `bindings[].target` 给出；换绑只能绑到同 target 的预设。预览对插件 target 调用插件注册的 `preview`（与插件运行时同一个拼装入口）。
- 可选 `editor: {plugin, panel, view, label}`：这类预设由插件面板编辑。主「提示词」页仍列出它们（标注“在…编辑”），选中后不显示条目编辑器，只给跳转按钮（打开设置页签 `plugin:<plugin>:<panel>`，并把 `view` 作为 iframe 地址的 hash 交给面板页）；导入酒馆预设时选了这类 target，保存后也跳过去。

`draw.novelai_planner` 的预设是 `config/prompts/draw.novelai_planner(.example).yaml`，四个阶段槽位各一次、顺序固定、不能停用：

| 槽位 | 内容 | 片段位（模板默认片段） |
| --- | --- | --- |
| `draw.stage.setup` | 一条 system：开场 + 材料说明与输出去向 + 工具说明（文本工具协议时） | `opening`（`novelai/top-system`，可停用） |
| `draw.stage.materials` | REQUIRED ACTION + 预建 `read_scene_materials`；返回内容 = 内容模板 | `content`（`novelai/content`，必需，须含 `{{characterInfo}}` 与 `{{drawRequest}}`） |
| `draw.stage.guide` | 预建 `read_drawing_guide`；返回 TAG 指南（按当前默认画风预设的模型选 V4.5 / V5）+ 场景规则 + 数量约束 | `guide`（`novelai/tag-guide`）、`guide_v5`（`novelai/tag-guide-v5`）、`rules`（`novelai/scene-rules`），均可停用 |
| `draw.approval` | 预建 `request_draw_approval` → APPROVED | — |

槽位之间的文本条目是自定义消息（按 `merge_adjacent_roles` 合并，槽位打断合并，不会并进阶段消息）；放在 `draw.approval` 之后即“提交确认之后”。材料说明、数量约束、角色清单由插件按配置生成，不是片段。`submit_scene_plan` 的字段说明在 `tools/drawtools/settings.yaml` 的 `planner.field_descriptions`。

这个预设的编辑器是绘图面板「提示词模板」页（`editor` 指向它；主「提示词」页只列出并跳转），四个页签都读写上面的管理接口：

- **请求结构**（`plugins/draw/web/layout-editor.js`）：四个阶段成组显示，阶段里是固定消息（执行步骤、预构建调用 / 返回，原文取自预览）和内置块；自定义消息可加在最前、各阶段之后或提交确认之后，拖拽 / 键盘排序、启停、改名称 / role / 内容、多选复制删除、撤销。阶段的先后不能改（交互里只做这一条顺序检查，其余约束由后端校验，422 原样提示）。列表下方的“合并相邻同角色的自定义消息”即预设的 `merge_adjacent_roles`。“保存结构”= PUT 预设（条目 + `merge_adjacent_roles`），带 `revision`，409 时给出“重新加载 / 覆盖”。
- **内置块就地编辑**：开场、内容模板、TAG 指南（当前默认画风预设的模型用的那份：`guide` 或 `guide_v5`）、场景规则 = 编辑阶段槽位片段位引用的片段（写 `config/prompts/fragments/<name>.md`）；“恢复默认”= 删私有片段；409 同样给出重新加载 / 覆盖。材料说明、可用工具、数量约束由插件生成，只能预览。
- **内容模板**：与请求结构里“角色与绘图请求”行是同一个片段。
- **链预览**：主预览接口的消息按来源段分节（自定义条目标“自定义”），最后附 `submit_scene_plan` 的字段说明与 schema；有未保存的草稿（结构或片段）时按草稿组装。
- **工具字段说明**：`planner.field_descriptions`。

「设置 · 提示词」页的条目编辑器（`PromptLayoutEditor.tsx`）与绘图「请求结构」是同一套观感：条目按发送位置分组，左侧竖排组名 + 色条，role 徽标着色。引擎节点预设的组（由条目的位置与 `slot` / `scope` / `depth` 算出，不写入文件）：

| 组 | 条目 | 发送位置 |
| --- | --- | --- |
| 前置区 | history 之前的静态条目、`section:<name>` 槽位（未放置的 static section 作为只读行列出，可“放置”） | 消息开头，可缓存 |
| 会话历史 | `slot: history`（锚点）、history 之后带 `depth` 的条目、「本轮输入」固定行 | 历史里按 depth 倒插；本轮输入紧跟历史 |
| 动态区 | `scope: dynamic` 条目、插件 dynamic section（只读） | 本轮输入之后的 Dynamic 消息 |
| 后置区 | history 之后、不带 depth 的静态条目 | Dynamic 之后 |

拖动（指针事件，触屏同路径）或聚焦把手后 ↑↓ 键排序；组只由条目属性决定，拖拽不改 scope / depth：静态条目可在前置 / 后置之间移动（条目里的“位置”也能改），section 槽位只能在前置区，动态条目只在动态区内排序，会话历史槽位固定。换组后按组顺序写回条目数组（与发送顺序等价）。插件 target 的预设按槽位（阶段）分段。另有启停、就地编辑（条目字段、引用的片段、槽位片段位；片段保存 / 恢复默认）、Ctrl / Shift 多选与批量启停 / 复制 / 删除、删除后撤销、组折叠与整体折叠、“未保存”徽标。节点绑定卡只对换绑过的节点标“已换绑”并给“恢复默认”。

两边的视觉规则只有一份：`adapters/web/frontend/src/styles/prompt-layout.css`（类名前缀 `ple`，颜色只取 `--duties-*`）。它在 `:root` 声明两组语义 token：`--duties-role-*`（条目 role：system / user / assistant / tool）与 `--duties-src-*`（来源 kind：预设条目、片段、section、动态、会话历史、本轮输入…）。编辑器行上的 role 徽标 / 来源徽标与预览抽屉的消息 role / 段着色用同一组 token。设置页由 `main.tsx` 引入；插件面板 iframe 不带这份样式，由 `themeBridge` 把宿主样式表里选择器含 `.ple` / `.ple-*` 的规则（连同包含它们的 `@media` / `@supports`）与 `:root` token 原文注入面板文档——插件面板要用同样的结构编辑器外观，直接用 `ple-*` 类名即可。

管理接口（`supervisor/routes/prompts.py`，需管理员鉴权；写操作由配置审计记录）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/v1/admin/config/prompts` | `{presets, bindings}`：每个预设的来源（plugin / private / template）、绑定节点、`revision`、校验错误；每个 AI 节点当前绑定的预设 |
| GET / PUT / DELETE | `/v1/admin/config/prompts/{id}` | 读（原文 `raw` + 结构化 `preset`）/ 写私有文件（`preset` 或 `raw` 二选一，同一套校验）/ 删私有文件（有模板 = 恢复默认；无模板且被节点绑定时 409） |
| POST | `/v1/admin/config/prompts/{id}/copy` | `{new_id, name?}` 复制为私有预设（插件预设只读，复制后再改） |
| GET | `/v1/admin/config/prompts/fragments` | 片段列表与引用它的预设 |
| GET / PUT / DELETE | `/v1/admin/config/prompts/fragments/{name}` | 片段读 / 写私有文件（引用它的预设声明的占位符缺失时 422）/ 删私有文件（有模板 = 恢复默认；无模板且被引用时 409） |
| POST | `/v1/admin/config/prompts/import` | 导入酒馆预设：`{source（JSON 对象或原文）, preset_id, name?, target?, dry_run, bind?: {node_id, revision}}`；dry_run 返回 `{ok, preset, raw, report, error, exists}`，保存时 id 已存在 409、校验失败 422（见下文「导入 SillyTavern 预设」） |
| GET | `/v1/admin/config/prompts/targets` | 各 target（`node` 与插件注册的）的槽位词表、片段位、约束与可放置的 static section |
| PUT | `/v1/admin/config/nodes/{id}/preset` | 换绑：只改节点 YAML 的 `preset` 行（空或等于节点 id = 默认绑定），下一次新请求生效 |
| POST | `/v1/admin/config/prompts/preview` | `{node_id, preset_id?, preset?/raw?（草稿）, fragments?（片段草稿）, session_id?, sample_input?}` → 消息、来源段、体积；`node` 走引擎唯一拼装入口，插件 target 走插件注册的 preview，不写盘 |

写接口都带 `revision`（读接口返回的内容指纹；不存在为 `""`），与磁盘不一致返回 409。只写私有文件，`*.example.*` 模板与插件文件不动。预览在 supervisor 进程执行（该进程也挂 `prompt_sections`，section render 以 `preview=True` 只读运行）；工具定义只在 engine 进程生成，预览只列节点的 `tool_mode` 与 `tool_access`。

从旧版（节点 YAML 的 `prompt` / `{{include:…}}` / `# %%DYNAMIC%%`）升级：先 `git pull`，再运行 `python scripts/migrate_prompts_to_presets.py --check`，无错误后去掉 `--check` 运行，然后重启。脚本把 `config/nodes/_*.md` 片段原文搬到 `config/prompts/fragments/`（`_persona.md` → `persona.md`），把仍含 `prompt` 的节点（如 `.local.yaml`）转成预设；对每个节点比较迁移前后拼接的提示词文本，不一致即失败、不写任何文件。脚本离线、幂等。

同一个脚本也迁移绘图规划提示词：`tools/drawtools/prompts/novelai/{top-system,tag-guide,tag-guide-v5,scene-rules}.md`（私有文件）逐字搬到 `config/prompts/fragments/novelai/`，`settings.yaml` 的 `planner.content_template`（非空时）写成 `config/prompts/fragments/novelai/content.md`，并从 `settings.yaml` 删掉 `planner.layout` / `planner.content_template`；目标已存在且内容不同、`planner.layout` 含自定义消息（需在提示词页重建）、私有 `config/prompts/draw.novelai_planner.yaml` 仍是旧 node 预设时报错不写。自检：冻结的旧拼装与新拼装在 V4.5/V5 × 原生/文本工具协议 × 有/无角色 8 种组合下逐条比较 role / content / tool_calls，不一致即失败。

#### 导入 SillyTavern（酒馆）预设

「设置 · 提示词」左栏「导入酒馆预设…」：上传或粘贴酒馆的 Chat Completion 预设 JSON（或 Prompt Manager 导出文件）→ 转换预览（条目、说明与警告，不写文件）→ 填新预设 id / 名称 / target，保存为私有预设 `config/prompts/<id>.yaml`，可选同时把一个节点换绑过去。只在导入时一次性转换（`engine/prompt_presets_st.py`），运行时不认酒馆格式；结果必须通过上面的预设校验，否则预览里报告、保存返回 422。

| 酒馆 | 导入为 |
| --- | --- |
| `prompt_order` | 取 `character_id` 100001 的一组（酒馆 Chat Completion 的 Prompt Manager 用全局策略，dummyId 即 100001）；没有就取条目最多的一组并警告；旧格式平铺列表直接用；没有 `prompt_order` 则按 `prompts` 顺序全部启用。不在所选顺序里的条目不导入（酒馆也不发送） |
| 文本条目（`main`、`nsfw`、`jailbreak`、`enhanceDefinitions`、自定义条目） | 文本条目：`identifier` → `id`（非法字符换成 `_`，重名加后缀）、`name`、`role`（默认 / 非法 → system）、`enabled`（取自 prompt_order）、`content`；空内容保留（两边都不发送） |
| `chatHistory` | `slot: history`；其后的相对条目（如 Post-History Instructions）= history 之后、本轮输入之后的条目；缺失时 history 放在末尾并警告 |
| `injection_position: 1`（绝对位置）+ `injection_depth` / `injection_order` | history 之后带 `depth` 的条目；同深度按酒馆的时间顺序排（order 小的先，assistant → user → system）。差异：A 从整个消息列表末尾倒数，酒馆只在聊天记录里倒数；酒馆把同深度同 order 同角色的多条合成一条，A 各自一条 |
| 标记位 `worldInfoBefore` / `worldInfoAfter` / `charDescription` / `charPersonality` / `scenario` / `personaDescription` / `dialogueExamples` 及未知标记位 | 不转换（A 没有世界书、角色卡、Persona），在报告里列出 |
| `squash_system_messages` | `merge_adjacent_roles` 按源值写，默认写 `false`（酒馆默认 false）。差异：酒馆只合并相邻、无 name 的 system 消息，且包括聊天记录与注入的 system；A 合并相邻同角色的静态条目，槽位打断，带 depth 的条目不参与；两边都用一个换行连接 |
| 宏 | `{{char}}` → `{{node_name}}`、`{{input}}` → `{{instruction}}`、`{{newline}}` → 换行、`{{noop}}` → 空、`{{// 注释}}` → 删除（大小写不敏感）；其余（`{{user}}`、`{{random::…}}`、`{{setvar::…}}`、`{{time}}` 等）原样保留并逐条列出——A 不认识的 `{{…}}` 会按原文发给模型 |
| `injection_trigger`、`forbid_overrides` | 忽略；`injection_trigger` 非空时警告（A 没有生成类型，总是发送） |
| 其余顶层字段（采样参数、模型与接口设置、`new_chat_prompt`、`assistant_prefill` 等） | 不导入，字段名列在报告里；`new_chat_prompt` / `assistant_prefill` 非空时警告（酒馆普通生成会发送） |

target 选插件 target（如 `draw.planner`）时，该 target 的槽位按顺序放在原 Chat History 处（片段位用默认片段），绝对位置条目去掉 depth 放在末尾并警告。

### 工具访问控制

```yaml
tool_access:
  mode: all
  allow: []
  deny: []
```

支持模式：

- `none`：不允许工具。
- `all`：允许所有工具，可配合 `deny` 排除部分工具。
- `allowlist`：只允许 `allow` 列表中的工具。

### 控制类伪工具开关

`tool_access` 只控制真实工具。控制类伪工具（`finish`、`ask`、`intermediate_reply`、`compact_context`、`preempt_task`、`switch_node`）由 `control_tools` 字段单独控制：

```yaml
control_tools: all            # 默认，全部注入（旧行为）
control_tools: none           # 全部不注入
control_tools: [finish, intermediate_reply]  # 只注入列出的
```

注意：`finish` 仅在 `output_mode: tool_only` 下注入；`switch_node` 对系统任务不注入。声明一个只有命令执行能力的最小节点：

```yaml
tool_access:
  mode: allowlist
  allow: [execute_command]
skills: {mode: none}
memories: {mode: none}
control_tools: [finish, intermediate_reply]
```

`control_tools: none` 搭配 `output_mode: tool_only` 时节点无法正常 finish，需谨慎。

### Skill 访问控制

```yaml
skills:
  mode: all
  allow: []
```

支持模式：

- `all`：允许所有启用的 Skill。
- `allowlist`：只允许 `allow` 列表中的 Skill。
- `none`：不注入 Skill。

### 记忆访问控制

```yaml
memories:
  mode: all
  allow: []
```

支持模式：

- `all`
- `allowlist`
- `none`

## 环境变量说明

Supervisor 启动时会调用 `load_dotenv()`，因此可以通过 `.env` 提供环境变量。但 `.env` 不应提交到仓库。

配置值支持两种环境变量引用写法：

```yaml
api_key: "${OPENAI_API_KEY}"
base_url: "$ENV{OPENAI_BASE_URL}"
```

常用环境变量如下。

### LLM 和 provider

- `OPENAI_API_KEY`：OpenAI 或兼容接口 API key。
- `OPENAI_BASE_URL`：OpenAI 兼容接口 base URL。
- `OPENAI_MODEL`：默认模型名，可在 `data/config.yaml` 中引用。
- `<PROVIDER>_API_KEY`：非 OpenAI provider 的 API key，例如 `ANTHROPIC_API_KEY`、`GEMINI_API_KEY`。
- `<PROVIDER>_BASE_URL`：非 OpenAI provider 的 base URL，例如 `ANTHROPIC_BASE_URL`、`GEMINI_BASE_URL`。

### Supervisor

- `CLONOTH_HOST`：Supervisor 监听地址，默认 `127.0.0.1`。
- `CLONOTH_PORT`：Supervisor 监听端口，默认 `8765`。
- `CLONOTH_LOG_LEVEL`：日志级别，默认 `info`。
- `CLONOTH_ACCESS_LOG`：是否启用 uvicorn access log。
- `CLONOTH_SUPERVISOR_URL`：Engine 访问 Supervisor 的地址。
- `CLONOTH_WORKER_ID`：Engine worker ID。未设置时自动生成。
- `CLONOTH_ADMIN_TOKEN`：Admin API 访问令牌。

### 自定义工具和外部服务

- `GEMINI_API_KEY`：`read_image.py` 可使用。
- `DISCORD_BRIDGE_HOST`：`discord_manage.py` 连接 Discord Bridge 时使用，默认 `127.0.0.1`。

### MCP

MCP 客户端配置中的 `env` 和 `headers` 可以引用环境变量。例如：

```yaml
clients:
  github:
    transport: stdio
    enabled: true
    command: npx
    args:
      - -y
      - "@modelcontextprotocol/server-github"
    env:
      GITHUB_PERSONAL_ACCESS_TOKEN: "${GITHUB_PERSONAL_ACCESS_TOKEN}"
```

不要把真实 API key、GitHub token 或其他访问凭据明文写入 `data/mcp_clients.yaml`、`config/*.yaml` 或文档。
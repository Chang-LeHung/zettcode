# 插件 API 参考

`zettcode.plugin_api` 导出的类、hook 组、上下文方法与运行时契约速查表。完整示例请见[插件快速上手](/zh/guide/extend/plugin-quickstart)和[插件开发指南](/zh/guide/extend/plugin-guides)。

## `Plugin` 与 `TuiPlugin`

| 成员 | 类型/形式 | 含义 |
| --- | --- | --- |
| `name` | `str` | `deps`、`[plugins.<name>]`、诊断与 `/plugins` 使用的身份。默认等于 entry-point 名称。 |
| `origin` | `str` | entry-point 名称（单文件插件为文件名主干），由加载器设置。供 `[plugins] disable`/`enable` 匹配。 |
| `description` | `str` | 一句话简介，展示在 `/plugins`、SDK 与服务端（未加载包回退为包元数据摘要）。 |
| `deps` | `tuple[str, ...]` | 必须先于本插件激活的插件 **name**。 |
| `priority` | `int` | 宿主 extension 内插件之间的顺序（数值小的先执行；默认 `100`）。 |
| `setting` | `str \| None` | 用配置键替代 `[plugins] disable` 的开关（程序内部使用）。 |
| `rank` | `int` | 无依赖关系插件之间的平局顺序（小的先；默认 `0`）。跨插件服务依赖必须使用 `deps`。 |
| `tips` | `tuple[str, ...]` | 等待行提示元组，在 `activate` 后校验并快照（默认 `()`）。 |
| `default_enabled()` | `@classmethod -> bool` | 返回 `False` 表示需 `[plugins] enable = ["<origin>"]` 才加载。默认 `True`。 |
| `cli_arguments()` | `@classmethod -> tuple[CliOption, ...]` | 为 `zettcode` 与 `zettcode daemon spawn` 声明全局 CLI 参数。 |
| `activate(ctx)` | 同步方法 | 同步注册全部贡献项。 |
| `aclose()` | 异步方法 | 关闭时按激活逆序调用一次，释放长期资源。 |
| `export_child(child)` | 同步方法 | 返回 daemon 交接用的 JSON 安全非秘密 `dict`（<= 16 KiB）或 `None`。 |
| `restore_child(state)` | 同步方法 | 在 `activate()` 前恢复 daemon 导出的状态。 |
| `child_extensions(child)` | 同步方法 | 为子会话（`daemon` 或 `subagent`）返回新的 extension 元组。 |

`TuiPlugin` 在 `Plugin` 基础上增加四个可选行渲染方法：`render_header_left`、`render_header_right`、`render_status_left`、`render_status_right`。均接收 `ShellContext`，返回 `str`、`TextLine`、`Row`、`None` 或 `(segment, True)`（接管整边）。

## Agent hook 组

按需覆盖即可。除 `accept` 外均为异步方法，默认空操作：

| 组 | 方法 |
| --- | --- |
| setup | `on_tool`、`on_state`、`on_message` |
| run | `before_run`、`after_run`、`on_success`、`on_error` |
| turn | `before_turn`、`after_turn` |
| model | `before_model`、`after_model` |
| tool | `before_tool`、`after_tool` |
| maintenance | `on_compact` |
| events | `accept(config, event) -> bool`、`on_event` |
| middleware | `on_model_request`、`on_tool_call` |

hook 签名与可变上下文来自 `zett-agent`。使用 `ctx.agent.register_extension()` 注册完整 `AgentExtension`，或使用 `ctx.agent.register_extension_factory(name, build)` 延迟构建。

## 上下文方法

| 方法 | 契约 |
| --- | --- |
| `ctx.service(name, kind)` | 查找必需 service；缺失抛 `LookupError`，类型不符抛 `TypeError`。 |
| `ctx.find(name, kind)` | 查找可选 service；缺失返回 `None`，类型不符抛 `TypeError`。 |
| `ctx.provide(name, value)` / `ctx.inject(name, value)` | 向后续插件发布 service；名称必须唯一、非空，且不能是六个 `PLUGIN_*` 内置名。 |
| `ctx.agent.register_provider(Provider)` | 向 `/model` 添加模型提供商。 |
| `ctx.agent.register_model(provider, ProvidedModel)` / `register_models(...)` | 向已有 provider 追加模型。 |
| `ctx.agent.register_extension(AgentExtension)` | 注册完整 `zett-agent` 扩展。 |
| `ctx.agent.register_extension_factory(name, build)` | 延迟至 agent 构建时创建扩展；`build` 可返回 `None`。 |
| `ctx.agent.register_mention(MentionProvider)` | 注册 `@` 资源提供方。 |
| `ctx.agent.register_trigger(Trigger, handler)` | 注册进程级或整机级后台触发器。 |

### 内置 Service {#built-in-services}

由 `zettcode.plugin_api` 导出的常量：

| Service | 类型 | 可用时机 | 用途 |
| --- | --- | --- | --- |
| `PLUGIN_AGENT` | `AgentGroups` | 始终 | 注册 extension、provider、mention、trigger |
| `PLUGIN_COMMANDS` | `CommandGroups` | 始终 | plain `/commands` |
| `PLUGIN_TUI` | `TuiGroup` | 仅终端 | 终端命令、行、配色、宠物、presenter |
| `PLUGIN_CONFIG` | `ZettCodeConfig` | 始终 | 解析后的配置 |
| `PLUGIN_WORKSPACE` | `Path` | 始终 | 会话工作区 |
| `PLUGIN_SETTINGS` | `PluginSettings` | 始终 | 插件配置表 |
| `LLM` | `ModelAccess` | engine | `.models` 与 `.ask(...)` 旁问 |
| `PLUGIN_CLI` | `dict[str, dict[str, object]]` | engine | 按 origin 分组的 CLI 参数 |
| `HOST_LINK` | `HostLink` | 终端 | TUI 命令的晚绑定 `CommandHost` |
| `HELP` | `HelpService` | 终端，`help` 激活后 | 激活时向 `/help` 追加用法说明 |
| `INBOX` | `Inbox` | 加载消息插件后 | 向会话队列投递事件 |
| `SESSION_STORE` | `SessionStoreService` | engine | 列出已存会话 |
| `USAGE_LEDGER` | `UsageLedgerService` | engine | 读取 token 用量 |
| `CONTEXT_REPORT` | `ContextReportService` | engine | 会话上下文报告 |
| `CONTEXT_PAGE` | `ContextPageService` | engine | `/context` 页面数据与写入 |
| `MODELS` | 按 `ModelConfig` 索引的适配器 | engine | 已构建的模型实例 |
| `CAPABILITIES` | `ModelCapabilities` | 内置 capabilities 插件 | 按模型过滤工具 |
| `POLICY` | `ShellPolicy` | engine | 当前 shell 权限策略 |
| `PERSISTENCE` | `SessionStore` | engine | 存储后端实现 |
| `COMPACTION_COUNTER` | `CompactionCounter` | engine | token 记账 |
| `SELECTED_MODEL` | `ModelConfig` | engine（已配置模型时） | 下一次运行使用的模型 |
| `APPROVAL`、`USAGE`、`CONTEXT`、`SIDES`、`COMPACTION`、`TODOS` | engine 契约 | 内置功能插件 | 各功能 service |

`HARNESS` 与 `DELIVERY` 属于 engine 内部服务，不属于插件公开契约。

## 命令

### Plain 命令（`ctx.commands.register`）

签名：`ctx.commands.register(name, summary, handler, *, when_busy="refuse", subcommands=())`

- `name` 必须以 `/` 开头。
- `subcommands`：`Subcommand(name, description, needs_more)`（或字符串）序列。标记 `needs_more` 的词补全后等待后续输入，`GET /commands` 会同时返回名称与该标记。
- 处理函数接收 `PlainCommandContext`：

| 字段 | 类型 / 含义 |
| --- | --- |
| `argument` | 命令名后去掉首尾空白的参数文本 |
| `level` | `"deny"`、`"ask"`、`"safe"` 或 `"full"` |
| `host` | `PlainCommandHost \| None`（`compact`、`title`、`export`、`locked`、`session_id`、`workspace`、`hub`） |

- 返回类型：
  - `TextCommandResult(message="", notification="", markdown="")`
  - `TurnCommandResult(prompt, shown="", notification="", cache="")`（`cache` 为 `"read"`、`"read_write"` 或 `"off"`）

### 终端命令（`ctx.tui.register_command`）

签名：`ctx.tui.register_command(name, description, handler, *, when_busy="refuse", subcommands=(), background=False)`

- 处理函数为 `async`，接收 `CommandContext`（`argument`、`ui`、`host`、`require_host()`，以及可用时的原始输入 `draft`）。
- `background=True` 表示命令即使在终端空闲时也不占用前台执行槽。
- 返回 `CommandResult(message="", notification="", widget=None, relayout=False, intro="", run=None)`。

### `when_busy` 策略

可传下表中的值（终端命令也可传纯同步函数 `(trimmed_arg) -> policy`）：

| 取值 | 请求运行期间的行为 |
| --- | --- |
| `"refuse"`（默认） | 提示忙碌并拒绝 |
| `"queue"` | 排队至当前请求结束后执行 |
| `"now"` | 并发执行，不占忙槽（仅限只读或惰性设置） |
| `"prompt"` | 仅 plain 命令（同步、无副作用且返回 `TurnCommandResult`）：终端弹出 Follow up / Steer 选择器，服务端视为 `"queue"` |

## 屏幕贡献（`ctx.tui`）

无终端时 `ctx.tui` 为 `None`。

| 方法 | 贡献项 |
| --- | --- |
| `register_command(...)` | 带 `CommandUi` 与 `CommandHost` 的终端 `/command` |
| `register_header_left/right`、`register_status_left/right` | 行片段（`str`、`TextLine`、`Row`）；空 `name` 追加（`segment-N`），`render_*` 覆盖内置；`override=True` 清空整边 |
| `register_turn_segment(name, summary, builder)` | 回合总结项（`name` 须以 `turn-` 开头；接收 `TurnContext(label, seconds, clock, usage, tools, failed_tools)`；受 `[statusline]` 控制） |
| `register_help(command, text)` | 激活时暂存 `/help` 说明（优先使用 [`add_help`](/zh/guide/extend/plugin-guides#adding-usage-notes-to-help)） |
| `register_theme(name, theme, *, description="")` | 配色对象、TOML 路径或构建函数 |
| `register_pet(name, pet, *, description="")` | `Pet` 实例或构建函数 |
| `register_presenter(presenter)` | 对话 `Presenter`；高 `priority` 胜出，同优先级后注册胜出 |
| `register_focus_handler(handler)` | 窗口焦点变化回调 `(focused: bool) -> None` |
| `register_turn_start_handler(handler)` | 轮次开始回调 `() -> None` |
| `register_turn_end_handler(handler)` | 轮次结束回调 `(completed: bool) -> None` |

### `ShellContext`

传给标题行与状态行渲染器：

| 字段 | 类型 | 属性 |
| --- | --- | --- |
| `config` | `ZettCodeConfig` | 解析后的配置 |
| `session` | `SessionState` | `id`、`title`、`name`、`workspace`、`handle` |
| `model` | `ModelState` | `config`、`name`、`effort`、`efforts` |
| `activity` | `ActivityState` | `busy`、`status`、`note`、`auto_shell`、`usage`、`tasks`、`frame`、`permission`、`self_compact` |
| `display` | `DisplayState` | `theme`、`width`、`height`、`screen`、`scrolled_up` |

### `Presenter`

实现 `handle(entry, next)`（返回 `self` 或 `next(entry)`）与 `lines(entry, width, theme, frame)`。可选成员：`priority`（平局优先级）、`gutter`（标记列）、`look`（缓存依赖字段）、`block`（行缓存）、`text_lines`（折行与缩进辅助）、`tool_rendering_alias(name)`（返回 `ToolRenderingAlias | None`）。条目暴露 `id`、`kind`（`EntryKind`）及类型专属字段（`text`、`tool`、`title`、`diff`、`status` 取自 `EntryStatus`：`running`/`completed`/`failed`/`skipped`）。

## 配置与 CLI 参数

| API | 契约 |
| --- | --- |
| `ctx.settings.declare(**defaults)` | 声明 `[plugins.<name>]` 键与默认值（仅支持 `bool`、`int`、`float`、`str`）。可多次调用；类型不符导致激活失败。 |
| `ctx.settings.get(key)` | 读取单个已声明键（未声明则报错）。 |
| `ctx.settings.values()` | 返回全部已声明配置。 |
| `CliOption(flags, dest, help="", default=None, action="store", choices=None, metavar=None)` | 由 `cli_arguments()` 返回。解析值位于 `ctx.service(PLUGIN_CLI, dict).get(origin, {}).get(dest)`。非法选项跳过并提示。 |

## 加载、顺序与失败 {#loading-ordering-and-failure}

- `deps` 引用 `Plugin.name`（非发行包名）；依赖缺失、禁用、失败或成环时，依赖方插件一并被拒绝并说明原因。
- `default_enabled() == False` 的插件仅在 `[plugins] enable` 点名、程序必选或被其他已加载插件依赖时加载。
- 身份重复，或与其他插件冲突的命令名、service 名、extension 名、配色名、宠物名、provider 名、mention kind、trigger 名均会拒绝后加载插件，不影响主程序。
- 无界面进程中 `ctx.tui` 为 `None`，必须保护所有屏幕注册。
- `Plugins.failures` 记录 `origin: why`；`Plugins.taken` 记录被先加载插件抢占的名称。失败插件不提供任何 service。
- `aclose()` 按激活逆序执行；单个插件失败仅记日志，不阻塞其余插件。

## 下一步

- [插件快速上手](/zh/guide/extend/plugin-quickstart)：分步教程与排错对照表。
- [插件开发指南](/zh/guide/extend/plugin-guides)：各功能完整示例。
- [插件](/zh/guide/extend/plugins)：面向用户的安装与配置说明。

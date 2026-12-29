# 插件开发指南

按功能拆解的 ZettCode 插件开发指南。如果是第一次写插件，先阅读[插件快速上手](/zh/guide/extend/plugin-quickstart)；查阅准确签名与契约请见[插件 API 参考](/zh/guide/extend/plugin-reference)。

## 上下文与 Service

`PluginContext` 是插件访问 ZettCode 的唯一入口，其属性是对具名 service 的类型化快捷方式：

```text
ctx.config is ctx.service(PLUGIN_CONFIG, ZettCodeConfig)
ctx.agent is ctx.service(PLUGIN_AGENT, AgentGroups)
ctx.commands is ctx.service(PLUGIN_COMMANDS, CommandGroups)
ctx.tui is ctx.find(PLUGIN_TUI, TuiGroup)       # None without a screen
```

| 成员 | 类型 | 用途 |
| --- | --- | --- |
| `ctx.config` | `ZettCodeConfig` | 解析后的配置（只读） |
| `ctx.workspace` | `Path` | 当前会话的工作目录 |
| `ctx.settings` | `PluginSettings` | 声明并读取 `[plugins.<name>]` 键 |
| `ctx.agent` | `AgentGroups` | extension、provider、mention、trigger、service |
| `ctx.commands` | `CommandGroups` | 跨前端 plain `/commands` |
| `ctx.tui` | `TuiGroup \| None` | 终端专属命令、行、配色、宠物、presenter |
| `ctx.service(name, kind)` | `T` | 必需 service；缺失时抛 `LookupError` |
| `ctx.find(name, kind)` | `T \| None` | 可选 service；缺失时返回 `None` |
| `ctx.provide(name, value)` | `object` | 向后续插件发布 service |

`ctx.service` 与 `ctx.find` 会校验 `kind`，类型不匹配直接抛 `TypeError`。`ctx.provide` 拒绝空名称、六个 `PLUGIN_*` 内置名称及重复名称（含先加载插件已发布的名称）。

对于可选 service（如 `INBOX`、`HOST_LINK`、`SELECTED_MODEL` 及页面 service）请使用 `ctx.find`；仅当依赖明确提供时使用 `ctx.service`。完整列表见[内置 Service](/zh/guide/extend/plugin-reference#built-in-services)。

### 模型访问

通过 `LLM` service 发起旁问，获取模型回答而不新增对话轮次：

```text
from zettcode.plugin_api import LLM, ModelAccess

access = ctx.service(LLM, ModelAccess)
for model in access.models:
    ...
answer = await access.ask("Summarise the failing test", origin="journal")
```

旁问不进入对话历史，恢复会话时也不会还原。完整签名为 `ask(question, *, origin="plugin", cache="read", timeout=None)`。在前端绑定对话前调用 `LLM.ask` 会抛 `RuntimeError`，因此不能在 `activate` 中调用。`ModelAccess` 使用当前运行的模型，不会改变用户选中的模型。

## Hook 组与界面生命周期

`Plugin` 组合了 agent 生命周期 hook（setup、run、turn、model、tool、compaction、外部事件）；`TuiPlugin` 在此基础上增加终端标题行/状态行片段与窗口/轮次通知。只需覆盖需要的阶段。

### 窗口焦点与轮次通知

终端启动时请求焦点事件（`DECSET 1004`），并提供焦点与轮次边界回调：

```python
from zettcode.plugin_api import PluginContext, TuiPlugin


class Away(TuiPlugin):
    name = "away"

    def activate(self, ctx: PluginContext) -> None:
        if ctx.tui is None:
            return
        ctx.tui.register_focus_handler(self.focused)
        ctx.tui.register_turn_start_handler(self.started)
        ctx.tui.register_turn_end_handler(self.ended)

    def focused(self, focused: bool) -> None:
        """The terminal window gained (``True``) or lost (``False``) focus."""

    def started(self) -> None:
        """A turn of the conversation is starting, before its request goes out."""

    def ended(self, completed: bool) -> None:
        """A turn of the conversation ended; ``completed`` is false for a stopped or failed one."""
```

这些回调仅用于观察，且在刚结束的请求内部运行，此时 shell 尚未空闲。凡是会开启新轮次的操作（如 `host.prompt(...)` 或 `INBOX.deliver(..., mode="followup")`）都必须异步调度，不要在回调里同步执行。

**轮次**指用户发出的请求或另一会话发来的请求。执行命令本身不是轮次（通过 `host.prompt` 发起的除外）；旁问和恢复的请求也不算轮次。不支持 `DECSET 1004` 的终端不会调用焦点回调，其余行为不变。

### 标题行与状态行片段

在 `TuiPlugin` 上覆盖 `render_header_left`、`render_header_right`、`render_status_left` 或 `render_status_right`：

```python
from zettcode.plugin_api import ShellContext, TuiPlugin


class WorkspaceLabel(TuiPlugin):
    """Replace the header's right segment with a model/workspace label."""

    name = "workspace-label"

    def render_header_right(self, context: ShellContext) -> str:
        return f"{context.model.name} · {context.session.workspace.name}"
```

可返回 `str`、`TextLine`、`Row`、`None`（不绘制），或 `(value, True)` 整边接管而无需依赖内置片段名。`Row` 由具名片段（`row.add(name, summary, text)`）与可选固定前后缀 `lead`/`trail` 组成，可在 `/statusline` 中单独开关。无样式的 span 继承行弱化样式。注册已有名称会原地替换，新名称则追加。

尚未配置模型时，`context.model.name` 和 `context.model.efforts` 为空，`context.model.config` 为 `None`，请做好空值判断。

## 默认关闭、CLI 参数与配置

### 默认关闭

覆盖 `default_enabled()` 返回 `False`，使插件保持关闭直到用户在 `[plugins] enable` 中显式开启：

```python
class Quiet(TuiPlugin):
    name = "quiet"

    @classmethod
    def default_enabled(cls) -> bool:
        return False
```

```toml
[plugins]
enable = ["quiet"]
```

此类插件在 `/plugins` 和 `zettcode plugin list` 中显示为 **off**，并注明 `off by default; [plugins] enable turns it on`。在 `/plugins` 中开启或运行 `zettcode plugin enable quiet` 会写入 `[plugins] enable`。若插件仅因被其他插件依赖而加载，`/plugins` 可能需要切换两次并提示第二次写入的行。

### 命令行参数

覆盖 `cli_arguments()` 声明全局启动参数：

```text
CliOption(flags=("--journal-limit",), dest="limit", help="...", default="3", metavar="N")
```

解析结果通过 `PLUGIN_CLI` service 按 entry-point origin 分组读取：

```text
limit = ctx.service(PLUGIN_CLI, dict).get("journal", {}).get("limit", "3")
```

要点：

- 参数为全局参数，写在子命令之前：`zettcode --journal-limit 5 resume ID`。`zettcode daemon spawn` 同样接受这些参数，并以 JSON 传给子进程。
- 所有值与默认值必须 JSON 安全（`str`、数字、`bool`、`list`、`dict` 或 `None`）。冲突参数或非 JSON 默认值会被跳过并给出提示。
- 仅 **entry-point** 插件支持 `cli_arguments()`（单文件 `.py` 插件不支持）。声明缓存在 `~/.zettcode/plugin-cli.json`，过期时在后台线程刷新（`prompt`、`doctor`、`--dry-run`、`daemon spawn` 以及 `~/.zettcode/.ztrc` 引用插件参数时同步刷新）。请保持插件模块导入轻量。
- `zettcode --help` 会跳过发现过程，不列出插件参数；`zettcode daemon spawn --help` 会列出。`.ztrc` 仅作用于交互启动，不作用于 `daemon spawn`。

### 插件配置

在 `activate` 中声明 `[plugins.<name>]` 的键名与默认值（`<name>` 是 `Plugin.name`，不是 entry-point origin）：

```python
def activate(self, ctx: PluginContext) -> None:
    given = ctx.settings.declare(after_seconds=180, quiet=False)
    self.after_seconds = int(given["after_seconds"])
    self.quiet = bool(given["quiet"])
```

```toml
[plugins.recap]
after_seconds = 240
quiet = true
```

用户配置覆盖默认值；类型不匹配会导致激活失败并指出表名与键名。读取未声明的键会报错。`declare` 可多次调用。未安装插件的配置表会被安全忽略。`/plugins` 与 `zettcode plugin disable` 会保留现有 `[plugins.<name>]` 表，仅在需要时于文件末尾追加 `[plugins]` 表头（内联表、点号键等非常规写法会保持原样并给出提示）。

## 编写命令 {#writing-a-command}

根据场景选择 `ctx.commands`（跨终端、服务端和编辑器通用）或 `ctx.tui`（终端专属，支持组件与完整 `CommandHost`）：

| | `ctx.commands` | `ctx.tui` |
| --- | --- | --- |
| 处理函数上下文 | `PlainCommandContext` | `CommandContext` |
| 返回类型 | `TextCommandResult` 或 `TurnCommandResult` | `CommandResult` |
| 无界面运行 | 支持 | 不支持 |
| 处理函数 | 同步或异步 | 异步 |
| 名称格式 | 必须带 `/` | `/` 可选 |
| 宿主 API | `PlainCommandHost \| None`（`compact`、`title`、`export`、`locked`、`session_id`、`workspace`、`hub`） | 完整 `CommandHost` |
| 自定义页面/组件 | 不支持 | `CommandResult.widget` |

在 plain 命令中务必检查 `context.host` 是否为 `None`（终端适配器传入 `None`，服务端传入真实 `PlainCommandHost`）。

在终端命令中，`CommandContext` 提供 `argument`、`draft`（可用时为原始输入）、`ui`（`markdown`、`notice`、`error`、`notify`）以及 `require_host()` 返回的 `CommandHost`（含 `client`、`native_session_visible`、`agent`、`transcript`、`commands`、`prompt`、`close_page`、`request_layout`、`wait_for_frame`、`offer`、`quit`、`select_session`、`resume_session`、`fork_session`、`run_operation`、`draft`、`set_draft`、`rename_session`、`run_continue`、`run_side_question`、`change_model`、`select_model`、`change_effort`、`change_permission`）。当终端可能处于前台外部 harness 会话时，发起原生后台任务或绘制原生结果前请先检查 `host.native_session_visible`。`run_operation(label, operation)` 用于独占执行同步或异步回调并关闭当前面板（忙碌时保留面板且不排队）。

### 耗时命令与旁问

需要等待模型或网络的前台命令可返回 `CommandResult(intro=..., run=...)`，让 shell 在固定行显示进度。按 `Ctrl+C`、`Esc`、发送新消息或在空输入框按 `Enter` 都可以中断。后台命令只显示短暂的状态提示；没有主轮次或旁问优先处理时，按 `Ctrl+C` 可停止后台命令。

```python
from zettcode.plugin_api import (
    HOST_LINK,
    CommandContext,
    CommandResult,
    HostLink,
    PluginContext,
    TuiPlugin,
)


class Recap(TuiPlugin):
    name = "recap"

    def activate(self, ctx: PluginContext) -> None:
        # The shell does not exist yet; this is how a command reaches it when it runs.
        self.link = ctx.find(HOST_LINK, HostLink)
        if ctx.tui is not None:
            ctx.tui.register_command("recap", "summarise this session", self.recap)

    async def recap(self, context: CommandContext) -> CommandResult:
        return CommandResult(intro="Recap \u2026 writing", run=self.really_recap())

    async def really_recap(self) -> CommandResult:
        if self.link is None or self.link.host is None:
            raise ValueError("The shell is not ready yet")
        host = self.link.host
        answer = await host.client.session.ask("Recap where this session is, briefly.", cache="read", origin="recap")
        return CommandResult(message=f"> {answer}")
```

调用 `session.ask(...)` 时传入非读者的 `origin`（如 `"recap"`），可避免该问答在会话恢复时重新显示；默认的 `origin="reader"` 允许重开会话时回放已保存的问答，但不会实时显示。终端的 `/btw` 走独立的旁路，不保存问答。插件命令排在最后，且无法覆盖内置[命令](/zh/guide/terminal/commands)。

### 给 `/help` 补充用法 {#adding-usage-notes-to-help}

`/help` 自动列出所有命令的名称与简介。如需在终端插件中附加示例或详细用法，声明 `deps = ("help",)` 并在 `activate` 中调用 `add_help`：

```python
from zettcode.plugin_api import PluginContext, TuiPlugin, add_help


class RecapHelp(TuiPlugin):
    name = "recap-help"
    deps = ("help",)

    def activate(self, ctx: PluginContext) -> None:
        add_help(ctx, "/recap", "运行 `/recap` 获取简短摘要，不会给会话增加一轮对话。")
```

同时支持无界面环境的插件不要声明硬依赖：改用 `ctx.find(HELP, HelpService)`，仅在 `ctx.tui` 与服务都存在时调用 `service.add(ctx, "/recap", text)`（`find` 只能看到已激活插件提供的服务）。仅在 `activate` 中登记说明；加载失败插件或不存在命令的说明会被忽略，且不会影响命令补全。

### 返回文档视图

注册在 `ctx.commands` 上的 plain 命令可通过 `TextCommandResult(markdown=...)` 打开独立文档视图（终端 Markdown 页面、VS Code 预览窗格，或服务端 `POST /commands/{name}` 的 `markdown` 字段）：

```python
from zettcode.plugin_api import PlainCommandContext, TextCommandResult


def notes(context: PlainCommandContext) -> TextCommandResult:
    """Answer with a document, which the front end shows in a view of its own."""
    return TextCommandResult(markdown="# Notes\n\n- the build is green\n- two things to read")
```

使用 `ctx.commands.register("/notes", "show the notes", notes)` 注册。

### 在终端命令中报告进度

使用 `context.ui` 方法（`notice`、`error`、`markdown`、`notify`）向对话输出进度，不要使用 `print()`：

```python
async def greet(self, context: CommandContext) -> CommandResult:
    if not context.argument:
        context.ui.error("Usage: /greet <name>")
        return CommandResult()
    context.ui.notice("Preparing a greeting…")
    return CommandResult(message=f"## Hello\n\nWelcome, {context.argument}.")
```

UI 提示与错误只显示在对话中，不会发送给模型。

### 发起一轮对话

在终端命令中调用 `await context.require_host().prompt(text)` 发起完整对话轮次（文本为空、会话被锁定或已有请求运行时返回 `False`）：

```python
async def review(self, context: CommandContext) -> CommandResult:
    if not context.argument:
        context.ui.error("Usage: /review <what to look at>")
        return CommandResult()
    await context.require_host().prompt(f"Review this change, then list what you would alter. {context.argument}")
    return CommandResult()
```

- 传入 `shown="/review"` 可在对话中显示短标签，同时把完整提示词发给模型（`/code-review` 即采用此方式）。
- 通过 `cache="read"`（复用热前缀但不扩展缓存）或 `cache="off"` 控制提示词缓存；普通对话保持默认 `"read_write"`。plain 命令通过 `TurnCommandResult(prompt=..., cache="read")` 表达相同语义。
- plain 命令若处理函数同步、无副作用且返回 `TurnCommandResult`，可设置 `when_busy="prompt"` 以启用终端的 **Follow up / Steer** 选择器（服务端客户端视为 `"queue"`）。

### 提示首个参数

注册命令时提供 `subcommands`，输入命令和空格后补全菜单即提示候选词：

```text
ctx.tui.register_command("deploy", "ship a build", self.deploy, subcommands=["staging", "prod"])
```

可用 `Subcommand("prod", "the live site")` 附带说明，或传入回调函数动态生成。候选词仅作补全提示，处理函数仍会收到用户输入的完整 `context.argument`。

### 请求运行期间 {#while-a-request-is-running}

请求运行期间默认拒绝新命令，可通过 `when_busy` 修改策略：

```text
ctx.tui.register_command("status", "show the build status", self.status, when_busy="now")
```

| `when_busy` | 请求运行期间的行为 |
| --- | --- |
| `"refuse"`（默认） | 返回忙碌并拒绝 |
| `"queue"` | 暂存，待当前请求结束后立即执行（例如 `/compact`） |
| `"now"` | 立即并发执行，不占用忙状态 |
| `"prompt"`（仅 plain 命令） | 终端弹出 Follow up / Steer 选择器；服务端客户端视为 `"queue"` |

终端命令还可传入纯同步函数 `(trimmed_arg) -> policy`，仅在忙碌时求值。仅对只读操作或惰性读取的设置使用 `"now"`；会修改对话或会话状态的命令不可并发执行。

## 添加 `@` 资源

注册 `MentionProvider` 以提供自定义 `@` 补全与提示词展开：

```text
from zettcode.plugin_api import Mention, MentionProvider, Plugin, PluginContext


class Tickets(MentionProvider):
    kind = "ticket"                 # unique across the application

    def candidates(self, query: str) -> list[Mention]:
        return [Mention("@ABC-123", self.kind, "ABC-123", "the open ticket")]

    def expand(self, name: str) -> str | None:
        return f"Ticket {name}" if name.startswith("ABC-") else None


class TicketsPlugin(Plugin[PluginContext]):
    name = "ticket-resources"

    def activate(self, ctx: PluginContext) -> None:
        ctx.agent.register_mention(Tickets())
```

可覆盖 `rename(name)` 替换模型看到的 `@name` 文本。`precedence` 越小优先级越高，名称冲突时由先匹配者负责补全、展开和改名。

## 在 provider 上提供模型 {#providers}

无需修改 `config.toml`，直接将自定义主机的模型注册到 `/model`：

```python
from zettcode.plugin_api import Plugin, PluginContext
from zettcode.plugin_api import ProvidedModel, Provider


class Acme(Plugin[PluginContext]):
    name = "acme"

    def activate(self, ctx: PluginContext) -> None:
        ctx.agent.register_provider(
            Provider(
                "acme",  # unique across the application
                "Acme AI",  # what a list shows for the host
                api="chat",  # chat | responses | anthropic
                base_url="https://api.acme.example/v1",
                token_env="ACME_API_KEY",  # the runtime reads the token from it
                models=(
                    ProvidedModel("acme-large", display_model="Acme Large", context_window=200_000),
                    ProvidedModel("acme-small", context_window=64_000),
                ),
                note="model ids scale by the suffix",  # a lower-case phrase, no leading article or full stop
            )
        )
```

`ProvidedModel` 可覆盖协议、地址、图片支持、上下文窗口、压缩比例、推理档位和温度。可用 `ctx.agent.register_model(...)` 或 `register_models(...)` 向已有 provider 追加模型。本地免鉴权服务可省略 `token_env`。插件模型出现在 `/model`（而非 `/config`），显示名冲突会导致插件加载失败。

### 从环境变量得到官方模型 {#official-models}

`zettcode-models`（`zettcode[models]`）基于此 API 在检测到 `OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY` 或 `ZAI_API_KEY`（兼容 `ZHIPUAI_API_KEY` / `ZHIPU_API_KEY`）时静态注册对应官方模型（`GPT-6.1 Sol`、`Claude Opus 5.5`、`DeepSeek V4.1 Flash`、`GLM-5.3`）。启动时不发网络请求；若 `config.toml` 未配置模型，则自动以首个提供的模型启动。可通过 `[plugins] disable = ["models"]` 关闭。已被用户配置占用的主机或显示名会被跳过，不会使插件失败。

## 配色 {#themes}

向 `/theme` 与 `[ui] theme = "..."` 注册配色方案：

```text
from pathlib import Path

from zettcode.plugin_api import PluginContext, TuiPlugin


class Palettes(TuiPlugin):
    name = "acme-palettes"

    def activate(self, ctx: PluginContext) -> None:
        # A theme file shipped inside your package: same format as ~/.zettcode/themes/<name>.toml.
        ctx.tui.register_theme("acme", Path(__file__).parent / "acme.toml")
```

名称须为单个词（`[A-Za-z0-9._-]+`），`dark` 与 `light` 为保留名。与内置或先加载插件重名会报错；用户放在 `~/.zettcode/themes/` 下的同名文件优先于插件配色。

## 宠物 {#pets}

向 `/pet` 与 `[ui] pet = "..."` 注册像素宠物（两行像素合成一行终端单元格，因此帧行数必须为偶数且每帧尺寸一致；`.` 表示透明）：

```text
from zettcode.plugin_api import Pet
from zettcode.plugin_api import PluginContext, TuiPlugin

PALETTE = {"G": "#84b795", "D": "#263d34", "H": "#e4b47c"}
ASLEEP = ("..GGGG..", ".GGGGGG.", "GGGGGGGG", "GDDGGDDG", "GGGHHGGG", ".GGGGGG.")
AWAKE = ("..GGGG..", ".GGGGGG.", "GGGGGGGG", "GGDGGDGG", "GGGHHGGG", ".GGGGGG.")


class Blobs(TuiPlugin):
    name = "acme-blobs"

    def activate(self, ctx: PluginContext) -> None:
        # The moods are "idle" (required: it is the pet asleep), "working" (while a request runs) and "glad"
        # (when it is patted); a pet that lacks the others stays as it is. A mood with several frames cycles.
        pet = Pet("blob", PALETTE, {"idle": (ASLEEP,), "working": (AWAKE, ASLEEP), "glad": (AWAKE,)})
        ctx.tui.register_pet("blob", pet, description="a quiet green blob")
```

也可传入按需构建的函数。名称规则与冲突行为与配色相同。

## 渲染器（Presenter） {#presenters}

对话中的每一行由 `Presenter` 责任链渲染。内置 presenter 最先以 `priority = 0` 注册，因此插件 presenter 在同优先级下默认胜出：

```text
from zettcode.plugin_api import EntryKind
from zettcode.plugin_api import Presenter
from zettcode.plugin_api import PluginContext, TuiPlugin
from zettcode.plugin_api import Span, Style, TextLine


class QuietNotice(Presenter):
    def handle(self, entry, next):
        return self if entry.kind is EntryKind.NOTICE else next(entry)

    def lines(self, entry, width, theme, frame):
        return self.text_lines(entry.text, width, Style(foreground=theme.muted))


class QuietNotices(TuiPlugin):
    name = "quiet-notices"

    def activate(self, ctx: PluginContext) -> None:
        ctx.tui.register_presenter(QuietNotice())
```

- 在 `handle(entry, next)` 中返回 `self` 认领该条目，或调用 `next(entry)` 向下传递。兜底 presenter 应使用 `priority = -1`。
- 内置工具 presenter 按 `entry.tool` 认领（如 `read`/`read_file`、`glob`/`grep`），`ToolPresenter` 兜底；可单独替换某一工具而不影响其他工具。
- `lines(entry, width, theme, frame)` 须遵守 `width` 预算；无动画 presenter 对所有 `frame` 应返回一致输出。可折叠的工具与思考条目单击任意非空行即可折叠，拖动仍可选中文本。

## 工具

在 `on_tool` hook 中为每次请求注册 `zett-agent` 工具：

```python
from zett_agent.tools import tool
from zettcode.plugin_api import Plugin, PluginContext


@tool
async def word_count(text: str) -> str:
    """Count words in a string.

    Guidelines:
        - Use it when the reader asks for a word count.
    """
    return str(len(text.split()))


class Counter(Plugin[PluginContext]):
    name = "word-count"

    async def on_tool(self, context) -> None:
        context.register_tool(word_count)
```

`on_tool` 注册的工具仅对当次请求生效，下次请求需再次注册。观察调用请用 `before_tool`，拦截或替换结果请用 `on_tool_call` 中间件。

## 完整扩展 {#extensions}

直接注册现成的 `zett_agent` `AgentExtension`：

```python
from zettcode.plugin_api import Plugin, PluginContext


class Audit(Plugin[PluginContext]):
    name = "audit"

    def activate(self, ctx: PluginContext) -> None:
        if ctx.config.workspace.name != "scratch":
            ctx.agent.register_extension(AuditExtension())  # a zett_agent AgentExtension
```

扩展按其声明的 `priority`（同优先级按插件加载顺序）执行，且 `name` 必须唯一（不可使用 `"plugins"`）。对于导入耗时或依赖所选模型的扩展，使用 `ctx.agent.register_extension_factory(name, build)` 延迟构建（`build` 可返回 `None`）。

## 依赖其他插件 {#deps}

在 `deps` 中声明依赖插件的 `name`，并通过 `ctx.inject` / `ctx.service` 共享对象：

```python
from dataclasses import dataclass
from zettcode.plugin_api import Plugin, PluginContext


@dataclass
class Stats:
    calls: int = 0


class StatsProvider(Plugin[PluginContext]):
    name = "stats-provider"

    def activate(self, ctx: PluginContext) -> None:
        ctx.inject("stats", Stats())


class Statistics(Plugin[PluginContext]):
    name = "statistics"
    deps = ("stats-provider",)  # the provider's `name`, not its distribution

    def activate(self, ctx: PluginContext) -> None:
        stats = ctx.service("stats", Stats)
        stats.calls += 1
```

依赖缺失、被禁用、加载失败或成环时，依赖方插件也会被拒绝。读取内置页面 service 优先使用类型化读取方法：`ctx.agent.session_store_service()`、`ctx.agent.usage_ledger_service()`、`ctx.agent.context_report_service()` 和 `ctx.agent.context_page_service()`。

## 后台触发器 {#triggers}

注册 `Trigger` 在会话打开期间监听定时器、文件或 socket，并通过 `INBOX` 将事件投递到会话队列：

```python
import asyncio
from zettcode.plugin_api import INBOX, Inbox, Plugin, PluginContext, Trigger, TriggerEvent, TriggerScope


class EveryMinute(Trigger):
    name = "every-minute"  # a lowercase letter or digit first, then lowercase letters/digits/._-, 1-64; it names the lock file
    scope = TriggerScope.MACHINE  # one on the whole machine

    async def run(self, fire):
        while True:
            await asyncio.sleep(60)
            await fire({"reason": "tick"})


class Heartbeat(Plugin[PluginContext]):
    name = "heartbeat"

    def activate(self, ctx: PluginContext) -> None:
        # Mypy rejects an abstract class as a `type[_T]`; the runtime lookup is a plain isinstance.
        queued = ctx.find(INBOX, Inbox)  # type: ignore[type-abstract]
        self._inbox = queued
        ctx.agent.register_trigger(EveryMinute(), self.on_tick)

    async def on_tick(self, event: TriggerEvent) -> None:
        if self._inbox is not None:
            self._inbox.deliver(f"tick: {event.payload['reason']}", mode="followup", origin="trigger")
```

- `TriggerScope.PROCESS`（默认）：每个进程运行一份。
- `TriggerScope.MACHINE`：整机仅运行一份，通过 `~/.zettcode/triggers/<name>.lock` 持锁；持锁窗口退出或崩溃后，其余窗口数秒内接管。
- 投递后台事件建议使用 `mode="followup"`，不打断正在进行的请求。
- 长生命周期连接或后台任务在 `async def aclose(self)` 中释放（关闭时按激活逆序调用）。

## 注册外部 harness

外部 harness 负责执行整个对话轮次（而非仅提供模型接口）。依赖 `zettcode-harness` 并发布 `HarnessRegistration` entry point：

```toml
[project.entry-points."zettcode.harnesses"]
example = "example_adapter.catalog:registration"
```

将 `registration` 设为 `HarnessRegistration(descriptor, factory)`：

- `HarnessDescriptor.id` 必须与 entry-point 名称一致，声明标题、`Capabilities` 以及可选的 `HarnessModel(id, label)` 列表（模型 ID 不能含空白或冒号）。
- 前台可选模型需要同时声明 `resume` 与 `select_model` 能力（`select_model` 指打开会话时指定模型，而非会话中切换）。
- 只声明适配器确实兑现的能力：daemon 相关包括 `operator_approval`、`user_questions`、`daemon_read_only`、`daemon_workspace_write`、`daemon_plan`、`daemon_messaging` 与推理强度能力；前台相关包括 `foreground_approval`、`foreground_interrupt`、`foreground_preview`、`foreground_workspace_write`、`foreground_plan` 与 `foreground_broker`。`foreground_resume_tools` 默认为真；若恢复后的厂商会话不能重新注册宿主工具，应设为假。
- catalog 模块不得导入厂商 SDK；将导入放在 `factory` 中，并返回 ID、标题和能力与 descriptor 一致的 `Harness`。无效或重复的注册会被 SDK 忽略。

## 子会话与渲染别名

### 子会话状态交接

在 `Client.spawn_daemon` 跨进程传递不含秘密的后端描述，或为进程内子 agent 定制 extension：

```python
from typing import Any
from zettcode.plugin_api import ChildSession, Plugin, PluginContext


class Backend(Plugin[PluginContext]):
    name = "backend"

    def export_child(self, child: ChildSession) -> dict[str, Any] | None:
        return {"host": self.host}  # 只交 JSON，不交密码和连接对象

    def restore_child(self, state: dict[str, Any]) -> None:
        self.host = state["host"]  # 在 activate() 之前调用，激活时不要覆盖它

    def child_extensions(self, child: ChildSession) -> tuple:
        if child.profile == "reasoning":
            return ()
        return (self.make_extension(child.profile),)  # 每个子会话一个新 extension
```

- `ChildSession.kind` 为 `"daemon"` 或 `"subagent"`；`profile` 为子 agent 的 profile 名称（daemon 为 `None`）。
- 进程内子会话对**每种 profile** 调用 `child_extensions`（不走 `export_child`/`restore_child`）；只读或无工具边界由插件自行保证。返回的 extension 按名替换默认或共享 extension，重复名称会被拒绝。
- `Client.spawn_daemon` 按 `Plugin.name` 导出状态（上限 16 KiB 的 JSON 安全非秘密数据），并在子进程 `activate()` 前恢复。若继承插件缺失、被禁用或激活失败，daemon 启动直接抛 `PluginActivationError`（SDK 表面为 `ConfigurationError`），不会静默丢失后端。

### 工具渲染别名

复用内置工具的对话渲染方式，同时保持执行身份与持久化身份不变：

```python
from zettcode.plugin_api import Presenter, ToolRenderingAlias


class RemoteNames(Presenter):
    def tool_rendering_alias(self, name: str) -> ToolRenderingAlias | None:
        if name == "myremote__read":
            return ToolRenderingAlias("read", "remote/")
        return None

    def handle(self, entry, next):
        return next(entry)  # 不抢画法，交给正常的 presenter 链

    def lines(self, entry, width, theme, frame):
        return []  # handle() 不认领，所以不会调用这里
```

在 `ctx.tui` 存在时通过 `ctx.tui.register_presenter(RemoteNames())` 注册。`myremote__read` 会复用 `read` 的高亮、行数、折叠与预览，并在标题前加上 `remote/`；实际执行的工具名、tool-call ID 与会话记录仍保持 `myremote__read`。未知名称返回 `None`，系统不会根据 MCP 后缀自动猜测别名。

## 下一步

- [插件 API 参考](/zh/guide/extend/plugin-reference)：精确的类、hook、方法与契约速查表。
- [插件快速上手](/zh/guide/extend/plugin-quickstart)：最小示例、测试与排错。
- [主题与界面](/zh/guide/config/themes-and-ui)：内置配色、宠物与状态行机制。

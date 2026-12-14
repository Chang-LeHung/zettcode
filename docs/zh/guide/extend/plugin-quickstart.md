# 插件快速上手

10 分钟编写、测试并安装一个 ZettCode 插件。安装或开关现有插件请见[插件](/zh/guide/extend/plugins)。

## 加载器查找什么

插件可以是声明了 entry point 的 Python 发行包，也可以是放在 `~/.zettcode/plugins` 下的单个 `.py` 文件：

```toml
[project.entry-points."zettcode.plugin"]
journal = "my_package.plugin:Journal"
```

- **Origin**（左侧 `journal`）：供 `[plugins] disable`、`/plugins` 与 `PLUGIN_CLI` 参数分组匹配。
- **身份**（`Plugin.name`，默认等于 entry-point 名称）：供 `[plugins.<name>]` 配置表与 `deps` 使用。包改名时区分 origin 与 `name` 尤为重要。
- **目标**（右侧 `my_package.plugin:Journal`）：`Plugin` 子类（推荐）、无参工厂函数或实例。

插件运行时仅需依赖 `zettcode-plugin-api`。若类型标注导入了 SDK 类型（`zettcode.sdk.Client`、`zettcode.sdk.types.ModelInfo`，以及两边皆有的 `Usage`），在 lint/CI 环境安装 `zettcode-plugin-api[types]>=0.4,<0.5` 即可让 mypy 解析，不改变运行时依赖。`Theme` 来自随 `zettcode-plugin-api` 一同安装的 `zettcode.tui`。

## 最小插件

```python
from zettcode.plugin_api import CommandContext, CommandResult
from zettcode.plugin_api import PluginContext, TuiPlugin


class Greeter(TuiPlugin):
    name = "greeter"
    description = "say hello"

    def activate(self, ctx: PluginContext) -> None:
        if ctx.tui is None:
            return
        ctx.tui.register_command("greet", "say hello", self.greet)

    async def greet(self, context: CommandContext) -> CommandResult:
        return CommandResult(notification=f"hello {context.argument}")
```

配置上述 entry point、安装包并重启 ZettCode。运行 `/greet Ada` 会弹出 `hello Ada` 提示。插件命令不能覆盖 `/model`、`/resume` 等内置命令。

## 加载生命周期

加载器在启动时按顺序执行一次：

1. 发现已安装的 entry point 与 `~/.zettcode/plugins` 中的单文件插件。
2. 实例化每个插件类。保持 `__init__` 轻量，不要读取工作区或调用模型。
3. 创建 `PluginContext` 并调用同步的 `activate(ctx)`。仅注册贡献项，不要 `await` 或启动后台任务，确保 shell 或 agent 构建前所有注册就绪。
4. 校验命令、extension、service、配色、宠物、trigger 和 provider 名称的唯一性。
5. 合并贡献项。`Plugin` 的 hook 运行在共享的宿主 extension 中；通过 `register_extension()` 注册的完整 extension 与其并列运行。
6. 退出时按激活逆序对每个插件调用一次 `await plugin.aclose()`。

加载器会隔离单插件错误：导入或激活失败的插件报告为 `plugin: …`，不影响程序其余部分。依赖与排序见[依赖其他插件](/zh/guide/extend/plugin-guides#deps)。

插件在所有进程中都会收到同一个 `PluginContext`；无界面进程（脚本、服务端、daemon）中 `ctx.tui` 为 `None`。将可移植逻辑写在 `ctx.agent`、`ctx.commands` 和 service 上，并用下面一行保护终端专属注册：

```text
if ctx.tui is None:
    return
```

加载器不会按前端过滤插件；缺少此判断会导致无界面激活失败并丢弃该插件的全部注册。

## 等待行提示

在 `Plugin` 或 `TuiPlugin` 上声明 `tips` 属性，可在模型请求期间于等待行下方轮换显示简短提示：

```python
from zettcode.plugin_api import Plugin, PluginContext


class HelpfulTips(Plugin[PluginContext]):
    name = "helpful-tips"
    tips: tuple[str, ...] = ("应用改动前，可以先让 agent 解释它。",)
```

使用规则：

- 默认值为 `()`。提供由非空、单行、首尾无空白字符串组成的元组（单条提示须保留末尾逗号）。
- 建议每条为一个不超过 110 字符的短句（写作建议，非运行时限制）。
- 加载器在 `activate` 结束后校验并保存快照。若功能关闭，请在 `activate` 中设置 `self.tips = ()`。嵌套组须通过已加载的父插件贡献提示。
- 非法值会导致该插件加载失败（若为必选插件则可能阻止启动）。
- 仅成功加载的插件贡献提示；重复项按激活顺序去重，启动时打乱顺序，`[transcript] tips = false` 可隐藏。修改设置后需重启刷新。提示仅用于显示，不会发给模型。

## 完整示例

该插件注册跨前端 `/journal` 命令、声明 `[plugins.journal]` 配置项与 `--journal-limit` 启动参数，并读取 `PLUGIN_CLI` service。保存为 `plugin.py`，添加[加载器查找什么](#加载器查找什么)中的 entry point，安装并重启：

```python
from zettcode.plugin_api import (
    PLUGIN_CLI,
    CliOption,
    PlainCommandContext,
    Plugin,
    PluginContext,
    TextCommandResult,
)


class Journal(Plugin[PluginContext]):
    name = "journal"
    description = "Keep a short, local journal of what this session is doing"

    @classmethod
    def cli_arguments(cls) -> tuple[CliOption, ...]:
        """Read before activation; values arrive in the PLUGIN_CLI service."""
        return (
            CliOption(
                ("--journal-limit",),
                "limit",
                help="how many recent entries to show",
                default="3",
                metavar="N",
            ),
        )

    def activate(self, ctx: PluginContext) -> None:
        given = ctx.settings.declare(prefix="session")
        cli = ctx.service(PLUGIN_CLI, dict).get("journal", {})
        self.prefix = str(given["prefix"])
        self.limit = int(cli.get("limit", "3"))
        ctx.commands.register("/journal", "show recent journal entries", self.show)

    async def show(self, context: PlainCommandContext) -> TextCommandResult:
        if not context.argument:
            return TextCommandResult(message=f"{self.prefix}: nothing chosen")
        return TextCommandResult(message=f"## {self.prefix}\n\nLast {self.limit} entries about: {context.argument}")
```

运行 `zettcode --journal-limit 5` 并在输入框执行 `/journal tests`。该参数同样适用于 `zettcode daemon spawn --journal-limit 5`。

## 测试插件

像普通 Python 代码一样测试插件：直接构造上下文并调用 `activate`，无需启动终端：

```python
from zettcode.app.plugins.loader import terminal_context
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.plugin_api import PLUGIN_CLI


def activate_for_test(tmp_path):
    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="example", token="test"),),
    )
    ctx = terminal_context(config, {PLUGIN_CLI: {"journal": {"limit": "5"}}}, name="journal")
    Journal().activate(ctx)
    return ctx
```

- 无界面插件只需 `PluginContext(config, services)` 与 `ctx.commands`（仅依赖 `zettcode-plugin-api`）。
- 终端插件测试使用 `terminal_context`，需要安装完整程序（`zettcode.app`）。
- 直接构造 `PlainCommandContext(argument="...")` 或 `CommandContext(argument="...", ui=...)` 调用命令处理函数。
- 始终在临时目录（`tmp_path`）中测试，禁止写入 `~/.zettcode` 或代码仓库目录。

## 排错 {#when-something-goes-wrong}

插件错误会被隔离，不会导致主程序崩溃：

| 失败类型 | 行为 |
| --- | --- |
| 导入错误、`activate` 异常、身份重复或名称冲突（被其他插件占用的命令、配色、宠物、provider、mention、extension、trigger、service） | 整个插件被拒绝，所有注册项全部丢弃；`origin: why` 记录在对话与 `Plugins.failures` 中。 |
| 依赖缺失、被禁用、失败或成环 | 依赖方插件一并被拒绝，并提示 `needs plugin 'x' …`。 |
| 命令抛出 `ValueError` 或 `ZettCodeError` | shell 直接将该异常信息显示为命令错误。 |
| 命令抛出其他异常 | 显示一行 `/<name>: <reason>`，并将 traceback 写入日志。 |
| focus / turn-start / turn-end 处理函数抛异常 | 报告一次 `a plugin hook failed: …`，后续事件仍会调用。agent 侧 hook（`before_turn`、`on_tool` 等）抛异常会向上传播并使请求失败。 |
| trigger 抛异常 | trigger 标记为失败且不再重启；handler 抛异常仅丢弃该次事件。 |
| presenter 绘制时抛异常 | 不做隔离——请确保每帧返回一致的行且不要抛异常。 |

排查要点：

- 失败的插件不提供任何 service（`ctx.find` 返回 `None`，`ctx.service` 抛出 `LookupError`）。
- 在对话的 `plugin: …` 提示、`/plugins` 面板或 SDK 客户端的 `client.plugins.failures` 查看失败原因（`zettcode plugin list` 只显示安装与开关状态）。
- 结构化日志为 `~/.zettcode/log/` 下的 JSON Lines 文件（默认 `terminal.jsonl`），设置 `ZETTCODE_LOG_LEVEL=debug` 可输出更详细日志。
- 在 `Plugins.taken` 查看被先加载插件抢占的名称。
- 与 shell 自有命令（`/config`、`/theme`、`/pet`、`/statusline`）或 agent 命令（`/new`、`/compact`、`/export`）重名会被静默丢弃且不报错，安装后请检查 `/help`。与其他插件（含内置插件 `/model`、`/resume`）重名则加载失败并报 `command … is already registered by another plugin`。

## 下一步

- [插件开发指南](/zh/guide/extend/plugin-guides)：按功能深入了解命令、hook、provider、配色、宠物、渲染器、工具、触发器与外部 harness。
- [插件 API 参考](/zh/guide/extend/plugin-reference)：类、hook、方法与契约速查表。
- [插件](/zh/guide/extend/plugins)：安装、开关与配置插件。

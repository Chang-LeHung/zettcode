# 插件

插件是用于扩展 ZettCode 的 Python 包（或单个 `.py` 文件），可添加命令、工具、界面行、模型提供商、配色、宠物或后台触发器。安装即生效，无需编辑注册表。

## 安装插件

```sh
zettcode plugin install owner/repo                 # GitHub 仓库（可选 tag、分支或 commit）
zettcode plugin install /path/to/greeter           # 本地项目、wheel 或 sdist
zettcode plugin install ./greeter.py               # 单个 Python 文件
```

- **Python 包**会安装到运行 `zettcode` 的 Python 环境中，重启后生效。手动安装等价于 `uv tool install --force --with /path/to/greeter zettcode`，或在 ZettCode 所在环境执行 `pip install /path/to/greeter`。
- **单个 `.py` 文件**会被复制到 `~/.zettcode/plugins`，每次启动自动加载其中定义的全部 `Plugin` 子类。单文件插件须为独立模块且不能使用相对导入；内容不同时需加 `--force` 覆盖。

通过 CLI 查看或卸载插件：

```sh
zettcode plugin list            # 查看 origin、位置与开关状态
zettcode plugin list --json     # JSON 格式输出
zettcode plugin uninstall <name>
```

`uninstall` 会拒绝卸载 `zettcode` 自身依赖的包；如需关闭其中的插件，请改用 `disable`。

::: warning 只安装可信插件
插件在 ZettCode 进程内直接执行 Python，对模型请求与本地文件拥有完整访问权限且不受沙箱隔离。安装前请先阅读源码。
:::

## 官方插件

使用 `zettcode[all]` 一次安装全部六个官方插件，或按需安装对应 extra：

| 包 | 功能 | Extra |
| --- | --- | --- |
| `zettcode-models` | 为环境中的每个厂商 key 注册当前官方模型（`OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`ZAI_API_KEY`） | `zettcode[models]` |
| `zettcode-recap` | `/recap`：离开后返回时生成当前会话的简短摘要 | `zettcode[recap]` |
| `zettcode-monitor` | `/monitor`：记录每次模型调用与回答，导出为不脱敏 HTML | `zettcode[monitor]` |
| `zettcode-code-agents` | 为[网关](/zh/guide/multi-agent/gateway)机器人提供 Gemini 后端（纯文本；Codex、Claude Code 与 AGY 已作为内置[外部引擎](/zh/guide/external-harnesses/)提供） | `zettcode[code-agents]` |
| `zettcode-ssh` | 终端 `/ssh` 面板：通过密钥/agent 或密码连接 SSH 主机，经单条长连接操作远端文件 | `zettcode[ssh]` |
| `zettcode-git-status` | 在 header 或状态行展示当前 git 分支与未提交的新增/删除行数 | `zettcode[git-status]` |

### `/monitor`

`/monitor` 打开独立面板，包含当前会话的两个开关——记录模型调用、保留图片数据——以及一行 **Export**，将已记录的调用导出为工作区中不脱敏的 HTML 文件。

![`/monitor` 面板：记录开关、图片开关，以及写出报告的那一行](/screens/monitor.svg)

使用 `←` / `→` 切换开关，`Enter` 保存并关闭（光标在 **Export** 行时先导出文件），`Esc` 放弃修改。尚无记录时导出会保持面板打开并说明原因。

### `/ssh`

`/ssh` 面板列出 `~/.ssh/config` 中的具体主机别名，也支持手动输入，连接需要 `full` 权限。密码在面板内输入并仅驻留内存，不落盘，也不会被子进程 daemon 继承。远端主机需要 Python 3.10+，无需安装 ZettCode。

### Git 分支与改动

`zettcode-git-status` 展示当前分支以及工作区未提交的新增/删除行数——包括已跟踪文件相对 `HEAD` 的改动和未跟踪
文本文件的新增行（最多读取 2000 个文件或 4 MiB，二进制文件跳过）——新增行与删除行分别使用主题的 addition 与
deletion 颜色。默认位于 header 左侧，可在 `config.toml` 中调整位置：

```toml
[plugins.git-status]
position = "header"      # "header" 或 "status"
side = "left"            # "left" 或 "right"
branch_width = 20        # 分支名最多占多少列，超出以省略号截断
icon = ""               # Nerd Font 的 git 分支图标；无 Nerd Font 可用 "⑂"，"" 表示不显示
refresh_seconds = 2.0    # 一次 git 读取的复用时长
timeout_seconds = 1.5    # 单次读取共享的总超时，也限定了绘制可能被阻塞的时长
show_diff = true         # false 只显示分支
```

每轮对话结束或终端重新获得焦点时会立即刷新读取结果。读取在绘制时同步执行，共用同一个
`timeout_seconds` 截止时间，因此慢仓库最多让一帧延迟这么久；如有需要可调低 `timeout_seconds`。不在 git
仓库中时不显示；detached `HEAD` 时用短提交哈希代替分支名。

## 启用与禁用插件

在终端运行 `/plugins` 打开插件面板：

- `←` / `→`（或点击开关）切换状态。
- `Enter` 保存修改，`Esc` 取消。
- 直接打字可按插件名、发行包名或描述过滤（例如 `search`、`html`）。过滤时序号保持不变；`Backspace` 删除字符，`Esc` 先清空搜索框再关闭面板。

![`/plugins` 页面：每个插件带序号，能关的排在前面、固定的排在后面，每行带开关、开关写入的配置键或发行包名字，以及它带来什么](/screens/plugins.svg)

可切换的插件排在前面；必选插件和受其他配置控制的插件排在后面，状态显示 `fixed`（加载失败时为 `failed`），列表下方显示原因。每行注明开关对应的写入位置：内置插件写入配置键（如 `rows.enabled`），已安装插件写入 `[plugins] disable`。

也可以在 CLI 或输入框中按 origin 切换：

```sh
zettcode plugin enable <name>
zettcode plugin disable <name>
```

或在输入框中运行 `/plugins disable <name>`。所有开关更改在**下次启动**时生效。

### 配置文件开关

```toml
[plugins]
enabled = true          # false 会关闭除必选核心插件外的全部插件
disable = ["recap"]     # 下次启动时不加载这些 origin
enable = ["quiet"]      # 启用声明为默认关闭的 origin
```

`disable` 与 `enable` 匹配插件的 **origin**（即 entry-point 名称，可能与包名或 `Plugin.name` 不同）。

- 拥有独立配置键的插件（如 `[mcp] enabled`、`[skills] enabled`）在 `/plugins` 中直接写入对应键；`[plugins] disable` 或 `enabled = false` 仍可将其屏蔽，重新启用时会清除覆盖项。
- 约二十个核心插件（编码工具、shell 权限、会话日志、用量、上下文、压缩，以及终端的 shell 行、回合行、渲染器和命令）为运行所必需，无法通过 `[plugins]` 关闭（其中 `subagents` 与 `self-compaction` 仍有各自配置项）。
- 仅用于终端的插件发布在 `zettcode.tui` entry-point 组下，无界面脚本与服务端不会加载它们。仅当插件导入终端模块时才使用 `zettcode.tui`。

## 在 `config.toml` 中配置插件

插件配置写在 `[plugins.<name>]` 表下，其中 `<name>` 是 `Plugin.name`（而非 origin）：

```toml
[plugins.recap]
after_seconds = 240
```

插件在激活时声明键名与默认值；类型不匹配会导致激活失败，并指明表名和键名。无需手写 `[plugins]` 表头，`/plugins` 会在你的配置表下方自动追加 `[plugins]` 而不改动原有内容。

## 插件可以扩展什么

- **模型提供商**：通过环境变量 token 在 `/model` 中提供自定义主机模型，无需修改 `config.toml`。详见[在 provider 上提供模型](/zh/guide/extend/plugin-guides#providers)。
- **环境变量官方模型**：`zettcode[models]` 为检测到的每个厂商 key 注册官方模型，未配置模型时自动选用。详见[从环境变量得到官方模型](/zh/guide/extend/plugin-guides#official-models)。
- **配色与宠物**：向 `/theme` 注册配色方案，向 `/pet` 注册像素宠物。详见[配色](/zh/guide/extend/plugin-guides#themes)与[宠物](/zh/guide/extend/plugin-guides#pets)。
- **命令、行、工具与触发器**：添加跨前端 `/commands`、终端面板、对话渲染器、请求工具和后台触发器。从[编写命令](/zh/guide/extend/plugin-guides#writing-a-command)开始。

## 排错 {#when-something-goes-wrong}

插件导入或激活失败时，ZettCode 会报告 `plugin: …` 并继续运行。名称冲突是最常见原因：与 shell 自有命令重名会被静默丢弃，与其他插件重名则导致后加载的插件失败。可通过 `/plugins` 与 `zettcode plugin list` 查看状态，完整失败对照表见[排错](/zh/guide/extend/plugin-quickstart#when-something-goes-wrong)。

## 下一步

- [插件快速上手](/zh/guide/extend/plugin-quickstart)：10 分钟编写、测试并安装第一个插件。
- [插件开发指南](/zh/guide/extend/plugin-guides)：按功能拆解命令、hook、provider、配色、宠物、工具、触发器与外部 harness。
- [插件 API 参考](/zh/guide/extend/plugin-reference)：类、hook 组、上下文方法与契约速查表。
- [Skills 与 MCP](/zh/guide/extend/skills-and-mcp)：不写 Python 添加指令与工具。
- [命令参考](/zh/guide/terminal/commands)：插件无法覆盖的内置命令列表。

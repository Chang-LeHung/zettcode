<p align="center">
  <img src="clients/vscode/media/logo.svg" width="120" alt="ZettCode 吉祥物" />
</p>
<h1 align="center">ZettCode</h1>
<p align="center"><strong>用 JIT harness 节省 token，让智能体团队并行协作，更快完成任务。</strong></p>
<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong><br />
  <a href="https://chang-lehung.github.io/zettcode/zh/guide/getting-started">快速开始</a> ·
  <a href="https://chang-lehung.github.io/zettcode/zh/">使用文档</a> ·
  <a href="https://marketplace.visualstudio.com/items?itemName=zettcode.zettcode">VS Code</a> ·
  <a href="https://github.com/Chang-LeHung/zettcode/releases">发布版本</a>
</p>

ZettCode 是一个能自己编写工具、也能和其他智能体协作的终端编码智能体。**JIT harness** 把重复步骤做成可复用的工具，减少模型来回调用的次数，也不必把中间输出都塞进上下文。**智能体团队（agent teams）**把交互会话和[后台智能体](https://chang-lehung.github.io/zettcode/zh/guide/multi-agent/daemons)（daemon）组织起来：可以把任务交给一个后台智能体，也可以在[群聊](https://chang-lehung.github.io/zettcode/zh/guide/multi-agent/messaging)里协调多个。即使关掉终端，后台智能体也能继续运行。

<p align="center">
  <img src="docs/public/terminal.svg" width="1100" alt="ZettCode 左侧展示 Needs you 收件箱、Bots 与多引擎工作区侧边栏，右侧展示带已连 IM 通道的 Bot Tasks 任务面板，并在顶部循环播放 ultra 推理档位动画的会话" />
</p>
<p align="center"><sub>示例对话由 ZettCode 的终端组件渲染，左侧展示 Needs you、Bots 与多引擎工作区（Codex、Claude Code、AGY），右侧展示带已连接 IM 通道的 Bot Tasks 任务面板，顶部循环播放 ultra 推理档位动画，企鹅也会动起来。</sub></p>

## 快速开始

### 1. 安装并打开项目

需要 **Python 3.10+**，以及 **OpenAI 兼容接口**或 **Anthropic Messages API** 的密钥。

```bash
uv tool install "zettcode[all]"  # 或：pip install "zettcode[all]"
cd ~/projects/api               # 换成你的项目目录
zettcode
```

保留 `zettcode[all]` 两边的引号，避免 shell 把 `[all]` 当成通配符。只装 `zettcode` 就有终端、网关、服务端和 SDK；`[all]` 还会安装 `/monitor`、`/recap`、供应商模型预设、Gateway 的 Gemini 机器人，以及 `/ssh`。

### 2. 连接模型

在 **ZettCode 的输入框**里输入 `/config`，而不是在 shell 里运行。可以用面板填写，也可以直接添加 DeepSeek Pro：

```text
/config add --model deepseek-v4-pro --token sk-... --url https://api.deepseek.com --context 1m --name "DeepSeek Pro"
```

把 `sk-...` 换成 API 密钥。如果用其他供应商，就换成对应的模型 ID、API 地址和上下文上限；`--name` 只是界面上的显示名称。这条命令会把配置写入 `~/.zettcode/config.toml`，并立即选中这个模型。

**也可以直接编辑配置文件。** 打开或创建 `~/.zettcode/config.toml`（`~` 是用户主目录），每个模型连接写一个 `[[models]]`。下面分别配置了两种 API：

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
base_url = "https://api.deepseek.com"
context_window = 1000000
compact_percent = 80

[[models]]
model = "claude-sonnet-4-5"
display_model = "Claude Sonnet 4.5"
anthropic = true
context_window = 200000
```

- 不写 `token` 时，在启动 ZettCode 的终端里设置密钥。DeepSeek 读取 `OPENAI_API_KEY`：Bash 或 Zsh 用 `export OPENAI_API_KEY="your-key"`，Fish 用 `set -gx OPENAI_API_KEY "your-key"`，PowerShell 用 `$env:OPENAI_API_KEY = "your-key"`。如果也要使用上面的 Anthropic 条目，再以同样的方式设置 `ANTHROPIC_API_KEY`。如果同一种 API 的多个端点需要不同密钥，可以在各自条目里写 `token`。不要提交密钥或包含密钥的配置文件。
- `context_window` 是模型上下文的 token 上限。`compact_percent = 80` 表示用到约 80% 时开始压缩对话，不会改变供应商的上限。
- 手动改完文件后重启 ZettCode。启动时默认选第一个条目；会话中输入 `/model` 就能切换，不必开新会话。

<p align="center">
  <img src="docs/public/screens/models.svg" width="1000" alt="ZettCode 的模型选择面板列出已配置的原生模型与内置外部引擎（Claude Code、Codex、AGY）" />
</p>

### 3. 发起任务并检查结果

输入任务，按 **Enter**。刚打开一个不熟悉的项目时，可以先问：“解释这个项目的入口以及如何运行测试，不要修改文件。”默认执行 shell 命令前会询问：按 `y` 单次批准，`p` 记住该命令，`Esc` 拒绝。文件编辑不一定经过 shell 审批，保留改动前先看 diff。用 `/resume` 可以继续之前的会话。

## 常用配置

**给某个模型设置系统提示词。** 下面是一个完整条目的示例。如果已经配置了这个模型，只需把 `system_prompt` 加到它的 `[[models]]` 段内，不要重复添加模型：

```toml
[[models]]
model = "gpt-5-mini"
system_prompt = """
在 {workspace} 中工作。只修改任务涉及的文件，并运行相关测试。
今天是 {day}，当前模型是 {model}。
"""
```

它替换的是该模型的内置基础提示词，不会替换项目的 `AGENTS.md`，也不会改变工具权限。不写或留空就继续使用默认提示词。占位符在发给供应商前展开；如果要保留字面量 `{day}`，就写成 `{{day}}`。不要把秘密写进提示词。

**分开工作和个人配置。** 把工作模型写入 `~/.zettcode/work.toml`，然后用这个文件启动：

```bash
env ZETTCODE_CONFIG="$HOME/.zettcode/work.toml" zettcode  # Bash / Zsh / Fish
```

用 PowerShell 时，先执行 `$env:ZETTCODE_CONFIG = "$HOME/.zettcode/work.toml"`，再运行 `zettcode`。指定的文件会替代 `config.toml`，而不是和它合并；用完后在 PowerShell 中执行 `Remove-Item Env:ZETTCODE_CONFIG` 清除覆盖。

完整的模型字段、提示词变量，以及不同系统设置环境变量的命令见[配置全量参考](https://chang-lehung.github.io/zettcode/zh/guide/config/reference)。

## 用 JIT harness 生成和复用工具

如果每次查 TODO 都让模型重新搜索、读取文件、整理结果，不如把这些步骤写成工具。JIT harness 默认开启，在 ZettCode 里可以这样试：

```text
/harness gen 按文件整理这个仓库里的 TODO
```

模型可以在同一轮写好 Python 工具、加载它并调用。下次要查 TODO 时，可以直接调用这个工具，不必再把每一步的输出都读进对话。生成后输入 `/harness` 查看，按 **Tab** 在工具仓库、工具和文件之间切换。

<p align="center">
  <img src="docs/public/screens/harness.svg" width="1000" alt="JIT harness 面板列出已保存的工具仓库" />
</p>

如果希望默认关闭，在 `~/.zettcode/config.toml` 中加入下面的配置，然后重启：

```toml
[harness]
jit = false
```

`/harness gen` 可以为本次运行重新开启它；`/harness reset` 会再次关闭，但不会删除已有工具。使用 `full` 权限时，生成的工具可以用你的权限在沙箱外运行。如何复用其他会话的工具，见 [JIT harness 指南](https://chang-lehung.github.io/zettcode/zh/guide/terminal/harness)。

## 查看 token 用量

在 ZettCode 里运行 `/usage`，可以查看当前工作区所有已保存会话的 token 用量汇总。**Models** 用环形图展示各模型占比，并列出缓存命中率和解码速度；**Sessions** 对比每个会话的消耗；**Calendar** 用热力图显示每天的活跃程度。按 **Tab** 切换视图，按 `t` 切换时间范围，按 `Esc` 关闭。

<p align="center">
  <img src="docs/public/screens/usage.svg" width="1000" alt="ZettCode 的 /usage 页面 Models 视图：5 小时与每周账号额度、7 个模型共 4.71B token、占比图与模型明细表" />
</p>
<p align="center"><sub><code>/usage</code> 的 Models 视图，展示 5 小时/每周账号额度与本仓库最近 30 天的真实用量快照（2026-12-20 捕获）。</sub></p>

各项数字的统计口径见[上下文与用量指南](https://chang-lehung.github.io/zettcode/zh/guide/config/context-and-usage#token-usage)。

## 试一试

| 命令 | 用途 |
| --- | --- |
| [`/usage`](https://chang-lehung.github.io/zettcode/zh/guide/config/context-and-usage) | 按模型、会话或日期查看项目的 token 用量。 |
| [`/code-review`](https://chang-lehung.github.io/zettcode/zh/guide/terminal/code-review) | 让另一个智能体评审未提交的改动。 |
| [`@名字`](https://chang-lehung.github.io/zettcode/zh/guide/multi-agent/messaging) | 联系本机其他会话，也可以是 [Codex、Claude Code 或 AGY](https://chang-lehung.github.io/zettcode/zh/guide/external-harnesses/)。 |

## 把任务交给后台智能体

后台智能体（daemon）是一个独立保存的 ZettCode 会话。比如，我们正在改一个功能，可以让它先找出现有测试和覆盖缺口，自己继续写代码：

```text
/bgagent 找到当前功能对应的测试，列出覆盖缺口。不要修改文件。
```

1. 在 ZettCode 里运行这条命令。当前智能体会在同一个工作区启动后台会话并交接任务，告诉你名称和会话 ID，不必等任务做完。
2. 输入 `/hub`，按 **Tab** 切到 **Daemons** 查看状态；要补充要求，就在输入框里输入 `@`，从列表中选中对应的会话。结果或遇到的阻塞会发回原会话。
3. 如果想手动启动，可以在项目目录下的 shell 里运行：

   ```bash
   zettcode daemon spawn --name reviewer --title "Test coverage review" --permission safe
   zettcode daemon list
   ```

   `spawn` 会打印会话 ID。可以在 ZettCode 里输入 `@` 并选择对应会话，或在 shell 里运行 `zettcode daemon prompt <id> "找出测试覆盖缺口"` 交办一次任务。用 `zettcode daemon log <id>` 看日志；用 `zettcode daemon stop <id>` 停止后台进程，但保留会话。

后台没有人批准 shell 命令。通过 `/bgagent` 启动时，`ask` 会转为 `safe`，`safe` 和 `full` 保持不变，`deny` 则不允许启动。交接任务**不会**自动创建 Git worktree；如果两个智能体都要并行改代码，请给它们分开工作树。更多选项见[后台智能体指南](https://chang-lehung.github.io/zettcode/zh/guide/multi-agent/daemons)。

### 在 Web 网关查看进度

如果想在浏览器里查看会话和群聊，在 shell 中运行：

```bash
zettcode gateway start
```

打开命令输出的地址（默认是 `http://127.0.0.1:8765`）。在 **Chats** 中打开会话，或创建群聊向多个智能体发消息。切换到 **Graph**，可以看到消息如何在会话和群组之间流转，也能回放之前的消息。网关默认只允许本机访问；要从其他设备连接，先看[网关的访问配置](https://chang-lehung.github.io/zettcode/zh/guide/multi-agent/gateway#signing-in-and-who-may-use-it)。不用时运行 `zettcode gateway stop`。

<p align="center">
  <img src="docs/public/demo/group.gif" width="800" alt="后台智能体在 ZettCode 群聊中回复" />
</p>

**从一段群聊看到整个团队。** 在 **Chats** 里，可以顺着对话看任务是怎么交出去的、后台智能体怎么回复。切到 **Graph**，就能看到消息在整个团队里是怎么流转的。

<p align="center">
  <img src="docs/public/demo/graph.gif" width="720" alt="网关的 Graph 页面展示消息在会话和群组之间流转" />
</p>
<p align="center"><sub>网关的 Graph 页面：圆点是会话，轮廓圈出同一群组，移动的标记表示消息从谁发给谁。</sub></p>

## 集成与贡献

- [Python SDK](https://chang-lehung.github.io/zettcode/zh/sdk/)、[HTTP API](https://chang-lehung.github.io/zettcode/zh/server/)、[TypeScript 客户端](https://chang-lehung.github.io/zettcode/zh/typescript/)
- [桌面端、手机端与编辑器](https://chang-lehung.github.io/zettcode/zh/guide/multi-agent/clients)
- 贡献说明见 [`AGENTS.md`](AGENTS.md) 和[架构文档](docs/internal/)。用 `uv sync` 安装工作区依赖，`make check` 检查改动，`make docs` 本地预览指南。

MIT · [许可证](LICENSE)

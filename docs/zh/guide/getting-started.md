# 快速开始

三步完成安装、连接模型并运行第一个编码任务。

## 环境要求

- **Python 3.10+**，支持 macOS、Linux 与 Windows（请使用 Windows Terminal）。
- 一个 **OpenAI 兼容**或 **Anthropic** 接口及密钥——或者已安装并登录的 [Claude Code、Codex 或 Antigravity CLI](/zh/guide/external-harnesses/)。

## 1. 安装 {#install}

::: code-group

```bash [uv（推荐）]
uv tool install "zettcode[all]"
```

```bash [pip]
pip install "zettcode[all]"
```

:::

请保留 `"zettcode[all]"` 的引号，避免 `zsh` 或 `fish` 将 `[all]` 解析为通配符。

- `zettcode[all]` 包含终端 TUI、网页网关、HTTP 服务器、SDK 与 6 个内置[插件](/zh/guide/extend/plugins)（`/monitor`、`/recap`、模型预设、`/ssh`、`code-agents` 与 git 状态）。
- 仅安装 `zettcode` 则不包含上述可选插件。

## 2. 连接模型 {#connect-a-model}

启动 `zettcode`，在终端内直接添加模型：

```text
/config add --model deepseek-v4-pro --token sk-... --url https://api.deepseek.com --context 1m --name "DeepSeek Pro"
```

命令会在 `~/.zettcode/config.toml` 中写入一条 `[[models]]` 配置并立即生效。也可以运行 `/config` 打开表单交互式填写：

![添加模型表单，包含模型 ID、显示名称、接口地址与 API Key](/screens/config-form.svg)

或直接编辑 `~/.zettcode/config.toml`：

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
```

多模型切换、Anthropic 接口与环境变量密钥请见 [模型与服务商](/zh/guide/config/models)。

::: tip 已经在使用 Claude Code、Codex 或 Antigravity CLI？
无需额外配置 ZettCode 模型密钥。启动 `zettcode` 后直接运行 `/model`，即可选择对应外部引擎的模型——详见 [外部引擎集成](/zh/guide/external-harnesses/)。
:::

## 3. 开始第一个任务

在项目目录启动 ZettCode：

```bash
cd ~/projects/api
zettcode
```

给出明确范围与验收标准的任务：

```text
给 GET /users 加上 limit/offset 分页参数，并补一条 pytest 测试。
```

面对陌生仓库时，可以先只读摸底：

```text
说明这个项目的入口文件和运行测试的方式。不要修改任何文件。
```

### 命令审批与退出

- **命令审批**：运行 shell 命令前会弹出审批面板（`y` 放行一次、`p` 永久记住该命令、`s` 切到 `safe` 只读自动放行、`a` 全部放行、`Esc` 拒绝）。详见 [审批与安全沙箱](/zh/guide/terminal/approvals)。
- **文件修改**：原生智能体会直接修改工作区文件，提交前可用 `git diff` 或 `/code-review` 审阅。
- **退出**：在左侧栏、对话区或右侧面板按 <kbd>Ctrl-D</kbd>，或输入 `/quit`；打开的页面里若焦点在文本输入框，<kbd>Ctrl-D</kbd> 仍用于向后删除。退出时会打印 `zettcode -r <id>` 方便下次继续。

## 下一步

- [核心工作流实战](/zh/guide/workflows) — 体验 JIT harness、`/code-review`、`/bgagent`、`/swarm` 与网页网关。
- [命令与 `@` 引用](/zh/guide/terminal/commands) — 完整斜杠命令与命令行参考。
- [外部引擎集成](/zh/guide/external-harnesses/) — 在同一终端驱动 Claude Code、Codex 与 Antigravity CLI。
- [桌面端、手机端与编辑器](/zh/guide/multi-agent/clients) — 在 VS Code、Zed（ACP）、桌面端或手机端使用 ZettCode。

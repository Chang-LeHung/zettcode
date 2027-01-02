# 模型与服务商

ZettCode 默认通过 **OpenAI 兼容接口**（Chat Completions 或 Responses API）连接模型；在条目中设置 `anthropic = true` 则改用 Anthropic 的 **Messages API**。配置文件中没有 `provider` 键，每个 `[[models]]` 条目代表一条独立连接。

## 切换模型 {#switching-models}

运行 `/model` 打开模型选择器，或直接输入 `/model <名称>` 按显示名称或模型 ID 切换：

![/model 选择器：列出已配置的原生模型（DeepSeek Pro 标记为当前模型，以及 Claude Sonnet 4.5、GPT-5 和本地 Qwen3 Coder）与内置外部引擎（Claude Code、Codex、AGY）](/screens/models.svg)

- 切换仅对**后续**请求生效，不会打断正在运行的轮次，也不会开启新会话。
- 每行前缀标明来源（`file` 或 `plugin <host>`）与协议。安装 `zettcode[models]` 后，只要环境中设置了对应厂商密钥即可自动注册官方模型（见[插件](/zh/guide/extend/plugins)）。显示 `needs $VAR` 的行需要先导出该环境变量再重启。
- `/config` 仅管理 `config.toml` 中的条目；插件提供的模型出现在 `/model` 中。

若要在新的 `/new` 会话中通过 `/model` 使用外部引擎（Claude Code、Codex、Antigravity CLI），或将其作为后台 daemon 与网关 Bot 使用，请参阅[外部引擎集成](/zh/guide/external-harnesses/)。外部引擎的模型目录独立于 `[[models]]`。

### 会话恢复时的模型状态

原生会话会记录最近一次已完成轮次所使用的模型与推理强度。通过 `/resume`、`/fork` 或 `zettcode -r` 恢复会话时，两者都会自动还原：

- 仅执行 `/model` 而未发送请求不会写入记录；`/btw` 旁白提问也不会写入记录。
- 如果记录的模型已从配置中移除或存在重名冲突，ZettCode 会保持当前模型并提示。
- 如果当前模型不支持记录的推理强度，ZettCode 会自动对齐到最接近的受支持档位，不修改会话原有记录。

## 推理强度 {#reasoning-effort}

运行 `/effort`（或 `/effort <档位>`）控制模型回答前的思考深度：

![/effort 面板：单根滑轨上列出八个档位，当前停在 medium，下方显示该档位说明](/screens/effort.svg)

| 档位 | 适用场景 |
| --- | --- |
| `off` | 请求关闭刻意推理（取决于接口是否支持）。 |
| `minimal` | 极少推理 token，速度最快。 |
| `low` | 小改动与快速回答。 |
| `medium` | 默认平衡档。 |
| `high` | 复杂问题的深入推理。 |
| `xhigh` | 高难度问题的长程思考。 |
| `max` | 服务商允许的最高预算。 |
| `ultra` | 最高请求档位，是否可用取决于目标接口。 |

用 `←` / `→` 移动滑块，按 `Enter` 应用（`Esc` 取消）。该选择随会话保存，不写入 `config.toml`。在 Chat Completions 接口上，`/effort off` 会省略 `reasoning_effort` 字段；在 Anthropic（`anthropic = true`）上，`/effort` 映射为 thinking budget（`off` 关闭思考）。

外部引擎的 `/effort` 支持说明（Codex 与 Antigravity CLI；Claude Code 由引擎自身管理推理强度）见[交互式外部代理](/zh/guide/external-harnesses/foreground)。

### 限制模型支持的推理档位 {#reasoning-levels}

若接口只接受部分档位，可在模型条目中显式声明：

```toml
[[models]]
model = "deepseek-v4-pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
compact_percent = 80
reasoning_efforts = ["low", "high", "max"]
```

配置 `reasoning_efforts` 后：

- `/effort` 仅展示并接受列表中的档位，拒绝未列出的值。
- 使用 `/model` 切换模型时，当前档位会自动对齐到新模型最接近的受支持档位（等距时取较低一档）；切回原模型不会恢复旧值。
- 子代理（`task` 工具）会将其默认档位（`explore`：`low`、`coding`：`medium`、`reasoning`：`high`）对齐到当前模型允许的列表内。

## 配置服务商 {#configuring-providers}

### OpenAI 兼容接口与 DeepSeek {#openai-compatible}

在 `~/.zettcode/config.toml` 中添加 `[[models]]` 条目。以下示例通过 Chat Completions 连接 DeepSeek：

```toml
[[models]]
model = "deepseek-v4-pro"             # 接口模型 ID，而非自定义别名
display_model = "DeepSeek Pro"        # 顶栏与 /model 选择器中显示的名称
token = "sk-..."                      # 替换为你的 DeepSeek API 密钥
base_url = "https://api.deepseek.com"  # API 根地址，而非网页版地址
responses_api = false                 # 使用 Chat Completions，而非 /responses
multimodal = false                    # Pro 仅支持文本
context_window = 1000000               # 上下文窗口上限，以接口文档为准
compact_percent = 80                  # 达到窗口的 80% 时自动压缩
```

ZettCode 会在 `base_url` 后自动拼接 `/chat/completions`、`/responses` 或 `/v1/messages`。若不小心写上了尾部路径，ZettCode 会自动剥离并保留网关前缀。DeepSeek 不需要 `/v1`，多数其他 OpenAI 兼容服务需要 `/v1`。

`multimodal = false` 时，本地会直接拒绝附带图片，模型也改用纯文本的 `read_file` 工具而非 `read`。把 `multimodal` 设为 `true` 并不能让纯文本模型具备视觉能力。

::: warning 妥善保管密钥
将 `sk-...` 替换为真实密钥，切勿提交到 Git 或暴露在截图、导出记录与 Issue 中。在 macOS/Linux 上可用 `chmod 600 ~/.zettcode/config.toml` 限制权限。
:::

### Anthropic {#anthropic}

设置 `anthropic = true` 以调用 Anthropic 的 Messages API：

```toml
[[models]]
model = "claude-sonnet-4-5"              # 接口模型 ID
display_model = "Claude Sonnet 4.5"      # 顶栏与 /model 选择器中显示的名称
token = "sk-ant-..."                     # 替换为你的 Anthropic API 密钥
anthropic = true                         # 通过 Anthropic SDK 调用 Messages API
# base_url = "https://api.anthropic.com"  # 使用代理或网关时取消注释
context_window = 200000                  # 以官方模型文档为准
compact_percent = 80                     # 达到窗口的 80% 时自动压缩
multimodal = true                        # Claude 支持图片输入
```

`base_url` 默认为 `https://api.anthropic.com`，`token` 默认回退到 `ANTHROPIC_API_KEY`。不要将 `anthropic = true` 与 `responses_api = true` 或 `chat = true` 同时设置，启动时会直接报错。

### 用环境变量管理密钥 {#api-keys}

省略模型条目中的 `token`，并在启动终端中导出环境变量：

::: code-group

```bash [macOS / Linux]
export OPENAI_API_KEY="your-deepseek-api-key"
zettcode
```

```powershell [Windows]
$env:OPENAI_API_KEY = "your-deepseek-api-key"
zettcode
```

:::

所有 OpenAI 兼容条目（包括 DeepSeek）都回退读取 `OPENAI_API_KEY`；`anthropic = true` 条目回退读取 `ANTHROPIC_API_KEY`。ZettCode 不会在 TOML 字符串中展开 `${VAR}`，也不会为配置文件条目读取 `DEEPSEEK_API_KEY`。若多个条目省略 `token`，它们会共用同一个环境变量；如需不同密钥，请分别填写 `token` 或使用多份 `ZETTCODE_CONFIG` 文件。

### 配置多个模型 {#multiple-models}

每个 `[[models]]` 块定义一个独立模型，不会继承前一个条目的字段。每个条目的显示名（`display_model`，省略时取 `model`）必须唯一：

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
compact_percent = 80
multimodal = false

[[models]]
model = "deepseek-flash"
display_model = "DeepSeek Flash"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
compact_percent = 80
multimodal = true
```

启动时默认选中第一个条目（若配置文件未定义任何模型，则选用插件提供的第一个模型）。运行中用 `/model DeepSeek Flash` 随时切换。

## 模型能力与限制 {#capabilities-and-limits}

### 联网搜索 {#web-search}

设置 `web_search = true` 开启服务商托管的联网搜索。搜索由远端接口执行，ZettCode 本地不发起抓取请求。如网关使用不同的工具类型名称，可用 `web_search_name` 覆盖：

| 协议 / 接口 | 默认 `web_search_name` |
| --- | --- |
| Chat Completions 或 Responses API | `web_search` |
| Anthropic Messages API（`anthropic = true`） | `web_search_20260318` |
| DeepSeek Anthropic 兼容接口 | `web_search_20250305` |

```toml
[[models]]
model = "claude-sonnet-4-5"
anthropic = true
web_search = true

[[models]]
model = "deepseek-v4-flash"
base_url = "https://api.deepseek.com/anthropic"
anthropic = true
web_search = true
web_search_name = "web_search_20250305"   # 可选：已是该接口默认值
```

**DeepSeek 仅在其 Anthropic 兼容接口上支持托管联网搜索。** 在非 `anthropic = true` 的 DeepSeek 条目上开启 `web_search = true` 会在加载配置、`/config` 及 HTTP API 中被直接拒绝。

若服务商在搜索工具返回结果前提前结束回复（例如达到搜索循环上限），实时对话中会显示 `The provider did not report what this call returned`，且该未完成块不会写入持久会话历史。

### 单次回复输出上限 {#max-tokens}

`max_tokens` 设置单次回复的输出 token 预算（默认 `64000`）：

```toml
[[models]]
model = "gpt-5"
token = "sk-..."
max_tokens = 32000
```

- 回复达到输出上限时，界面会提示已截断，输入 `/continue` 可继续生成。
- 发送请求时 `max_tokens` 不会超过 `context_window`，且与输入提示共享整个窗口。对于将思考计入输出预算的推理模型，推理过程也会消耗此额度。
- ZettCode 按接口映射字段名：`max_tokens`（Anthropic 与 OpenAI 兼容服务）、`max_completion_tokens`（OpenAI 官方地址）、`max_output_tokens`（Responses API）。
- 设为 `0` 可省略该字段，交由目标接口使用自身默认值。

### 自定义系统提示词 {#system-prompt}

在 `[[models]]` 条目中设置 `system_prompt` 会**替换**该模型的内置基础编程指令。项目指令（`AGENTS.md`）、工具说明和 `daemon spawn --system` 角色仍会独立生效。

```toml
[[models]]
model = "gpt-5-mini"
system_prompt = """
You are a coding assistant working in {workspace}. Make focused edits and verify them with tests.
Today is {day}. The runtime is {python} on {os}. This is ZettCode {version}.
"""
```

模板在构建提示词时按本机环境展开以下占位符：

| 占位符 | 展开值 |
| --- | --- |
| `{day}` | 本机日期（`YYYY-MM-DD`）。 |
| `{workspace}` | 工作区路径。 |
| `{os}`、`{arch}` | 操作系统平台与 CPU 架构。 |
| `{python}`、`{python_version}`、`{python_executable}` | Python 实现与版本、纯版本号、解释器路径。 |
| `{shell}` | `SHELL` 环境变量，未设置时为 `unknown`。 |
| `{version}`、`{model}` | ZettCode 版本与当前模型的 API ID。 |

未识别的占位符原样保留；字面花括号请写作 `{{day}}`。不要在 `system_prompt` 中写入任何密钥。

### 子代理能力与限制 {#child-agents}

当 `harness.subagent = true`（默认开启）时，`task` 工具可启动拥有独立上下文与会话日志的子代理：

| 类型 | 可用工具 |
| --- | --- |
| `explore` | `read`、`glob`、`grep`（只读）。 |
| `reasoning` | 无（仅基于任务说明进行推理）。 |
| `coding` | `read`、`write_file`、`edit`、`bash`，以及已启用的 Skills 与 MCP 工具。 |

`coding` 子代理不包含 `task`（不可嵌套启动子代理）、JIT 工具框架、`ask_user`、`todo_write`，以及会话通信工具（除非在 `[harness]` 中设置 `subagent_messaging = true`）。子代理继承当前会话的 `/permission` 权限等级与 `AGENTS.md` 规则。可通过 `harness.subagent_max_iterations`（默认 `512`）限制单个子任务的最大模型调用次数；详见[配置参考](/zh/guide/config/reference)。

# 配置参考

`~/.zettcode/config.toml` 所有配置键、默认值与环境变量的完整参考。

## 完整 `config.toml` 默认模板 {#complete-defaults}

以下是一份完整的配置文件，其中所有可选项均已列出默认值。替换 `token` 并删除不需要的段即可。注意将顶层表放在 `[[models]]` 之外——TOML 中键值归属于最近一个表头。

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
anthropic = false              # 设为 true 以调用 Anthropic Messages API
responses_api = false
multimodal = false
context_window = 1000000
compact_percent = 80
max_tokens = 64000             # 单次回复输出预算；0 表示使用接口默认值

[transcript]
max_entries = 1024             # 可见对话块上限，非终端行数
mouse_scroll_speed = 1         # 每次滚轮滚动的行数
tips = true                    # 请求超过 5 秒后在 Processing 下方显示提示

[agents_md]
enabled = true                 # 加载 AGENTS.md 项目指令

[ask_user]
enabled = true                 # 允许模型弹出交互式提问面板

[skills]
enabled = true
roots = []                     # 优先于默认范围搜索的额外技能目录
scope = "both"                 # "both"、"workspace" 或 "global"

[mcp]
enabled = true
config = "~/.zettcode/mcp.json" # 用户级 MCP 服务器定义（JSON）
scope = "both"                 # "both"、"workspace" 或 "global"

[compaction]
self = false                   # 默认是否允许模型自压缩

[plugins]
enabled = true                 # 加载已安装的第三方插件
disable = []                   # 要跳过的插件 entry-point 名称

[update]
enabled = true                 # 后台检查 PyPI 新版本

[ui]
# theme = "nord"               # 启动配色名称；留空则跟随终端
# pet = "cat"                  # 当前宠物；留空默认为 cat
# pet_position = [1.0, 0.5]    # 宠物位置 [x, y]（0..1），拖动时自动写入

[statusline]
# 将任意项设为 false 以隐藏（/statusline 会自动编辑此表）。
# ctx = false
# speed = false

[sessions]
enabled = true                 # 注册到本地会话代理以启用 @name 通信

[shell]
network = false                # 是否允许 `safe` 沙箱中的命令访问网络

[harness]
subagent = true                # 启用 `task` 工具与子代理配置
subagent_max_iterations = 512  # 单个子代理任务的最大模型调用次数
subagent_messaging = false     # 是否向 `coding` 子代理开放 list_sessions 与 send_message
todowrite = false              # 启用 `todo_write` 计划面板
jit = true                     # 启用即时 Python 工具框架（JIT harness）
```

## 模型键（`[[models]]`） {#model-keys}

| 键 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `model` | string | 必填 | 目标接口接受的非空模型 ID。 |
| `display_model` | string | `model` | 顶栏、`/model` 与会话记录中展示的名称。所有条目必须唯一（包括回退为 `model` 的条目）。 |
| `token` | string | `OPENAI_API_KEY`（`anthropic` 时为 `ANTHROPIC_API_KEY`），否则为空 | 接口密钥。文件中的非空值优先于环境变量；本地无鉴权服务可省略。 |
| `base_url` | string | `https://api.openai.com/v1`（`anthropic` 时为 `https://api.anthropic.com`） | 接口根地址，ZettCode 会自动拼接 `/chat/completions`、`/responses` 或 `/v1/messages`，重复写入的尾部路径会自动剥离。 |
| `anthropic` | boolean | `false` | 使用 Anthropic Messages API，与 `responses_api`、`chat` 互斥。 |
| `responses_api` | boolean | `false` | 使用 OpenAI Responses API，与 `anthropic`、`chat` 互斥。 |
| `chat` | boolean | `false` | 显式声明使用 Chat Completions（已是默认行为），与 `anthropic`、`responses_api` 互斥。 |
| `defer_loading` | boolean | `false` | 通过工具搜索按需加载 MCP 工具。仅支持 `anthropic = true` 或 `responses_api = true` 且需接口支持，Chat Completions 下会拒绝启用。 |
| `temperature` | number | 接口默认 | 采样温度（`0`–`2`；`anthropic` 为 `0`–`1`）。拒绝温度参数的推理模型请省略。 |
| `multimodal` | boolean | `false` | 启用图片输入及支持图片的 `read` 工具（为 `false` 时改用纯文本 `read_file`）。 |
| `web_search` | boolean | `false` | 开启服务商托管联网搜索。DeepSeek 条目必须同时设置 `anthropic = true`。 |
| `web_search_name` | string | 协议默认 | 覆盖发送给接口的托管搜索工具类型名。 |
| `context_window` | integer | `128000` | 上下文窗口大小（正整数，单位为 token）。 |
| `compact_percent` | number | `80` | 自动压缩触发比例（`> 0` 且 `<= 100`，支持小数）。 |
| `max_tokens` | integer | `64000` | 单次回复输出 token 预算（`0` 表示省略该字段并使用接口默认值）。 |
| `reasoning_efforts` | array of strings | 全部 8 档 | 允许的推理档位子集：`off`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max`、`ultra`。 |
| `system_prompt` | string | 内置提示词 | 替换该模型的基础编程指令。支持 `{day}`、`{workspace}`、`{os}`、`{arch}`、`{python}`、`{python_version}`、`{python_executable}`、`{shell}`、`{version}`、`{model}`。 |

## 可选设置 {#optional-settings}

| 表 / 键 | 默认值 | 作用与约束 |
| --- | --- | --- |
| `transcript.max_entries` | `1024` | 正整数。限制回滚缓冲区中可见的对话块数量，不影响已保存历史与模型上下文。 |
| `transcript.mouse_scroll_speed` | `1` | 每次鼠标滚轮事件滚动的行数（`> 0` 至 `20`，支持 `0.5` 等小数），单帧最多滚动半屏。 |
| `transcript.tips` | `true` | 请求运行满 5 秒后在 `Processing` 下方轮换显示小提示。 |
| `agents_md.enabled` | `true` | 从工作区及上层目录加载 `AGENTS.md`。 |
| `ask_user.enabled` | `true` | 允许模型调用交互式提问面板工具。 |
| `skills.enabled` | `true` | 发现并按需加载 Skills。 |
| `skills.roots` | `[]` | 优先于默认范围搜索的额外技能目录（同名时先匹配者胜出），相对路径按工作区解析。 |
| `skills.scope` | `"both"` | `"both"`（工作区优先于 `~/.zettcode/skills`）、`"workspace"` 或 `"global"`。见[Skills 与 MCP](/zh/guide/extend/skills-and-mcp)。 |
| `mcp.enabled` | `true` | 加载已配置的 MCP 服务器；默认文件不存在时不加载任何服务器。 |
| `mcp.config` | `"~/.zettcode/mcp.json"` | 用户级 MCP 服务器 JSON 配置文件路径。 |
| `mcp.scope` | `"both"` | `"both"`（合并用户文件与 `<workspace>/.zettcode/mcp.json`，工作区同名优先）、`"workspace"` 或 `"global"`。 |
| `compaction.self` | `false` | 未单独设置过的会话是否默认允许模型自压缩。 |
| `ui.theme` | 未设置 | 启动配色方案名称（见[主题与界面](/zh/guide/config/themes-and-ui)）。 |
| `ui.pet` | 未设置（`"cat"`） | 当前启用的终端宠物名称。 |
| `ui.pet_position` | 未设置 | 宠物坐标 `[x, y]`（`0.0`–`1.0`），拖动时自动写入。 |
| `ui.max_fps` | `60` | 终端最大刷新率（帧/秒，`> 0` 至 `240`）。 |
| `ui.cpu_budget` | `0.5` | 交互重绘的基础渲染 CPU 预算占比（`> 0` 至 `1.0`）。 |
| `ui.boost_cpu_budget` | `0.8` | 近期帧出现延迟时自动提升的渲染 CPU 预算上限（`>= ui.cpu_budget`，最高 `1.0`）。 |
| `ui.animation_cpu_budget` | `0.25` | 纯动画帧的渲染 CPU 预算占比（`> 0` 至 `1.0`）。 |
| `statusline.<part>` | `true`（`pet`、`turn-calls`、`turn-tools` 默认 `false`） | 控制顶栏、状态行及回合结束行各显示项：`app`、`session`、`handle`、`workspace`、`model`、`effort`、`state`、`mode`、`self-compact`、`tokens`、`cache`、`speed`、`ctx`、`keys`、`turn-time`、`turn-clock`、`turn-tokens`、`turn-cache`、`turn-calls`、`turn-speed`、`turn-tools`、`pet`（以及插件注册的 `turn-*` 项）。未知项名会校验失败。 |
| `plugins.enabled` | `true` | 加载已安装的第三方插件。 |
| `plugins.disable` | `[]` | 要跳过的插件 entry-point 名称列表。 |
| `plugins.enable` | `[]` | 要启用的默认关闭插件 entry-point 名称列表（如 `["memory"]`）。 |
| `update.enabled` | `true` | 后台检查 PyPI 新版本（不会自动安装）。 |
| `sessions.enabled` | `true` | 注册到本地会话代理以启用 `@name` 通信及 `list_sessions` / `send_message` 工具。见[会话通信](/zh/guide/multi-agent/messaging)。 |
| `im.send_back` | `false` | 外部 IM 绑定的默认自动回传（`send_back`）开关；可在 `/connect` 各连接策略页单独覆盖。 |
| `shell.network` | `false` | 允许 `safe` 沙箱中的命令访问网络（`full` 始终允许）。见[审批与权限](/zh/guide/terminal/approvals)。 |
| `harness.subagent` | `true` | 提供 `task` 工具以委派子代理。 |
| `harness.subagent_max_iterations` | `512` | 单个子代理完成一次任务最多允许的模型调用次数。 |
| `harness.subagent_messaging` | `false` | 向 `coding` 子代理开放 `list_sessions` 与 `send_message`。 |
| `harness.todowrite` | `false` | 提供 `todo_write` 计划清单工具。 |
| `harness.jit` | `true` | 启用即时 Python 工具框架（在独立子进程中运行，`full` 以下受 `safe` 沙箱约束）。见[工具框架](/zh/guide/terminal/harness)。 |
| `harness.use` | `""` | 所有会话共用的工具库名称（由 `/harness use` 写入）。 |

覆盖回滚条数、技能目录与关闭 MCP 的配置片段示例：

```toml
[transcript]
max_entries = 256

[skills]
roots = [".zettcode/skills", "~/team-skills"]

[mcp]
enabled = false
```

请将片段合并到已有对应表中，不要重复声明同一个表头。

## 环境变量 {#environment-variables}

| 变量 | 作用 |
| --- | --- |
| `ZETTCODE_CONFIG` | 指定替代默认配置的完整配置文件路径。 |
| `OPENAI_API_KEY` | 未填写 `token` 的 OpenAI 兼容模型条目的默认密钥。 |
| `ANTHROPIC_API_KEY` | 未填写 `token` 的 `anthropic = true` 模型条目的默认密钥。 |
| `TIKTOKEN_CACHE_DIR` | 本地分词器词表缓存目录（默认 `~/.zettcode/cache/tiktoken`）。 |
| `ZETTCODE_REDUCED_MOTION` | 设为 `1` 以关闭装饰性扫描动画。 |
| `ZETTCODE_BROKER_DIR` | 会话代理状态目录（默认 `~/.zettcode/broker`）。 |
| `ZETTCODE_BROKER_IDLE` | 最后一个会话断开后代理保持运行的秒数（默认 `30`）。 |
| `ZETTCODE_INBOX_DB` | 操作员收件箱便笺、审批回执与有上限本地回复历史的 SQLite 路径（默认 `~/.zettcode/inbox.sqlite3`）。 |
| `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` | 模型 HTTP 客户端遵循的标准代理环境变量。 |

### 不支持的键

不要在 `config.toml` 中添加 `store`、`session`、`provider`、顶层 `theme` 或 `reasoning_effort`。会话统一保存在 `~/.zettcode/sessions` 并通过 `-r` / `/resume` 恢复，推理强度通过 `/effort` 按会话设置，主题通过 `[ui] theme` 或 `~/.zettcode/theme.toml` 配置。

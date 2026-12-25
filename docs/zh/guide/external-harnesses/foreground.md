# 前台会话与命令适配

在 `zettcode` 终端中直接开启交互式 Claude Code、Codex 或 Antigravity CLI 会话。

## 通过 `/model` 切换引擎

运行 `/new` 开启新草稿，再执行 `/model` 选择检测到的外部模型（也可直接传入完整 ID，例如 `/model codex:gpt-5.4`）。

- 模型目录查询不会发送任何 prompt。
- 切换引擎适用于新会话（`/new`）或恢复已有会话（`/resume`）。
- `/resume` 会同时列出当前工作区的原生会话与前台外部会话（不含后台 daemon）。打开已保存的外部会话时会先展示最近 200 条本地记录而不启动外部进程；向上滚动或按 <kbd>PgUp</kbd> 加载更早历史。

## 按引擎适配 `/` 命令与 `@` 引用

处于外部引擎会话时，ZettCode 会自动切换补全与提交路由，保留宿主命令的同时完整透传引擎自身能力：

| 命令 / 引用 | 外部引擎中的行为 |
| --- | --- |
| **宿主会话命令**（`/model`、`/new`、`/resume`） | 始终由 ZettCode 处理，随时切换模型、新建或恢复任意会话。 |
| **宿主界面命令**（`/codex`、`/effort`、`/help`、`/hub`、`/inbox`、`/tree`、`/theme`、`/pet`、`/statusline`、`/quit`、`/exit`） | 始终由 ZettCode 终端外壳处理。 |
| **引擎原生斜杠命令** | 键入 `/` 时按需发现（并在连接后实时更新），直接交由对应引擎执行——如 Codex `/compact`、Claude Code 斜杠命令/Skills、AGY ACP 命令。 |
| **`/clear`** | 在外部引擎中被拦截，避免本地与远端状态失步——请改用 `/new`。 |
| **`@` 引用** | 提供工作区 `@file` 文件路径与引擎发现的引用（如 Codex `@skill`），关闭原生 `@session` 与宿主提示展开。 |

::: tip 按需只读发现
只有在你触发 `/` 或 `@` 补全时才会执行只读发现，不会在普通对话时启动额外进程，也不会执行工作区钩子。
:::

## Codex 模式控制（`/codex`）

新建终端 Codex 会话在受支持的 POSIX 平台上默认使用 `workspace-write`，在 Windows 等平台默认 `read-only`，协作模式默认 `default`。在发送首条消息前可分别调整：

| 命令 | 作用 |
| --- | --- |
| `/codex workspace-write` | 允许工作区内正常写入（仅 POSIX）；Codex 的 **Approve for me** 审阅器会自动批准常规提权，剩余提权会弹出本地 **Deny / Allow once / Full access** 审批面板。 |
| `/codex read-only` | 只读沙箱，不允许写入或提权（`approvalPolicy="never"`）。 |
| `/codex plan` | 开启 Plan 协作模式并启用本地结构化提问面板（与沙箱独立）。 |
| `/codex default` | 退出 Plan 模式。 |
| `/codex` | 查看当前沙箱与协作模式。 |

- 沙箱网络访问保持关闭；缺乏逐次审批回调的 Codex 扩展（MCP、hooks、plugins、apps、browser/computer use、multi-agent）会在会话期间自动禁用，不会修改你的 Codex 配置文件。
- 若 `workspace-write` 因继承的 `.rules` 等原因无法安全开启，ZettCode 会在发送消息前中止；可在同一草稿中运行 `/codex read-only` 恢复刚才的消息后重新发送。
- 模式选择会随 `/resume` 保留；如需变更请开 `/new`。

## Claude Code 与 Antigravity CLI 行为说明

- **Claude Code**：默认使用 Claude Code 自身的 **Auto** 权限模式（`permission_mode="auto"`）；Claude 已放行的操作不会再在 ZettCode 弹出审批。ZettCode 会在本地面板展示 `AskUserQuestion` 提问，以及厂商发起的工具、shell 与工作区文件审批（含 `Subagent: <tool>` 子代理来源标识）。
- **Antigravity CLI（Auto）**：运行在 AGY 自身的 **Auto** 权限模式（而非 ZettCode `safe` 沙箱）。AGY 可自主执行工具；当其发起审批或结构化提问时，ZettCode 会弹出本地 **Deny / Allow once / Full access** 或问答面板。连接 broker 后，AGY 也可通过 ZettCode 消息工具与其他会话收发文本消息。

::: warning Full access 仅作用于当前连接
审批面板中的 **Full access** 需要二次确认，且只对当前引擎连接生效：前台会话的本次回合，或 daemon 在停止前的这条连接。它不会写入厂商设置，也不会随 `/resume`、新会话或 daemon 重启沿用。
:::

## 用量、速度与模型调用次数

状态行与轮次页脚展示厂商上报的用量：token 与缓存、上下文占用，以及引擎提供时的实测速度与模型调用次数。Claude Code 上报 token、缓存、上下文、速度与调用次数；Codex 上报 token、缓存、上下文与速度，但没有调用次数；AGY 仅上报上下文占用。详见[外部引擎用量](/zh/guide/config/context-and-usage#external-harnesses)。

## 推理强度（`/effort`）

- **Codex 与 AGY**：`/effort` 的档位直接来自对应引擎的模型目录，可在首条消息前或轮次间隙调整，并在 `/resume` 时恢复。
- **Claude Code**：推理强度由 Claude Code 自身管理，不提供 ZettCode 侧选择器。

按 <kbd>Esc</kbd> 或 <kbd>Ctrl-C</kbd> 可关闭当前面板或中断正在进行的轮次（已完成的操作不会回滚）。

## 下一步

- [后台托管与网关 Bot](/zh/guide/external-harnesses/background) — 将 Claude Code、Codex 或 AGY 作为后台 daemon 或网关 Bot 运行。
- [审批与安全沙箱](/zh/guide/terminal/approvals) — 对比原生与外部引擎的审批规则。
- [上下文与用量](/zh/guide/config/context-and-usage#external-harnesses) — 各引擎上报的 token、缓存、速度与调用次数的口径。

# 后台托管与网关 Bot

将 Claude Code、Codex 或 Antigravity CLI 作为受托管的后台 daemon 运行，接入 ZettCode 本地消息总线，或通过网页网关统一管理。

## 启动外部引擎 daemon

::: code-group

```bash [Claude Code]
zettcode daemon spawn --harness claude-code --name claude
```

```bash [Codex（macOS / Linux）]
zettcode daemon spawn --harness codex --name codex \
  --permission workspace-write --collaboration-mode plan
```

```bash [Antigravity CLI（macOS / Linux）]
zettcode daemon spawn --harness agy --permission auto --name reviewer
```

:::

所有外部 daemon 均注册到与原生会话相同的本地 broker：

- 可在任意终端用 `@名称` 直接发消息，或拉入 `#群组` 协同。
- 忙碌时 `followup` 排队等待，`steer` 中断当前轮次并优先执行新消息（已完成的操作不会回滚）。
- 在 `/hub` → **Daemons** 中选中条目按 <kbd>h</kbd>，即可离线浏览本地记录，无需启动外部进程。
- 使用 `zettcode daemon stop <id>` 停止、`zettcode daemon spawn --resume <id>` 恢复——保留本地 ID、引擎类型、权限模式与引擎恢复句柄。

## 实时轮次与用量

- 有观察者（网页网关）连接时，外部 daemon 会发布当前正在运行的轮次——`begin`、流式 `text`、`thinking`、`tool`/`tool_end` 以及一次 `end`——轮次结束时观察者先用本地日志记录替换实时视图。
- 厂商上报的用量（token 与缓存、上下文占用，以及厂商提供时的实测速度与模型调用次数）会写入 daemon 记录与本地日志，并在恢复时还原。daemon 的汇总显示在 `/hub` 行详情与网页网关仪表盘中，前台会话的汇总显示在状态行与轮次页脚；各引擎上报口径与注意事项见[上下文与用量](/zh/guide/config/context-and-usage#external-harnesses)。

## 各引擎 daemon 专项说明

### Claude Code（`--harness claude-code`）

- **权限模式**：默认使用 Claude Code 自身的 **Auto** 模式（`--permission auto`），请仅在可信工作区使用。传入 `--permission deny` 时仅暴露消息总线与问答工具，禁用 Claude 的 shell/文件工具与工作区设置。
- **模型与恢复**：通过 `zettcode daemon model --harness claude-code` 列出的 `--model <名称>` 指定模型，省略则使用默认模型。恢复时如需切换模式，先停止再配合 `--resume` 传入 `--permission auto|deny`。
- **本地历史**：记录保存在 `~/.zettcode/daemon/external-history/`（设置 `$ZETTCODE_DAEMON_DIR` 时会替换 `~/.zettcode/daemon`），请保留该目录以确保恢复完整性校验。

### Codex（`--harness codex`）

- **平台支持**：支持 macOS 与 Linux（Windows 目前仅支持前台终端 Codex）。
- **权限与 Plan 模式**：默认 `workspace-write`，并使用 Codex 的 **Approve for me** 审阅器（`approvalPolicy="on-request"`、`approvalsReviewer="auto_review"`）；剩余命令提权与 Plan 提问会发往 **Needs you**。传 `--permission read-only` 可禁止写入与提权（`approvalPolicy="never"`）。`--collaboration-mode plan` 与沙箱独立，会将阻塞式提问发往 **Needs you**。停止后恢复可更改两项设置。
- **模型与推理强度**：传入 `zettcode daemon model --harness codex` 列出的 `--model <id>` 及可选 `--effort <档位>`。
- **消息工具**：新建 Codex daemon 可调用 `list_sessions`、`list_groups` 与 `send_message` 与 `@会话` 或所属群组通信。
- **规则安全检查**：若生效的 Codex 配置层包含 `.rules` 文件，将拒绝以 `workspace-write` 启动。

### Antigravity CLI（`--harness agy`）

- **平台支持**：仅支持 macOS 与 Linux（AGY 的 ACP 传输需要 POSIX 进程与 stdio 隔离）。
- **权限模式**：`auto` 是新建 AGY daemon 的默认且唯一模式；`--permission auto` 可省略，其他模式会被拒绝。
- **模型、推理强度与角色**：支持来自 `zettcode daemon model --harness agy` 的 `--model`、可选 `--effort` 及 `--system`（角色在创建时固定，更换需新建 daemon）。
- **精确恢复**：`zettcode daemon spawn --resume <id>` 严格恢复原 AGY 会话，若远端记录缺失会报错而不会静默另起新会话。

## 在 Needs you 处理后台审批与提问

当外部 daemon 需要提权审批或发起阻塞式提问（Claude Code Auto 审批/提问、Codex `workspace-write` 提权或 Plan 提问、AGY 审批/提问）时，在任意连入同一 broker 的终端点击左侧栏 **Needs you**（或按 `Ctrl+X y`）：

- 按 <kbd>Enter</kbd> 在右侧栏原地展开完整命令、工作目录或问题内容（不叠加弹窗）。
- 选择 **Deny**、**Allow once**，原生 shell 审批还可直接切换 **Sandbox (safe)** 或二次确认 **Full access**；外部引擎审批在支持时提供 **Full access**（需二次确认，仅作用于该 daemon 当前引擎连接，不会写入厂商设置，也不会随 daemon 重启沿用）。
- 若无终端监听 broker，或等待期间 daemon 收到新消息，当前请求会自动撤回或拒绝。

完整 **Needs you** 按键操作见 [审批与安全沙箱](/zh/guide/terminal/approvals)。

## 网页网关 Bot

在网页网关的 **新建机器人 → 后端** 中选择 **Codex**、**Claude Code** 或 **AGY**。三者均已内置，无需插件或额外安装；表单列出已安装的引擎，并将当前平台无法托管的引擎标为不可用（Codex 与 AGY daemon 需 macOS 或 Linux）。

- **权限：** 各引擎使用自己的模式而非 ZettCode 的 shell 级别——Claude Code **Deny / Auto**（默认 Auto）、Codex **Read-only / Workspace write**（macOS / Linux 默认 Workspace write，提权采用 **Approve for me**）、AGY **Auto**。网关无法放宽这些模式；`--no-full` 会同时禁止创建与重启外部 Bot。
- **模型：** 选择器按所选工作区加载引擎的模型目录，也可保留 **默认** 沿用引擎自身的模型配置。目录探测失败时回退到适配器的静态模型列表。
- **重启：** 已停止的引擎 Bot 会在同一对话上重启，并保留引擎、权限、模型、推理强度和 Plan 模式。尚未产生首轮对话就停止的 Bot 没有可恢复内容。
- **群聊：** 已列出的引擎 Bot 可在建群时添加（选择器只列出在线 Bot）或通过 **邀请** 加入；在线时接收群消息，并通过该引擎暴露的消息总线工具回复（Codex 提供这些工具；Claude Code 与 AGY 视适配器支持而定）。
- **历史与统计：** 会话读取 ZettCode 本地外部日志，流式回答的增量会合并为一条消息；引擎会话不提供图片；仪表盘使用 daemon 记录中的计数。
- **删除：** 删除引擎 Bot 会移除其 daemon 记录；本地外部日志仍保留在 `~/.zettcode/daemon/external-history/` 下。

**Gemini** 是唯一由插件提供的厂商后端：在网关机器安装 `zettcode[code-agents]`（已包含在 `zettcode[all]` 中），并使用 `GEMINI_API_KEY` 或 `GOOGLE_API_KEY`。

凭据配置、模型选择、群聊规则与重启行为详见 [网页网关与 Graph](/zh/guide/multi-agent/gateway)。

# 审批与权限

控制 ZettCode 执行 shell 命令的权限范围、处理外部 harness 的交互审批，以及通过操作员收件箱响应后台 daemon 请求。

## Shell 权限级别

在原生 ZettCode 会话中，`bash` 是唯一需要审批的工具。可在轮次之间通过 `/permission <级别>` 切换：

| 级别 | Shell 执行策略 |
| --- | --- |
| `deny` | 禁止执行任何 shell 命令；模型继续使用文件工具。 |
| `ask` | 每条 shell 命令执行前询问确认。新会话默认级别。 |
| `safe` | 免询问在操作系统沙箱内执行命令。 |
| `full` | 以当前账号完整权限免询问执行，无沙箱隔离（兼容别名 `auto`）。 |

`/permission` 仅约束 shell 工具——文件编辑与 MCP 工具不弹窗确认，因此 `deny` 并非只读模式。恢复会话时沿用上次的权限级别。

## 审批弹窗

在 `ask` 级别下，执行命令前会展示完整命令及工作目录：

![对话下方的审批面板：展示待执行命令、工作目录及带快捷键的五个编号选项](/screens/approval.svg)

| 按键 | 作用 |
| --- | --- |
| `y` | 仅本次允许执行。 |
| `p` | 允许执行，并在本次会话内记住该精确命令文本（仅匹配命令文本，不区分目录）。 |
| `s` | 允许执行并切换到 `safe`（沙箱内免询问）。当前已是 `safe` 时不提供。 |
| `a` | 允许执行并切换到 `full`（完全权限，无沙箱）。 |
| `Esc` | 拒绝执行，告知模型命令被拒。 |

## `safe` 沙箱允许什么 {#the-safe-sandbox}

在 macOS（`sandbox-exec` / Seatbelt）和 Linux（`bwrap` / bubblewrap）上，沙箱内命令遵守以下规则：

- **可写范围**：仅限当前工作区与临时目录。
- **可读范围**：系统其余位置可读，但屏蔽常见凭据目录（`~/.ssh`、`~/.aws`、`~/.gnupg`）。
- **网络访问**：默认禁止，除非在 `config.toml` 的 `[shell]` 下配置 `network = true`。
- **受保护文件**：禁止修改 `.git/hooks`、`.git/config` 及 shell 启动文件（即使位于工作区内）。
- **环境变量**：仅暴露精简子集。

Windows 以及未安装 `bwrap` 的 Linux 无系统级沙箱：`safe` 仅对所有组成部分均在只读白名单（`ls`、`cat`、`grep`、`git status` 等）内的命令免询问放行，包含 `;`、`&&`、重定向或 `$(…)` 的命令均会弹窗询问。

`safe` 防止写入而非信息读取——只读命令仍可能打印工作区中的敏感内容。在不可信仓库（其 `.git/config` 可能指定外部可执行程序）中请使用 `ask`。

## 外部 harness 审批 {#external-harness-approvals}

外部 harness 审批独立于 `/permission`（后者仅控制 ZettCode 自带的 `bash` 工具）。各引擎以自身的自动模式起步——Claude Code 的 **Auto**（`permission_mode="auto"`）、Codex 在 POSIX 上的 **workspace-write** 加 **Approve for me**（`approvalsReviewer="auto_review"`）、Antigravity CLI 的 **Auto**；引擎自身已放行的操作无需在 ZettCode 中再次确认，只有厂商发起的提权会进入宿主。

当厂商提权到达 ZettCode 时，底部审批面板会展示工具名、完整入参或命令范围，以及厂商提供的原因、受阻路径或目录：

- **Claude Code 范围**：批准启动子智能体不等于批准其后续工具调用。子智能体内部的工具请求会逐项显示为 `Subagent: <tool>`，并在范围中标明 `agent_id`。提权展示精确工具名、有界字面入参，以及厂商上报的原因或受阻路径。在未启用 Auto 的受限前台会话中，`Read`、`Edit`、`Write` 审批额外限定在工作区内，`Bash` 会拒绝后台运行或显式禁用沙箱的请求。
- **Codex 范围**：workspace-write 提权必须是普通的本地命令请求，且与实时的 `item/started` 命令及目录一致；文件、网络与持久授权会被拒绝。自动审阅通知（`item/autoApprovalReview/*`、`guardianWarning`、strict-review 通知）会被容忍且本身不授予任何权限。Plan 提问仍使用独立的本地面板。
- **操作与超时**：默认选中 **Deny**，`Esc` 和 `Ctrl+C` 均拒绝。**Allow once** 仅放行本次展示的调用，不改变权限规则。长内容需用 `PgUp` / `PgDn` 完整翻阅后方可批准。若已有其他交互面板打开，或 60 秒内未作决定，请求自动拒绝。无法完整展示的请求会直接拒绝，不会回退到原生提示。
- **Full access**：Claude Code、Codex 与 AGY 均提供；需二次确认（选择 **Full access…**，阅读警告，选中 **Confirm Full access** 后按 <kbd>Shift</kbd>+<kbd>F</kbd>）。它仅作用于当前引擎连接——前台本次回合的剩余操作，或 daemon 停止/恢复前的连接。Claude Code 会收到仅存于内存的会话级 `bypassPermissions` 模式更新（不会写入设置文件）；Codex 会把后续回合切换为无审批的全权模式，并在该连接上自动接受剩余请求；AGY 会在该连接上自动批准匹配的请求。Full access 不会随恢复、新的前台回合/会话或 daemon 重启沿用。

## Claude Code 提问 {#claude-code-questions}

交互式会话中，当 Claude Code 调用 `AskUserQuestion` 时，ZettCode 会打开独立提问面板：

- `PgUp` / `PgDn` 翻阅长问题。
- 方向键选择选项；`Tab` 切换到自定义文本输入。
- 多选题使用 `Space` 勾选，`Enter` 提交。
- 单次调用包含多个问题时依次展示；按 `Esc` 或 `Ctrl+C` 会取消整批问题（即使前面已有回答）。

若已有其他交互面板打开，或 60 秒内未答完整批问题，请求自动取消。回答不授予工具权限，也不进入 **Needs you**。

## 操作员收件箱 {#operator-inbox}

点击左侧栏 **Needs you**（或按 `Ctrl+X y`）即可在右侧栏查看待处理的工作台审批/提问、后台 daemon 实时选项、本地便笺以及历史回复记录。存在待处理项时，原生与外部会话头部会显示红点与 `Needs you · N`，与左侧栏计数保持一致；在其他窗口回答后实时选项会同步消失，本地便笺数秒内刷新。

- **Pending**：存在待处理项时默认打开此页。选中本地便笺按 `Enter` 原地展开阅读并直接选择选项或标记已处理（`Esc` 返回）。仅打开阅读不会清除状态。
- **History**（按 `Tab` 或点击；无待处理项时默认打开）：查看已处理便笺、`reply_history` 中的历史问答/审批回复，以及最近 200 条只读工具审批回执（更早回执保留在 SQLite 中）。历史项不计入红点计数。

从 shell 或脚本投递便笺：

```sh
zettcode inbox post '构建结束' '测试报告已生成。'
zettcode inbox post '评审时间' '**哪个时段合适？**' --markdown --option 上午 --option 下午
```

正文传入 `-` 可从标准输入读取。收件箱在当前系统账号的所有工作区间共享，存储于 `~/.zettcode/inbox.sqlite3`；在终端和投递进程中同时设置 `ZETTCODE_INBOX_DB` 可指定其他 SQLite 文件。

本地便笺仅作展示——选择选项仅记录标签，不执行命令或变更权限。启用[会话消息](/zh/guide/multi-agent/messaging)后，实时[daemon 选项](/zh/guide/multi-agent/daemons)与工作台待处理审批/提问会显示在 **Needs you** 右侧栏的本地便笺上方，经由 broker 实时同步而无需等待 SQLite。普通选项不授予工具权限；仅标为 **APPROVAL** 的请求可授权工具执行——**Allow once** 仅放行一次精确调用，原生会话支持 **Always this command**，原生 shell 会话/daemon 支持 **Sandbox (safe)**，经二次确认的 **Full access** 则按场景生效（外部引擎仅作用于当前连接；原生 daemon 持久化到 daemon 记录；原生工作台会话记入该会话）。

当 broker 确认终端提交的工具审批响应后，该终端会向 `approval_receipts` 写入一条最小化不可变回执（仅含确认时间 UTC、请求方会话 ID、`allowed`/`full_access` 标志及去重请求 ID）；同时在同一本地 SQLite 数据库的 `reply_history` 表中保留有上限的只读回复展示历史（包含 **Denied**、**Allowed once**、**Always allow**、**Sandbox (safe)**、**Full access** 与问答回复内容），供 **History** 标签查看。历史记录不会重放，不证明工具已执行，也不构成 broker 级全量审计日志。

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

## 各引擎 daemon 专项说明

### Claude Code（`--harness claude-code`）

- **权限模式**：默认使用 Claude Code 自身的 **Auto** 模式（`--permission auto`），请仅在可信工作区使用。传入 `--permission deny` 时仅暴露消息总线与问答工具，禁用 Claude 的 shell/文件工具与工作区设置。
- **模型与恢复**：通过 `zettcode daemon model --harness claude-code` 列出的 `--model <名称>` 指定模型，省略则使用默认模型。恢复时如需切换模式，先停止再配合 `--resume` 传入 `--permission auto|deny`。
- **本地历史**：记录保存在 `~/.zettcode/daemon/external-history/`（或 `$ZETTCODE_DAEMON_DIR`），请保留该目录以确保恢复完整性校验。

### Codex（`--harness codex`）

- **平台支持**：支持 macOS 与 Linux（Windows 目前仅支持前台终端 Codex）。
- **权限与 Plan 模式**：默认 `workspace-write`；传 `--permission read-only` 可禁止写入与提权。`--collaboration-mode plan` 与沙箱独立，会将阻塞式提问发往 `/inbox`。停止后恢复可更改两项设置。
- **模型与推理强度**：传入 `zettcode daemon model --harness codex` 列出的 `--model <id>` 及可选 `--effort <档位>`。
- **消息工具**：新建 Codex daemon 可调用 `list_sessions`、`list_groups` 与 `send_message` 与 `@会话` 或所属群组通信。
- **规则安全检查**：若生效的 Codex 配置层包含 `.rules` 文件，将拒绝以 `workspace-write` 启动。

### Antigravity CLI（`--harness agy`）

- **权限模式**：新建 AGY daemon 必须显式指定 `--permission auto`。
- **模型、推理强度与角色**：支持来自 `zettcode daemon model --harness agy` 的 `--model`、可选 `--effort` 及 `--system`（角色在创建时固定，更换需新建 daemon）。
- **精确恢复**：`zettcode daemon spawn --resume <id>` 严格恢复原 AGY 会话，若远端记录缺失会报错而不会静默另起新会话。

## 在 `/inbox` 处理后台审批与提问

当外部 daemon 需要提权审批或发起阻塞式提问（Claude Code Auto 审批/提问、Codex `workspace-write` 提权或 Plan 提问、AGY 审批/提问）时，在任意连入同一 broker 的终端打开 `/inbox`：

- 按 <kbd>Enter</kbd> 查看完整命令、工作目录或问题内容。
- 选择 **Deny** 或 **Allow once**（单次放行不会更改 daemon 模式，也不会保存永久规则）。
- 若无终端监听 broker，或等待期间 daemon 收到新消息，当前请求会自动撤回或拒绝。

完整 `/inbox` 按键操作见 [审批与安全沙箱](/zh/guide/terminal/approvals)。

## 网页网关 Bot（`zettcode[code-agents]`）

在网关机器安装 `zettcode[code-agents]`（已包含在 `zettcode[all]` 中），即可在网页网关 **New bot → Backend** 中直接创建与重启 **Codex**、**Claude Code** 与 **Gemini** Bot。

凭据配置、模型选择与重启行为详见 [网页网关与 Graph](/zh/guide/multi-agent/gateway)。

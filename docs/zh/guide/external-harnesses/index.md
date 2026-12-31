<script setup>
const cards = [
  {
    title: "前台会话与命令适配",
    description: "在同一终端切换 Claude Code、Codex 与 Antigravity CLI，享受各引擎原生的 / 命令、@ 补全、/effort 与本地审批面板。",
    link: "/zh/guide/external-harnesses/foreground",
    badge: "交互式",
  },
  {
    title: "后台托管与网关 Bot",
    description: "将外部引擎作为后台 daemon 启动，在 /hub 或网页网关的新建机器人表单中管理，并与原生 ZettCode 会话互通消息。",
    link: "/zh/guide/external-harnesses/background",
    badge: "Daemon 与网关",
  },
];
</script>

# 外部引擎集成

ZettCode 允许你在同一个终端界面、后台 daemon 与网页网关 Bot 中直接驱动 **Claude Code**、**Codex** 与 **Antigravity CLI（AGY）**，共用原生 ZettCode 会话的本地历史与多智能体通信体系。

每个外部引擎继续沿用自身的登录态、模型目录、工具集与原生恢复机制；ZettCode 负责提供统一的终端交互、本地历史记录、审批/提问面板、网关 Bot 管理与跨会话消息互通。

<DocCards :items="cards" :columns="2" />

## 能力矩阵

| 能力 | Claude Code | Codex | Antigravity CLI (AGY) |
| --- | --- | --- | --- |
| 终端前台会话（`/model`） | 支持 | 支持 | macOS / Linux |
| 后台 daemon（`--harness`） | `claude-code` | `codex`（macOS / Linux） | `agy`（macOS / Linux） |
| 网页网关 Bot（**新建机器人 → 后端**） | 内置 | 内置（macOS / Linux） | 内置（macOS / Linux） |
| 遥测（token、缓存、上下文、速度、调用次数） | token、缓存、上下文、速度、调用次数 | token、缓存、上下文、速度（无调用次数） | 仅上下文 |
| 原生 `/` 命令与 `@` 补全 | 实时 + 按需发现 | `/compact` + `@skill` 发现 | ACP `available_commands_update` |
| 推理强度（`/effort`） | 由引擎管理 | 按目录动态提供 | 按目录动态提供 |
| 本地审批与结构化提问 | 工具/shell/文件 + `AskUserQuestion` | 提权审批 + Plan 提问 | 审批 + 结构化提问 |
| 会话恢复（`/resume`） | 本地历史 + 引擎续接 | 本地历史 + Thread 续接 | 本地历史 + 引擎续接 |
| 会话通信（`@session` / `#group`） | 支持 | 支持 | 支持 |

## 前置准备

ZettCode 不会代为登录第三方引擎，也不会把你的 ZettCode API Key 传给外部引擎：

- **Claude Code**：在本地安装并完成 Claude Code 登录配置。
- **Codex**：配置本地 Codex 服务商（ChatGPT 登录或本地 Responses API 服务商）；ZettCode 不会执行 `codex login`。
- **Antigravity CLI（AGY）**：在 macOS 或 Linux 安装 Antigravity CLI（ACP v1；建议 1.6.4 及以上），使用 `agy` 完成登录，并确保 `agy` 位于 `PATH` 或 `~/.local/bin/agy`。

兼容性按协议与能力协商，而不是绑定某个固定的厂商版本。AGY 适配器接受任何报告了 agent 版本的 ACP v1 引擎（已在 1.5.30 与 1.6.4 上验证），Claude Code 适配器使用 `claude-agent-sdk` 0.2.x 系列，Codex 适配器接受 `openai-codex` 0.174 至 0.199。协议与版本范围内的新版本无需 ZettCode 发布即可使用；不支持的协议版本、未知的审批结构或新的不兼容数据格式会按拒绝处理，而不会放宽权限。

## 下一步

- [前台会话与命令适配](/zh/guide/external-harnesses/foreground) — 在 `/model` 中切换引擎、使用各自 `/` 与 `@` 补全及模式控制。
- [后台托管与网关 Bot](/zh/guide/external-harnesses/background) — 启动外部引擎 daemon 与网页网关 Bot。
- [上下文与用量](/zh/guide/config/context-and-usage#external-harnesses) — 各引擎上报的 token、缓存、速度与调用次数的口径。
- [审批与安全沙箱](/zh/guide/terminal/approvals) — 了解前台审批面板与后台 **Needs you** 审批机制。

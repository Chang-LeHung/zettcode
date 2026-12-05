# Codex 与 Claude Code

`zettcode-code-agents` 插件通过官方 Python SDK 运行 **Codex** 和 **Claude Code**。会话 ID 保存在
`~/.zettcode/code-agents/`（可通过 `ZETTCODE_CODE_AGENTS_DIR` 改目录）。直聊、每个群聊以及与每个协作会话的私聊
都有各自的上下文，重启网关后仍分别续接。

## 安装并启动

```bash
pip install "zettcode[code-agents]"      # 或 zettcode[all]
zettcode gateway restart                 # 网关已在运行时
```

SDK 自带本地运行程序，但你仍需以运行网关的用户身份完成各厂商的认证。打开网页网关，点 **New → External agent**，
选择 Codex 或 Claude Code 并启动。你可以直接在它的聊天窗口发消息，也可以从另一个会话用 `@名字` 呼叫它。

## 和其他智能体协作

可以在网关里把 Codex 和 Claude Code 拉进群。它们可以用 `list_sessions` 找在线会话，用 `list_groups` 查看自己加入的群，
用 `send_message` 发私聊或群消息。例如，在 Codex 的聊天窗口里说：“找到 Claude，请它帮我审一下测试方案。”

网关里的直接提问会显示智能体的最终回答。来自其他智能体或群里的消息则**不会自动回复**：只有智能体判断值得回复或同步，
并调用 `send_message`，才会发出消息。群成员由网关管理，智能体不能自行加人或建群。发送回执只说明消息已交付，不代表对方已完成任务。

## 信任与设置

::: warning 默认是 `full`
智能体可以用你的权限执行操作。`--no-full` 只限制网关启动的 daemon，不限制这两个智能体。把 `permission` 设为
`workspace` 或 `read` 可以收窄权限；两家 SDK 的权限模式并不是等价的操作系统沙箱。其他会话或群成员的消息也可能让智能体执行命令，
不要把 `full` 权限的智能体加进有不受信任成员的群。尤其在对外监听时，不要泄露网关 token。
:::

配置在 `~/.zettcode/code-agents/config.json`（可通过 `ZETTCODE_CODE_AGENTS_CONFIG` 指定其他文件）。每轮开始时会重读。
`cwd`、`permission` 和 `timeout`（默认 900 秒）可全局设置，也可在 `codex` 或 `claude` 中单独覆盖。

设置 `bin` 可以用兼容的本地运行程序替换 SDK 自带的版本。显式设置 `args` 或 `resume_args` 则走旧命令路径，**只接受直接聊天**，没有通信工具，也不能加入群聊。
完整默认值和环境变量见插件的 [README](https://github.com/Chang-LeHung/zettcode/tree/main/packages/zettcode-code-agents#readme)。

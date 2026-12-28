# 会话消息与群聊

同一台机器上的多个 ZettCode 会话——交互终端、后台 daemon 与网关机器人——通过本地 session broker 互相发现并收发文本消息。所有流量均不出本机。

## 会话名称

每个已连接会话都会注册一个 `@handle`：

1. 优先取会话标题（`Fix the parser` → `fix-the-parser`）。
2. 否则取工作区目录名。
3. 否则为 `session-<ID 后 6 位>`。

重名会话会追加 ID 末尾字符；首次回复生成标题后会更新 handle。你自己的 handle 显示在终端标题栏旁。

在输入框键入 `@` 打开会话选择器，查看各会话的主题、忙碌状态和工作区。搜索按 handle、标题、目录和 ID 前缀匹配（handle 优先）。

## 发送消息

```text
❯ @fix-the-parser 检查一下 tokenizer 现在还能正确处理 tab 吗？
```

`@名称` 是传给当前会话模型的引用，由模型自行调用 `send_message`——终端不会绕过模型直接发送。调用会单独占一行，展示收件人与投递状态（`Delivered to …`、`queued` 或失败原因）。

- 仅支持纯文本，单条上限 32,000 字符。
- 不存在的 `@名称` 当作普通文本处理，不触发消息机制。

## 接收消息（`steer` 与 `followup`）

收到的消息以内联不同颜色显示，顶部标明发送方会话及其来源（agent 或用户）。接收方模型将其视作同事请求，结合你的既有要求权衡处理，不会仅凭他人消息执行破坏性操作。

- **空闲会话：** 立即开启新回合（未按回车也会消耗 token）。如不希望自动响应，请关闭会话消息。
- **忙碌会话：**
  - `steer`（默认）：注入正在运行的回合，使 agent 立即调整方向。若无法转向（如命令执行中或达到转向次数上限），则降级为 `followup` 并回报 `queued`。
  - `followup`：排队等待当前回合结束。
- **缓冲：** 单个会话内最多排队 64 条；超出后由 broker 为每个会话最多暂存 500 条，有空位再投递。

回复只显示在接收方会话中，除非对方模型主动调用 `send_message` 回传。

## 群聊 {#group-chats}

群聊是一组命名会话，写作 `#名称`。向 `#名称` 发消息会投递给其余所有在线成员，并附带所属群名。

- 使用模型的 `manage_group` 工具，或在[网页网关](/zh/guide/multi-agent/gateway)的 **会话 → 新建群组** 中创建和管理群。
- 普通 broker 会话必须先入群才能读群历史或调整成员。网关可先预览群历史，但发言前仍需加入。
- 非网关机器人的普通会话同样可以入群。离线成员收不到群消息；在线但忙碌的成员会在当前回合结束后作为排队消息处理。

![在网关创建群聊并收到回复](/demo/group.gif)

**上限：** 每群 64 个会话、每会话最多加入 20 个群、本机最多 200 个群。

## 模型消息工具

| 工具 | 用途 |
| --- | --- |
| `list_sessions` | 列出其他在线会话及当前会话所在的群。 |
| `send_message` | 向会话或群发送文本（`mode` 为 `steer` 或 `followup`）。送达或入队即返回，不等待回复。 |
| `message_history` | 读取与某会话或某群的持久化消息历史（仅限自身对话和所在群）。 |
| `manage_group` | 建群、删群、退群或增删成员。 |

终端旁问（`/btw`）只能读取和搜索工作区文件，不提供会话消息工具。为防止 agent 之间死循环，broker 记录消息跳数并拦截第 13 跳。

## 从脚本与 CI 发送

本地 broker 运行时，无需启动 agent 即可发消息：

```bash
zettcode message send --to @fix-the-parser --text '构建失败了。'
zettcode message send --to self --text '后台构建已完成。'
zettcode message send --group '#release' --text '构建已通过。' --mode followup
```

- 发送者标识为外部来源 **ZettCode CLI**（无 `--from` 选项）。
- `--to self` 会从 shell 子进程继承的 `ZETTCODE_SESSION_ID` 精确投递到当前 ZettCode 会话，方便后台命令跑完后主动通知当前会话。
- 默认模式为 `followup`；传 `--mode steer` 可打断或引导忙碌中的 agent。
- 群发会以临时 CLI 身份加入已有群、发一条消息后退出，不会新建群。
- 输出单条 JSON 回执。退出码 `0` 表示至少一位接收者已接单（群回执分列 `delivered` 与 `failed`）；退出码 `1` 附带 `error` 和 `reason`。若发送成功但清理临时成员失败，回执含 `cleanup_warning`，切勿为此重发。

能读取 `~/.zettcode/broker/broker.json`（`127.0.0.1` 的 `port` 与 `token`）的程序也可携带 `Authorization: Bearer <token>` 直接调用 `GET /sessions` 和 `POST /messages`。使用 [Python SDK](/zh/sdk/) 时可直接调用 `client.deliver("...", mode="followup")`，无需经过 broker。

## 本地 broker 基础与限制

- **作用范围：** 仅限同机、同系统用户（`127.0.0.1`）。
- **字符清理：** 展示到终端前会剥离转义序列和控制字符。
- **速率限制：** 单会话每分钟最多 20 条。
- **权限隔离：** 收到消息绝不会提升接收方 agent 的权限。
- **历史存储：** 保存在 `~/.zettcode/broker/broker.db`；停止 broker 后删除该文件即可清空。
- **故障恢复：** broker 卡死时运行 `zettcode broker restart`，已连接会话会自动重连。

在 `~/.zettcode/config.toml` 中全局禁用会话消息：

```toml
[sessions]
enabled = false
```

## 前台外部 harness

Claude Code 和 Codex 的前台会话默认不接入 broker。在 `~/.zettcode/config.toml` 中显式开启并重启 ZettCode：

```toml
[sessions]
trusted_foreground_harnesses = ["agy", "claude-code", "codex"]
```

仅在你信任本机 broker 发送方时开启：来信会在现有权限下无需按键直接启动新回合（审批与提问仍留在本地终端）。

- 发出首条本地提示词，或恢复自带消息工具的会话后，该会话才可接收消息。
- Codex 必须在首次提问前开启——已有线程恢复时无法补加消息工具。Codex 仅提供 `list_sessions`、`list_groups` 与 `send_message`。
- 排队消息逐条单独执行回合，不支持 `steer` 和图片。移出 `"agy"` 可关闭 Antigravity 消息；设 `enabled = false` 可关闭整个 broker 连接。

## 下一步

- [网页网关](/zh/guide/multi-agent/gateway#the-graph)：查看实时会话流量图并回放历史。
- [后台 agent](/zh/guide/multi-agent/daemons)：运行可随时通信的无头会话。
- [Swarm 任务组](/zh/guide/multi-agent/swarm)：通过群聊编排多名后台 worker。

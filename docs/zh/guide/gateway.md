# 网页网关

`zettcode gateway` 为这台机器上的 daemon、会话和群提供一个网页。它是一个页面，不是 agent：终端留在代码所在的地方，
页面跟着你走，手机上也行。

## 运行

```sh
zettcode gateway                 # 在前台运行，Ctrl-C 结束
zettcode gateway start           # 转入后台，打印地址
zettcode gateway stop            # 停掉正在运行的那个
zettcode gateway restart         # 先停，再启动
zettcode restart all             # broker 和 gateway 按正确顺序一起重启（还有 start、stop，也可以只写 broker 或 gateway）
```

默认监听 `127.0.0.1:8765`；`--port` 和 `--host` 可以改。`start` 把输出写进 `~/.zettcode/gateway`（或 `--directory`）
下的 `gateway.log`，等页面能访问才返回。`restart` 沿用正在运行那个网关的设置，除非你带上参数。

## 登录与权限

| 设置 | 作用 |
| --- | --- |
| 不给 `--token` | 没有登录，页面只监听本机。 |
| `--token`、`$ZETTCODE_GATEWAY_TOKEN` | 要你输入一次这个 token，之后保留 cookie。 |
| `--host 0.0.0.0` | 必须有 token。页面是明文 HTTP：请放在 TLS 后面。 |
| `--read-token` | 第二个 token：可以查看，但不能修改。必须同时配置一个完整访问权限的 token。 |
| `-r`、`--root` | 限定 daemon 可以在哪些目录里启动。 |
| `--no-full` | 禁止以 `full` shell 级别启动 daemon，也禁止启动网关创建的厂商机器人（Codex、Claude Code 和 Gemini）。 |

只读 token 交给只需要看、不需要操控的人。桌面端和安卓端在网关自己的 origin 上加载这个页面，不需要额外设置。

## 页面能做什么

- **会话**显示机器人私聊和群聊。点**新建机器人**，填写名称并选择模型。需要访问本地文件的后端还要求选择工作区，并可设置 shell 权限。
  **系统提示词**选填，用来指定机器人在整个会话中应遵循的指令；留空则不添加额外指令。提示词在创建时确定，暂不支持修改。
  创建机器人后，再到会话中发送第一条消息。机器人由后台 daemon 运行。有了对话之后，停止再启动也会保留历史。
  对 ZettCode 机器人，选择 **Shell 权限 → 先审批** 后，每条命令都要在连接到同一 broker 的[终端 `/inbox`](/zh/guide/daemons#daemon-choices) 中审批。
  网关不能审批。批准的命令只运行一次，不经过沙箱；没有符合条件的审批端时，命令会被拒绝。默认仍为**沙箱**，**重启**会沿用保存的 shell 级别。
- **关系图**仍能看到其他会话及其消息。已有会话和 daemon 不会自动变成机器人，仍可从终端访问。
- 如果 ZettCode 机器人的模型能读图，聊天时可以附带图片：每条最多四张，每张 4 MiB、合计 8 MiB。Codex、Claude Code 和 Gemini 机器人只接收文本。broker 不保存图片，历史里只记这条消息带过图。
- **配置 → 模型**增加、编辑、删除 `~/.zettcode/config.toml` 里的模型，和 `/config` 一样。API 密钥只写不读：
  页面从不显示已保存的密钥。
- **日志**把 daemon 的日志按回合和工具列出来，可以只看工具或只看问题。
- **[关系图](#the-graph)**显示会话之间的实时消息，也可以回放历史。
- **仪表盘**从已保存的会话汇总请求数、token 用量和缓存命中率。Daemons 页还显示上下文占用；群聊里可以查看群的用量，也能重启已停止的 daemon。

外部机器人的**模型**列表由厂商 SDK 提供。Codex 和 Claude Code 列出本机运行时的选项；Gemini 使用网关配置的密钥查询 Google API。Codex 和 Claude Code 选**默认**时使用本机厂商配置；选择具体模型只覆盖当前机器人。列表中的模型仍可能受账号权限或配额限制。Claude Code 机器人只加载用户级设置，不加载工作区的 `CLAUDE.md` 或项目设置；如需指定机器人遵循的指令，请填写**系统提示词**。

## 使用 Gemini

在 **新建机器人 → 后端** 中选择 **Gemini**。在网关进程的环境中设置 `GEMINI_API_KEY` 或 `GOOGLE_API_KEY`；如果网关已启动，设置后重启网关。**模型**选**默认**时使用 `gemini-3.5-flash-lite`，也可以从列表中选择其他 Gemini 文本模型。

Gemini 通过 Google 的 Python SDK 运行，不使用 Gemini CLI。它能在私聊和群聊中回复文本，但不能读文件、调用工具或执行命令。创建时无需选择工作区。重启后仍能查看聊天记录，但模型的近期对话上下文只保留到机器人停止为止。与其他厂商后端一样，网关以 `--no-full` 启动时不能使用 Gemini。

## 把机器人加入群聊

建群时可以选择在线机器人，也可以打开群成员列表点 **邀请**。Codex 和 Claude Code 机器人会处理你从所属网关发出的群消息，
并自行决定是否在群里回复。其他机器人的群消息不会触发它们运行。Claude Code 的 **只读** 权限使用计划模式：可以回复私聊，
但不能调用消息工具在群里回复。如果需要群聊回复，请在创建 Claude Code 机器人时选择 **工作区** 权限。
Gemini 会回复从所属网关发出的群消息，不会回复其他机器人。停止机器人不会让它退群；要移除它，请在群成员列表里操作。

## 网关重启后

网关会尝试恢复此前成功启动且未手动停止的厂商机器人，重新检查启动权限，并为 Codex 和 Claude Code 检查工作区。失败后不会一直重试。
如果机器人仍离线，请解决问题后在私聊中点 **重启**。自动恢复功能上线前创建的机器人需要先手动重启一次；手动停止的机器人不会自动上线。

## 修复机器人登记文件 {#recover-the-role-registry}

网关把机器人的会话 ID 记在自己的 `roles.json` 里，默认在 `~/.zettcode/gateway`，也可以用 `--directory` 指定目录。
文件为空或不存在时，网关没有已登记的机器人；文件格式损坏时，修好之前不能创建机器人。不要从 daemon 列表、关系图或旧的外部智能体名册抄 ID 进去。旧版网关不能读取包含 Gemini 机器人的登记文件；降级前请先备份登记文件并移除 Gemini 登记。

如果机器人的 daemon 记录已经不在了，有写权限的 `DELETE /api/daemons/{id}` 请求可以移除这个 ID，**但该 ID 必须已登记在本网关**。
这时接口不会删除保存的对话。如果 daemon 记录还在，这就是普通的 daemon 删除操作，可能永久删除对话，并不只是取消登记。
不属于本网关的 ID 会被拒绝。

如果删除成功，但页面提示登记文件没能更新，先停掉网关（后台用 `zettcode gateway stop`，前台用 Ctrl-C）。备份 `roles.json`，
然后只从 JSON 数组中移除与提示中的 ID 对应的条目，其他条目不要动。文件要保持为有效的 JSON，没有条目就写成 `[]`。改完用同一个目录重新启动网关。
不要在网关运行时编辑这个文件。

如果新 daemon 已经启动、但机器人没能登记，错误会给出 daemon 的 ID。没能停下时，按提示运行 `zettcode daemon stop <id> --force`。
如果该 ID 还留有一条已停止的 daemon 记录，可以用 `zettcode daemon kill <id>` 清掉记录，保留对话；不要用 `daemon delete`。
修好登记文件并重启网关之后，再尝试创建机器人。

## 关系图 {#the-graph}

![网关中的关系图，显示会话与群之间的实时消息](/demo/graph.gif)

圆点是会话；带 `#名字` 的轮廓圈出同一群组的成员；移动的标记是一条正在发往收件人的消息。

悬停在圆点上可以看标题、工作区和所在的群，悬停在连线上看两个会话的往来，悬停在移动的标记上看消息内容。也可以用 `Tab` 聚焦节点。点 **Live messages** 中的一条消息即可回放。

**Replay** 只回放历史，不重新发送消息。默认跳过空闲时段，所选时段最多保留最新的 20,000 条消息。用 **Back to live** 回到实时视图。

## 监控

`GET /metrics` 以 Prometheus 的文本格式返回指标，可以接仪表盘或告警；只读 token 就够用。
网关还会在自己的目录里往 `audit.jsonl` 追加一行 JSON，记录每次登录、每次被拒的尝试和每次修改：时间、token 种类、
地址、路由和结果，从不记录 token 或消息正文。文件到 5 MB 就轮转。

## 下一步

- [会话之间互发消息](/zh/guide/messaging)：消息、群和 broker。
- [后台 agent](/zh/guide/daemons)：daemon 是什么。
- [桌面端与手机端](/zh/guide/app)：把网关放进一个窗口或一台手机。

# 后台 agent

daemon 是一个没人守在键盘前的会话。它在你关掉终端后仍在自己的工作目录里工作，你用发消息的方式联系它。
适合那些该在你旁边发生、而不是挡在你前面的活：一个读 diff 的评审者，一个在你继续写代码时跑失败测试的探索者。

## 在对话里交付任务 {#delegate-from-the-conversation}

```text
/daemon 实现缓存并补回归测试
```

`/daemon` 是 `/bgagent` 的别名，后面写的是任务，例如 `/daemon 列出失败的测试`。如果要查看 daemon 列表，
在对话里用 `/hub`，或者在 shell 里运行 `zettcode daemon list`。
终端和服务器的命令 API 都支持这两种写法；会话记录和用法提示统一显示 `/bgagent`。当前 agent 会在会话的工作目录里
启动一个有名字的 daemon，把任务、相关上下文和验收要求发给它。交付后告诉你名字和会话 ID，不等它做完；daemon
之后会发回结果或说明阻碍。用 `/hub` 看进度，或者 `@` 它的名字继续提要求。

交办时，`full` 和 `safe` 保持不变，`ask` 转为 `safe`，这样 daemon 不需要等收件箱里的审批也能工作。
`deny` 下拒绝启动；不写任务就显示用法，不开启一轮请求。当前请求还在跑时，`/daemon` 排队等轮到它。

命令本身只生成提示词，不启动进程，交付由当前 agent 执行。启动或发送失败时说明原因，不把失败说成已经开工。
它也不会自动另开 worktree；需要隔离改动时，把这个要求写进任务。

## 浏览会话树 {#browse-the-session-tree}

在终端输入 `/tree`，或在 shell 里运行 `zettcode daemon tree`。默认的 **Active** 列出同一个 broker 上的在线会话和
本机仍在运行的 daemon，不限工作区。为了看清它们的来路，树也会保留路径上的离线祖先；找不到的父会话标为未知，
不会按名字猜测。

按 Tab 或 Shift+Tab 在 **Active** 和 **All** 之间切换；**All** 还会列出本机索引里的历史会话。上方会统计会话数，
也会显示有多少行被折叠。用 ↑/↓ 移动光标，←/→ 或 Enter 折叠、展开单个分支，Esc 退出。Shift+← 折叠选中的整棵子树，
Shift+→ 展开它，包括只在 **All** 里显示的历史后代。`*` 标的是当前会话，不是光标所在行；分支线里的 `…` 表示省略了部分祖先层级。

终端够宽时会显示 `STATE`、已上报的 `MODEL`（有空间时附上推理档位）和 `WORKSPACE`。按 `i` 查看所选行的完整会话 ID、
父 ID、工作区、harness，以及已有的模型和用量信息。按 Esc 回到刚才那一行。没有记录的值不会从会话名或对话里猜出来。

重新打开 `/tree` 会读取新的快照。如果读不到 broker 的在线名单，树仍会显示本地记录并说明原因。原因显示不全时，按 `b` 查看完整说明。
此时，无法确认是否在线的历史会话标为 **unseen**，而不是 **offline**。CLI 可加 `--all` 查看历史，`--json` 输出带深度和父 ID 的平铺数据，或用
`--current SESSION` 标记一个完整会话 ID；CLI 不会猜哪个会话是你。

在线的 daemon 也可以用同一个 `spawn --parent-session-id` 选项关联自己的子 daemon。树只供浏览，不启动 daemon，
不改权限，也不是 `/hub` 的消息 Graph。旧会话如果没把父 ID 写入索引，且没有 daemon 记录补足，仍可列出会话，
但不会为了补这条边去扫描对话记录。

## 起一个

```bash
zettcode daemon spawn --name builder --title "tool builder" --permission safe
```

它会打印 session id。`spawn` 一返回，daemon 就能收到消息。

| 选项 | 作用 |
| --- | --- |
| `-w DIR` | 在哪个目录工作（默认当前目录）。 |
| `--model NAME` | 用 `zettcode daemon model` 列出的模型（默认配置里的第一个）。 |
| `--effort LEVEL` | 推理级别（默认取模型接受范围的中点）。 |
| `--compact PERCENT` | 上下文达到模型窗口的这个比例时自动压缩，例如 `--compact 60` 或 `--compact 60%`。支持大于 0、不超过 100 的百分比。不传则沿用模型配置的 `compact_percent`；覆盖不修改配置文件，也不随重启保留；恢复时若要继续覆盖，请再次传入 `--compact`。 |
| `-n`、`--name LABEL` | 给 `daemon list` 看的标签。 |
| `--title TEXT` | 会话的名字；不给就由它第一次回答后自己起。 |
| `--system TEXT` | 设定角色的 system prompt，会加在它每次请求的 system prompt 里（默认没有）。 |
| `--permission LEVEL` | `deny`、`ask`、`safe` 或 `full`（新 daemon 的默认值）。恢复已有记录的 daemon 时，不传则沿用保存的级别。 |
| `--resume SESSION` | 接着一个已存会话，而不是从空会话开始。 |
| `--parent-session-id SESSION` | 可选，记录父会话。填写在线会话的完整 ID。 |
| `--json` | 把同样的信息打成 JSON。 |

`daemon list` 会显示记录的父会话。只有首次关联时才要求父会话在线；恢复 daemon 时，即使父会话已离线也会保留关联。
这个关联不影响消息投递，父会话退出也不会自动停止 daemon。在 ZettCode 会话的 shell 里，`self` 表示当前这次调用的精确会话；
它从 `ZETTCODE_SESSION_ID` 读取，不会根据目录或别的会话来猜。

启动原生 daemon 前，先选好 shell 级别：

- `ask`：每条 shell 命令都要在[实时收件箱](#daemon-choices)审批。批准后，该命令以你的权限运行一次，不经过沙箱。
  如果希望命令始终在沙箱内运行，用 `safe`。
- `full`（新 daemon 的默认值）：每条命令都以你的权限运行，没有沙箱，网络可用。只在你愿意把 shell 交给它的工作区里用。
- `safe`：每条命令都在沙箱里跑，只能写工作区和临时目录；网络跟 `[shell] network` 走（默认关闭）。
  `pip install --user`、SSH 推代码和 `gh` 都会失败。
- `deny`：完全不给 shell，它只读文件、改文件、说话。

ZettCode daemon 的对话就是一个普通的已存会话。`daemon kill` 之后可以用 `zettcode resume <id>` 接着手动聊。

## 启动 Claude Code daemon

```bash
pip install zettcode
zettcode daemon spawn --harness claude-code --name claude
```

不传 `--harness` 仍默认使用 `zettcode`。`claude-code` 通过 Claude Agent SDK 运行，沿用 Claude Code 自己的登录和会话存储。
`--model` 接受 Claude 的模型名，不传则用 Claude Code 的默认模型。新 daemon 默认使用 Claude Code 自己的 **Auto**
权限模式（`--permission auto`），不是 ZettCode 的 `full`。内置工具、设置、指令、技能和配置的 MCP 服务器都由
Claude Code 及其 SDK 管理，ZettCode 只额外提供 broker 消息和群组工具。如果 SDK 启动时不能确认 Auto，daemon 会拒绝
启动，不会改用其他模式。只在信任的工作区使用 Auto；Claude 可以不经 ZettCode 询问就执行它允许的操作。若只需要
broker 工具及内置提问桥接，请指定 `--permission deny`；它不启用 Claude 的 shell、文件工具和工作区设置。
ZettCode 的推理级别和压缩设置不适用。

两种 harness 可以互发消息，`/hub` 会显示类型。Claude Code 忙时，`followup` 排队；`steer` 打断当前轮，等它结束后，
在同一个会话里优先处理新消息。打断不会撤销已经完成的操作。

停止后用 `zettcode daemon spawn --resume <id>` 可以接着运行。daemon 记录会记住 harness 类型和权限模式，
原先保存的 `deny` 也不会改变。如需更改模式，先停止 daemon，再在 `--resume` 时指定 `--permission auto` 或 `--permission deny`。
ZettCode 也会在本地保存一份可见的对话历史，与 Claude Code 用于恢复的数据分开。其中包括工具参数和文本结果，可能含有敏感信息。
它还会记下每轮汇报的模型，并在 daemon 记录和会话树里显示；这个值只用于显示，不用来选择恢复时运行的模型。ZettCode 会传
`--model` 指定的模型，没有就传 daemon 原先保存的请求；两者都没有时，由厂商自己选。
没有记录到结果的调用只表示结果未确认，不代表操作已撤销。删除 daemon 记录不会删除这两份历史。
在 `/hub` 的 **Daemons** 或 **Subagents** 页选中外部 daemon，按 `h` 可查看本地历史，不会启动或恢复会话。
用滚轮或方向键浏览，点击工具行可展开或折叠。到顶部后继续向上滚动可加载更早的记录，按 Esc 返回。
`zettcode resume` 仍不能打开外部会话。
ZettCode 为每个会话保存一份 `events.jsonl` 日志和一个元数据文件，放在 `~/.zettcode/daemon/external-history/` 下；
如果设置了 `$ZETTCODE_DAEMON_DIR`，就放在其下的 `external-history/`。请保留这两个文件：ZettCode 用它们判断
Claude 的对话记录是否丢失。如果本地日志丢失但元数据还在，ZettCode 不会重建日志：请从备份恢复日志，或不带恢复参数启动新的 daemon。如果 ZettCode 的本地历史和 Claude 的对话记录都被删除，恢复时可能会从空白上下文开始。

## 启动 Codex daemon

```sh
zettcode daemon spawn --harness codex --name codex
zettcode daemon stop <id>
zettcode daemon spawn --resume <id>
```

Codex daemon 支持 macOS 和 Linux。Windows 还不能保证停止 daemon 时一并关闭其 Codex 进程，暂不支持此用法。

沿用[终端 Codex](./models#use-codex-in-the-terminal)的凭据。不传 `--model` 时用 Codex 的默认模型；
要指定模型，请传不带 `codex:` 前缀的模型 ID。Codex daemon 通过 broker 接收文本，在一对一聊天里回复。
`followup` 会排队；`steer` 会先中断当前轮，待其结束后再处理新消息。

在支持的平台上，新建 Codex daemon 默认使用 `workspace-write`。若只需沙箱内普通读取，用 `--permission read-only`；该模式不允许写入、沙箱内联网或权限升级。
`workspace-write` 允许普通的工作区编辑，符合条件的命令升级请求会进入[收件箱](#daemon-choices)。
选 **Allow once** 只允许所显示的完整命令在所显示的工作目录中脱离正常沙箱运行一次；沙箱内的普通操作
不需要审批。沙箱内联网仍关闭；额外权限、持久规则、网络授权和文件变更审批不会当作一次性请求提交给你。
生效的 Codex 配置层里有 `.rules` 文件时，daemon 会拒绝以 `workspace-write` 启动，以免已有规则绕过人工审批。请使用不带规则的
Codex 配置；ZettCode 不会改动已有规则。

`--collaboration-mode plan` 与沙箱级别独立。即使使用 `read-only`，Plan 中原生的非秘密、阻塞式问题也会进入[收件箱](#daemon-choices)。
Default 不开启实验性的问答功能。停止后恢复可修改这两项设置；不传参数则保留记录中的值。

```sh
zettcode daemon spawn --harness codex --permission workspace-write --collaboration-mode plan
```

你也可以让新建的 Codex daemon 主动向 `@session` 或 `#group` 发消息。它以自己的会话身份调用 `list_sessions`、
`list_groups` 和 `send_message`。群发前，先通过网关或已有成员把它加入群；它只能向自己所在的群发消息。
普通的最终回复不会广播到群。这三个工具不授予管理群、收件箱审批或沙箱内联网的权限。

在 `/hub` 的 **Daemons** 页选中 Codex daemon，按 `h` 可查看本地历史，不会启动 Codex。停止后恢复会保留
本地 ID；已有消息时会恢复原 Codex 线程，找不到线程会报错，不会新开对话。从未收到消息则没有厂商历史需要恢复。
在主动消息功能上线前就已经使用过的线程，仍会原样恢复，不会补加发消息工具；要用这三个工具，请启动新的 daemon。

同时指定 `--model` 和 `--effort`，可以选择 Codex 模型目录支持的档位。要改档位，停止后用新的 `--effort` 恢复；
Codex 确认该档位之后，daemon 才会接收消息。

### 在收件箱里询问实时选项 {#daemon-choices}

ZettCode、Claude Code 或 Plan 模式下的 Codex daemon 提出实时问题时，可以在连接到同一会话 broker 的任一 ZettCode 终端打开 `/inbox`。启用了会话消息的普通 `zettcode` 交互终端默认与 daemon 使用同一个账号下的 broker，
即使工作目录不同也一样。如果设置了 `ZETTCODE_BROKER_DIR`（例如为了隔离 tmux 里的测试），两个进程必须使用同一个值；
连到另一个 broker 的终端看不到请求。

在实时问题上按 `Enter`，即可同时看到题目和回答控件。收件箱会显示能查到的来源 handle、标题、模型和 harness；名册里找不到来源时，
则显示会话 ID。题目较长时用 `PgUp` / `PgDn` 翻页，用方向键选择选项；支持自定义答案时，可以输入或粘贴文字。
`Tab` 在选项和输入框之间切换，`Enter` 提交，`Esc` 返回而不提交。遇到多选题，用 `↑` / `↓` 移动，按 `Space` 勾选或取消勾选，
在选项列表中按 `Enter` 提交勾选的选项。想改用自定义答案时，按 `Tab` 切到输入框，输入或粘贴后按 `Enter`，不用加前缀。
如果 ZettCode 多选题有超过 12 个选项，或选项文字超过 100 个字符，建议选项可能会列在题目里，只提供输入框供作答。
Claude 一次提出多道题时，收件箱会逐题显示；暂不支持预览和专用的文本、数字输入控件。不需要额外的参数或凭据。
broker 收到第一份合规的提交后会收起该题。在聊天里打字不会回答请求。

如果没有终端订阅、最后一个订阅者断开，或者 daemon 在等待时接收了新消息，请求会结束，不会提交答案。
中途撤回的一组问题不会向 Claude 提交部分答案。普通问题和答案不会存进收件箱，也不授予工具权限。
原生 daemon 用 `--permission ask` 启动后，待审批的 shell 命令会作为 **Tool approval** 出现在 `/inbox` 里。
Claude Code 在 Auto 模式下通过 SDK 发来的工具权限请求也用同一个审批页。按 `Enter` 直接打开，核对请求来源和完整范围；审批
原生 shell 命令时，核对完整命令和工作目录，引号中的字符串会保留空格和特殊字符。再选 **Deny**（拒绝）或 **Allow once**（仅允许这一次）。
请求较长时，用 `PgUp` 和 `PgDn` 翻页；只有完整范围都显示过之后才能批准。按 `Esc` 返回收件箱，不提交决定。
允许一次不会更改 shell 级别、改写 Claude 的权限规则或批准后续调用。ZettCode 不设回答时限。
即使模型并行发起多个命令，原生 daemon 也会逐条审批，每条命令都需要单独回答。
没有订阅者或最后一个订阅者断开时，请求会被拒绝。等待实时选项的回答时，如果 daemon 接收了新消息（包括 `followup`），
它会撤回该请求，并拒绝这一轮后续的 shell 审批。旧一轮结束后才会开始下一轮。
可在 `/hub` 中重启原生 `ask` daemon，也可运行 `zettcode daemon spawn --resume <id>`。
对于在[网关](/zh/guide/gateway)创建的 ZettCode 机器人，点击**重启**也会沿用保存的 shell 级别。

持有 broker token、直接使用协议的客户端也能查看和回答这些请求。选中的答案并不能证明是人输入的。

## 启动 Antigravity CLI daemon {#run-an-antigravity-cli-daemon}

```bash
zettcode daemon spawn --harness agy --permission auto --name reviewer
```

使用和[前台 AGY](./models#use-antigravity-cli-in-the-terminal) 相同的 AGY 1.5.30 安装及本机登录状态。
新建 AGY daemon 必须明确指定 `--permission auto`。这是 AGY 自己的 Auto 模式，不是 ZettCode 的 shell 级别：
AGY 可以不经 ZettCode 询问就调用工具。可用 `--model` 指定供应商的模型 ID，也可用 `--effort` 指定其推理级别。
如果 AGY 未提供或未确认所选设置，daemon 会拒绝启动。

AGY 发来原生结构化提问或工具审批时，在已连接的 ZettCode 终端打开 `/inbox`。审批前先读完供应商报告的范围，
再选 **Deny**（拒绝）或 **Allow once**（仅允许这一次）。中断或断开连接会撤回尚未回答的请求；无人监听时直接拒绝。
允许一次不会更改 Auto 模式，也不会批准后续调用。报告不足以作出判断时，请拒绝。

停止后可用 `zettcode daemon spawn --resume <id>` 恢复。ZettCode 会保留本地记录并续接原 AGY 会话，不会悄悄另开。
`--system` 角色在 AGY 创建会话时确定；要更换角色，请启动一个新的 AGY daemon。

## 给它一个角色

```bash
zettcode daemon spawn --name reviewer --permission safe \
  --system "你评审改动。你从不改文件：你按文件、按行号说出要改什么。"
```

`--system` 把这段文字加在 daemon 每轮回答的 system prompt 里（它派出的子 agent 用的是子 agent 自己的 prompt），于是
一个后台 agent 是评审者、另一个是构建者，不用在每条消息里再提醒一次。它属于这个 daemon，而不属于会话：`daemon list`
把它显示为 `role`，在同一个会话上的每次重启都会保留它——`daemon update --permission`、broker 重启、`/hub`、网关的
Restart——而 `zettcode resume <id>` 打开同一段对话时用的是平常的 prompt，没有这个角色。要换角色，停掉它再用它的会话重新起：

```bash
zettcode daemon stop <id>
zettcode daemon spawn --resume <id> --system "你负责构建。改完先跑测试，再宣布完成。"
```

## 用 `/swarm` 为任务开群 {#swarm}

```text
/swarm 评审这次改动，分别检查回归风险和测试覆盖缺口。不要改文件。
```

一个子任务直接交给 `/bgagent`；同一个目标能拆成几个独立子任务时，用 `/swarm`。当前会话担任队长：新建一个
[任务群](/zh/guide/messaging#群聊)，启动一到四个各有独立会话的原生 ZettCode daemon，在群里说明目标和计划分工，再逐个
私聊派单，不靠群广播让所有队友同时开工。派单后立即报告群名、队友 ID 和派发失败，不等任务做完。队友私聊回报结果
或阻塞，队长再汇总到群里和当前会话。不用预先配常驻机器人，也不用网关。

在可信工作区先运行 `/permission full`：队长需要在 shell 沙箱外启动 daemon，命令不会替你改变权限。队友用 `safe`，
共用工作树。提示词要求调研、评审不改文件，实施任务最多安排一名队友写入；这些是给模型的指令，不是只读沙箱，也不会
创建独立 Git worktree。

保持队长会话在线才能接收回报。这里没有持久任务板、自动超时或恢复。队长退出不会停止队友，任务结束后可以用
`zettcode daemon stop <id>` 停止它们。

### 与其他 coding agent 的团队模式对照

| 工具 | 怎么协作 |
| --- | --- |
| ZettCode `/swarm` | 一个任务一个群。队长明确派单和收结果；群聊记录进展，不负责调度。 |
| [Claude Code Agent Teams](https://code.claude.com/docs/en/agent-teams) | 队友能直接沟通，也能从带依赖关系的共享任务列表里认领工作。`/swarm` 没有共享任务板或自动认领。 |
| [Codex Multi-Agent](https://github.com/openai/codex/tree/main/codex-rs/core/src/tools/handlers/multi_agents_v2) | 父会话用专用工具启动子线程、发消息、等待或中断。`/swarm` 复用常规 daemon 和群聊工具，派完单就返回。 |
| [oh-my-claudecode `/team`](https://github.com/Yeachan-Heo/oh-my-claudecode/blob/main/skills/team/SKILL.md) | 有规划、执行、验证和限次修复阶段。`/swarm` 要求队长汇总证据，但不强制这些阶段，也不自动重试失败的子任务。 |

## 和它说话

在提示里用 `@` 点它的名字，或者由另一个会话的模型用 `send_message(to="<id>", message="...")` 发送。
在 shell 里，`zettcode daemon prompt <id> "..."` 不打开会话就发一条消息；daemon 不会回复 shell 发送者，
但这一轮会存在会话里。

daemon 一次处理一条消息。它忙的时候最多排 64 条，之后合成一轮跑，每条上面有一行说明是谁发的；超过 64 条时由 broker
保管，有空位再投递。它用 `send_message` 回答，所以问它的会话会把回答当成一条独立的消息收到。因超时、连接断开、
限流这类可能过去的原因为失败的一轮，会从断点重试，最多三次。

## 管理

| 命令 | 作用 |
| --- | --- |
| `zettcode daemon list` | 这台机器上的每个 daemon：状态、工作区、模型、上下文、shell。 |
| `zettcode daemon log <id>` | 它自己记的最后几行；`-n N` 指定行数。 |
| `zettcode daemon stop <id>` | 停掉它并保留记录（显示为 `dead`）；`spawn --resume` 可以再起。 |
| `zettcode daemon kill <id>` | 停掉它并删掉记录。会话留着。 |
| `zettcode daemon delete <id>` | 删掉记录**和**对话。无法撤销。 |
| `zettcode daemon update <id>` | 改 `--model`、`--effort`、`--name`、`--title` 或 `--permission`。 |
| `zettcode daemon model` | 列出 `spawn --model` 接受的模型；`--json` 给脚本用。 |

daemon 以其他方式退出（比如重启电脑、Ctrl-C）时，记录也会保留：它在 `daemon list` 和 `/hub` 的 Daemons 页里显示为 `dead`。
在网关创建的机器人也会留在**会话**列表中，有了对话之后就能在页面上重启。只有 `kill` 和 `delete` 会删掉 daemon 记录。

![`/hub` 的 Daemons 页：三个 daemon 的上下文大小、缓存命中率和其他信息](/screens/hub.svg)

在 `/hub` 中按 `Tab`，可以在 Graph、Sessions、Daemons、Subagents、History 之间切换。**Subagents** 只显示通过
`--parent-session-id` 明确关联到当前会话的 daemon，包括已经停止的。`CTX` 列显示最近一次测得的上下文 token 数；只有记录的模型窗口大于这个数时，才显示占比。
在 **Daemons** 和 **Subagents** 页，`→ 80%` 表示 daemon 上报的自动压缩阈值，不是上次压缩的时间。运行时用自己的估算值判断请求是否超过阈值；箭头左边是最近一次模型调用测得的用量。在测到这次调用之前，阈值写成提示 `— · compact at 80%`，因为从 `—` 拉出的箭头会被读成一次换算。窗口窄时保留 `CTX` 和 `CACHE`，把提示整段省略，而不是截短成另一个数字。按 `i` 在 **Auto-compact at** 里可以看到准确的 token 阈值。`--compact` 覆盖值也会反映在这里。阈值出现之前留下的原生记录显示 `Not reported`，不会替它猜一个值；外部 harness 的压缩策略本程序不读取，所以显示 `—`。

在 **Daemons** 和 **Subagents** 页，`MODEL` 列先写记录里的模型名，后面跟上这个进程最后上报的推理档位，例如 `GPT-6.2-sol · high`。这个档位是 daemon 实际运行的档位，不是别人请求切换的档位，也不是配置里的默认值；从没上报过的记录只显示模型名，**History** 页的行没有 daemon 记录，同样只显示模型名。窗口窄时把档位整段省略，而不是截成另一个档位的名字，模型名和它旁边的列优先保留。按 `i`，**Effort** 会单独占一行。

**Sessions**、**Daemons**、**Subagents** 和 **History** 中，原生会话的 `CACHE` 列与终端状态栏使用同一种缓存命中率：缓存读取 token 总数除以输入 token 总数（包括缓存读取和写入），只是显示精度不同。它统计当前选中的对话分支，而不是所有曾经写入的分支。工具循环里的每次模型调用和已记录的旁支提问都计入，切换模型也继续累计。压缩前的调用仍属于当前分支，但生成摘要的调用不计入。回退后不计入被放弃的分支；fork 只计入实际复制过去的回复。`0.00%` 表示测得零命中；没有输入或任一次计入的调用缺少缓存测量时，Hub 显示 `—`，状态栏不显示命中率。按 `i` 可以查看详情。

Hub 可以从旧的原生对话记录读取当前分支的计数，不改写记录。读取设有上限：特别大的记录可能显示 `—`，部分结果要等下次刷新才出现。不会从对话正文、旧的单次命中率或全会话累计值推算。原生 broker 对端不报告分支统计时显示 `—`。已停止的 daemon 保留上次上报的分支快照。旧 daemon 没有快照时，Hub 可以显示身份匹配的本地对话当前保存的分支，详情会注明这不是 daemon 上报的读数。

外部 harness 的 `CACHE` 只显示供应商上报的计数，不按原生分支计算，也不从对话记录补算。Codex 上报线程累计用量，不提供调用覆盖数；某轮没有新的用量上报时，仍保留上次有效的累计值。Claude Code 的命中率只统计有测量值的主对话轮次。按 `i` 可以看计数和覆盖范围。Antigravity 显示 ACP 上报的模型、推理档位和上下文；`CACHE` 仍显示 `—`。

升级共享 broker 时，先等 daemon 处理完当前请求，再关闭所有工作区中连接到这个 broker 的旧版前台会话、网关和其他客户端。在终端用新版本运行 `zettcode broker restart`；如果设置过 `ZETTCODE_BROKER_DIR`，沿用原值。如果发现仍在运行的 daemon，命令会先询问是否停止并恢复它们。重启成功后，再用新版本打开客户端。

在 **Daemons** 和 **Subagents** 页，`CTX` 旁边的 `*` 表示数值来自原生会话已保存的元数据，不是 daemon 上报的。只有 daemon 没有上报上下文，且工作区与完整会话 ID 都匹配时，才会使用保存值。它必须同时有同一模型的 token 数和窗口，显示的是历史快照，不是 daemon 当前的上下文。这项元数据回退只用于 `CTX`。在对话记录被版本标记之前保存的快照，除非能确定对话在此后已经变化，否则仍会显示，并在详情里注明无法验证新鲜度；能确定对话已经变化，或模型、窗口不一致的，留空不显示。按 `i` 可以查看数据来源，或了解为什么没有数值。

窗口放不下所有列时，用 `[` / `]`，或在表格上按住 `Shift` 滚动鼠标滚轮。终端能传递 `Alt+←` / `Alt+→` 时也可以用这组键。名称固定在左侧，当前选中行不变；不带修饰键的方向键仍按原来的方式工作。
在任一表格页，按页脚 **i row details** 提示中的 `i`，查看选中行的身份、活动和模型用量。标题、工作区路径和会话 ID 等字段完整显示，过长就换行。滚动阅读后，按 `Esc` 返回原来的行和表格视图。

| 按键 | 在 Daemons 和 Subagents 页上 |
| --- | --- |
| `h` | 查看已保存的对话，daemon 运行中或已停止都可以。**History** 页的原生会话也支持。 |
| `Enter` | 启动；离线的会恢复它原来的会话。 |
| `t` | 重启——正在跑的会先停掉。 |
| `s` | 停掉但**保留**记录，之后可以恢复会话。 |
| `d` | 删掉记录**连同对话**。要按两次：第一次只是问，中间按别的键就作废。 |

如果这台机器上还有另一个 daemon 记录使用同一个会话 ID，`Enter`、`t`、`s`、`d` 都会被拒绝：这几个操作只按会话 ID 查找记录，页面不会去猜指的是哪一个。按 `i` 或 `h` 仍然可以查看这一行，它们用的是这一行自己的工作区。

无论是原生还是外部会话的历史，都可以像在对话中一样，用 `Alt+↑` / `Alt+↓`（或 `Ctrl+↑` / `Ctrl+↓`）跳到上一条或下一条用户消息。
拖选后松开鼠标即可复制，也可以按 `Ctrl+C` 复制选中的文本。外部会话的历史滚到顶部后，继续向上滚动会加载更早的事件。
按 `Esc` 返回 Hub 列表，不会恢复会话。

### Graph 页

它画的是最近发生的事情：一个会话一个方框，互相发过消息的两个之间有一条线，线上的数字是最近这一段消息里它们说了
多少句——先数最新的 64 条，不够填满这张图就扩到 128、192，依此类推，最多到 1024 条。两个人在更长的时间里说过
更多的话时，总数会用灰色写在数字旁边（版面不够时这一行会省略）。

所以这一段里一句话都没说过的会话不会画出来：一周都没人写过消息的 daemon 还留在其他页的记录里，这里没有方框；
而此刻正在干活的会话会排在聊得多的人前面拿到方框——最多占半张图，这样即使同时有很多个在干活，对话本身仍在图上。
第二行说明 broker 一共记过多少会话、这里显示了几个（`9 of 208 nodes`）。方向键走到最近的方框并让其余变暗，
`Esc` 取消选中，`r` 重新读一遍机器。

`/` 在本页搜索，`r` 重新读一次机器，`Esc` 先清空搜索再关页面。

`d` 删除（要按两次）。

`stop` 和 `kill` 会拒绝正在跑一轮的 daemon；加 `--force` 才能照样停。换模型或级别从下一轮生效。
换权限会重启仍在运行的后台进程，所以有任务正在执行时会拒绝更改；请等这一轮结束再改。

`zettcode daemon update SESSION --title "新标题"` 可以改 ZettCode daemon 的会话标题，不会重启进程，也不会打断正在运行的这一轮。
命令会等几秒，让 daemon 确认标题已经保存。`/hub` 刷新后会显示新标题，broker 里的 `@handle` 也可能随之改变；如果 broker
不在线，daemon 重连后会发布新标题。如果命令没能确认更新，请先用 `daemon list` 查看再重试。旧版 ZettCode daemon 或使用
Claude Code 等外部 harness 的 daemon 要先停止才能改标题；后者只会修改本地显示的标题，不会改厂商保存的会话。

## 下一步

- [会话之间互发消息](/zh/guide/messaging)：消息、群和 broker。
- [网页网关](/zh/guide/gateway)：在页面里起、看、停 daemon。
- [Codex、Claude Code 与 Gemini](/zh/guide/code-agents)：在网关中创建厂商机器人。

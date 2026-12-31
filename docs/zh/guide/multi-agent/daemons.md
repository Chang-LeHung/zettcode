# 后台 agent

daemon 是一个在独立工作区中无头运行的 ZettCode 会话，即使关闭终端也继续工作。你可以通过其他会话、CLI 或网页网关向它发消息。

如需运行 Claude Code、Codex 或 Antigravity CLI daemon，见[后台外部 harness](/zh/guide/external-harnesses/background)。

## 在对话中委派任务

```text
/bgagent 实现缓存并补充回归测试
```

`/daemon` 是 `/bgagent` 的别名。命令后接任务描述；不写任务只打印用法，不开启新回合。

当前 agent 会在本会话的工作区启动一个命名 daemon，把任务、上下文和验收要求发给它，并立即返回 daemon 名称与会话 ID，不阻塞等待完成。daemon 之后会发回结果或阻塞说明。用 `/hub` 观察进度，或用 `@<名称>` 继续跟进。

- **Shell 权限继承：** `full` 保持 `full`，`safe` 保持 `safe`，`ask` 转为 `safe` 以便 daemon 无需实时收件箱即可运行。`deny` 下拒绝启动。
- **排队：** 当前回合正在运行时，`/bgagent` 排队等待。
- **工作树：** 默认共用当前工作树。需要独立 Git worktree 时，在任务描述中明确说明。

若只查看现有 daemon 而不派发任务，使用 `/hub` 或在终端运行 `zettcode daemon list`。

## 从命令行启动 daemon

```bash
zettcode daemon spawn --name builder --title "tool builder" --permission safe
```

`spawn` 返回后即打印会话 ID，此时 daemon 已可接收消息。

| 选项 | 作用 |
| --- | --- |
| `-w DIR` | 工作目录（默认当前目录）。 |
| `--model NAME` | `zettcode daemon model` 列出的模型（默认首个已配置模型）。使用 `--harness <id>` 时为 `zettcode daemon model --harness <id>` 列出的 ID（省略则使用该 harness 的默认模型）。 |
| `--effort LEVEL` | 推理档位：原生 daemon 默认取模型支持范围的中点；外部引擎使用已保存的档位或引擎默认值。 |
| `--harness ID` | 以外部引擎（`codex`、`claude-code`、`agy`）daemon 方式运行，而不是原生 ZettCode 会话。见[后台外部引擎](/zh/guide/external-harnesses/background)。 |
| `--collaboration-mode MODE` | 对支持该选项的引擎（Codex）设置 `default` 或 `plan`，与沙箱独立。 |
| `--compact PERCENT` | 自动压缩阈值，按上下文窗口百分比设置（`> 0` 且 `<= 100`，如 `60` 或 `60%`）。仅覆盖本次运行，不改配置文件；`--resume` 时需重新传入以保持。仅适用于原生 daemon；外部引擎 daemon 会拒绝该选项。 |
| `-n`、`--name LABEL` | 在 `daemon list` 中显示的标签。 |
| `--title TEXT` | 会话标题（默认在首次回复后自动生成）。 |
| `--system TEXT` | 追加到每轮 system prompt 的角色说明。 |
| `--permission LEVEL` | 原生 daemon 取 `deny`、`ask`、`safe` 或 `full`（新建默认）；外部引擎使用各自模式（`read-only`、`workspace-write`、`deny`、`auto`，见各引擎小节）；新建外部 daemon 默认使用 Claude Code Auto、Codex 在 POSIX 上 `workspace-write`（提权采用 **Approve for me**）或其他平台 `read-only`、AGY Auto。恢复已有 daemon 时不传则沿用原级别。 |
| `--resume SESSION` | 恢复已有会话，而不是新建空会话。 |
| `--parent-session-id SESSION` | 按精确 ID 记录在线父会话。在 ZettCode 终端 shell 内，`self` 解析为 `ZETTCODE_SESSION_ID`。 |
| `--json` | 输出结构化 JSON。 |

### Shell 权限级别

| 级别 | 行为 |
| --- | --- |
| `full` | 新建默认。以你的用户权限运行命令，无沙箱、允许联网。仅用于可信工作区。 |
| `safe` | 在沙箱中运行命令（仅可写工作区和临时目录；联网遵循 `[shell] network`，默认关闭）。`pip install --user`、SSH `git push`、`gh` 会失败。 |
| `ask` | 每条 shell 命令都需要[实时收件箱审批](#daemon-choices)。批准后以你的权限无沙箱运行一次。 |
| `deny` | 禁用 shell 工具；daemon 仍可读写文件和收发消息。 |

### 父会话关联

`--parent-session-id` 为 `/tree` 和 `/hub`（**Subdaemons** 页）记录父子关系。仅首次关联时要求父会话在线；后续恢复即使父会话离线也保留该关联。关联不负责消息路由，父会话退出也不会停止子 daemon。

原生 daemon 的对话就是标准已存会话。执行 `zettcode daemon kill <id>` 后，可用 `zettcode resume <id>` 在终端手动接管。

## 分配角色

```bash
zettcode daemon spawn --name reviewer --permission safe \
  --system "你评审改动。不要修改文件：按文件、按行号列出需要修改的地方。"
```

`--system` 将角色指令追加到每轮请求的 system prompt（它派生的子 agent 仍使用各自配置）。角色属于 daemon 记录（`daemon list` 显示为 `role`），在各类重启中保留（`daemon update --permission`、`broker restart`、`/hub` 或网关 **重启**）。用 `zettcode resume <id>` 手动打开同一会话时使用默认提示词，不附带该角色。

更换角色时，先停止再用新的 `--system` 恢复：

```bash
zettcode daemon stop <id>
zettcode daemon spawn --resume <id> --system "你负责实现。宣称完成前先跑完测试。"
```

## 与 daemon 对话

- **在会话中：** 用 `@<名称>` 提及它，或让模型调用 `send_message(to="<id>", message="...")`。
- **在 shell 中：** 运行 `zettcode daemon prompt <id> "运行单元测试"`，不打开会话直接发送一条消息。daemon 不会回复 shell 发送者，但该回合会写入历史。

daemon 一次处理一条消息。忙碌时最多 64 条消息合并为下一轮处理（每条标明发送方）；超过 64 条由 broker 暂存，待有空位再投递。超时、断线、限流等瞬时失败会从断点自动重试，最多三次。外部引擎 daemon 还会向观察者发布正在运行的轮次（见[网页网关](/zh/guide/multi-agent/gateway)），网关据此实时展示轮次，并在轮次结束时用本地日志记录替换。

## 管理 daemon

| 命令 | 作用 |
| --- | --- |
| `zettcode daemon list` | 列出本机所有 daemon（状态、工作区、模型、上下文、shell 级别、父会话、角色）。 |
| `zettcode daemon log <id>` | 查看最近日志（`-n N` 指定行数）。 |
| `zettcode daemon stop <id>` | 停止 daemon 并保留记录（标记为 `dead`），可供 `--resume`。 |
| `zettcode daemon kill <id>` | 停止 daemon 并删除记录；保留已存会话。 |
| `zettcode daemon delete <id>` | 永久删除 daemon 记录与会话历史。 |
| `zettcode daemon update <id>` | 更新 `--model`、`--effort`、`--name`、`--title` 或 `--permission`。 |
| `zettcode daemon model` | 列出 `spawn --model` 支持的模型（外部 harness 用 `--harness <id>`；`--json` 便于脚本解析）。 |

- 回合运行期间，`stop` 和 `kill` 会拒绝执行；加 `--force` 强制停止。
- `--model` 和 `--effort` 对 ZettCode daemon 从下一轮生效；外部 harness 会保持当前会话的模型（以及该 harness 支持的推理强度），需停止后用 `spawn --resume` 重新指定。
- `--permission` 会重启运行中的 daemon，回合进行中时拒绝更改。
- `--title` 可在不重启、不打断当前回合的情况下重命名运行中的原生 daemon，并同步更新 `/hub` 与 broker `@handle`。外部 harness 或旧版 daemon 需先停止再改标题。
- 因重启系统、Ctrl-C 等异常退出的 daemon 会保留为 `dead`，直到执行 `kill` 或 `delete`。
- 升级共享 broker 时，先等待活跃回合结束并关闭旧版前台会话与网关，再用新版本运行 `zettcode broker restart`（若设置了 `ZETTCODE_BROKER_DIR` 需保持一致）。

## 用 `/hub` 监控

![`/hub` 的 Daemons 页：展示三个 daemon 的上下文大小、缓存命中率与其他信息](/screens/hub.svg)

在终端打开 `/hub`，按 `Tab` 在 **Graph**、**Sessions**、**Daemons**、**Subdaemons**（通过 `--parent-session-id` 关联到当前会话的 daemon）和 **History** 之间切换。

### 表格快捷键与操作

| 按键 | 操作 |
| --- | --- |
| `h` | 在不恢复会话的情况下查看已保存历史（运行中、已停止及 **History** 页均支持）。 |
| `Enter` | 启动或恢复选中的 daemon。 |
| `t` | 重启 daemon（运行中会先停止）。 |
| `s` | 停止 daemon 并保留记录。 |
| `d` | 删除记录和对话（按两次确认）。 |
| `i` | 查看完整行详情（ID、工作区、模型、推理档位、压缩阈值、用量）。 |
| `[` / `]` | 横向滚动宽表（也支持 `Shift` + 滚轮或 `Alt+←` / `Alt+→`）。 |
| `/` | 过滤当前标签页的行（`Esc` 先清空搜索再关闭 `/hub`）。 |
| `r` | 刷新快照。 |

若本机存在另一条使用相同会话 ID 的 daemon 记录，`Enter`、`t`、`s`、`d` 会被拒绝；`i` 和 `h` 仍可用。在历史视图中，用 `Alt+↑` / `Alt+↓`（或 `Ctrl+↑` / `Ctrl+↓`）在发给该会话的消息间跳转，拖选或 `Ctrl+C` 复制，`Esc` 返回。

### 指标列说明

- **`CTX`：** 最近一次测得的上下文 token 数及占模型窗口比例。在 **Daemons** 与 **Subdaemons** 页，`→ 80%`（首轮前显示 `— · compact at 80%`）表示自动压缩阈值。`*` 表示 daemon 尚未上报实时上下文时，回退读取的本地原生会话元数据。
- **`MODEL`：** 记录的模型名加上最近上报的推理档位（如 `GPT-6.2-sol · high`）。
- **`CACHE`：** 当前选中分支的缓存读取 token 除以总输入 token（含工具循环，不含临时 `/btw` 旁问、压缩摘要与已回退分支）。`0.00%` 为实测未命中；`—` 表示无输入或缺少缓存计数。外部 harness 仅展示厂商上报值：缓存占比取自引擎自身的快照（Codex 线程累计值、Claude Code 已测轮次），行详情会说明覆盖范围，未上报时标注为无厂商缓存测量。

行详情（`i`）还会展示 daemon 记录中的 **Tokens**、**Speed** 与 **Model calls**。外部 harness 只展示厂商上报的内容——Claude Code 上报速度与模型调用次数，Codex 上报速度但无调用次数，AGY 两者都不上报；详见[外部引擎用量](/zh/guide/config/context-and-usage#external-harnesses)。

### Hub Graph 页

**Graph** 页展示近期消息往来：每个活跃或近期通信的会话占一个方框，连线标注最近窗口内的消息数（从 64 条起，按 64 递增至最多 1024 条以填满视图；空间允许时以灰色附注历史总数）。正在工作的会话优先获得最多半数席位。用方向键切换聚焦方框，`Esc` 取消聚焦，`r` 刷新。

## 浏览会话树

在终端运行 `/tree` 或在 shell 执行 `zettcode daemon tree`，跨工作区查看会话父子层级。

- 按 `Tab` / `Shift+Tab` 在 **Active**（broker 在线会话、运行中 daemon 及必要离线祖先）与 **All**（加入本地索引历史）间切换。
- 用 `↑` / `↓` 移动，`←` / `→` 或 `Enter` 折叠/展开单分支，`Shift+←` / `Shift+→` 折叠/展开整棵子树。
- `*` 标记当前会话；`…` 表示省略部分祖先层级；未知父会话不会猜测。
- 按 `i` 查看完整详情，按 `b` 查看被截断的 broker 提示，按 `Esc` 关闭。
- CLI 支持 `--all`（含历史）、`--json`（带深度与父 ID 的平铺结构）及 `--current SESSION`（指定当前会话 ID）。

`/tree` 为只读视图；重新打开即可获取最新快照。

## 实时收件箱选项与审批 {#daemon-choices}

当原生 daemon（`--permission ask`）、Claude Code、Codex（Plan 模式或 `workspace-write` 命令升级）或 Antigravity CLI 发出阻塞式提问或工具审批请求时，在连接到同一 session broker 的任意 ZettCode 终端点击左侧栏 **Needs you**（或按 `Ctrl+X y`）。

启用了消息功能的普通 `zettcode` 交互终端默认与 daemon 共用同用户的 broker（不同工作区亦可）。若设置了 `ZETTCODE_BROKER_DIR`，两端必须使用相同路径。

### 回答提问

1. 在 **Needs you** 中选中实时问题并按 `Enter`。
2. 长文本用 `PgUp` / `PgDn` 翻页。
3. 用 `↑` / `↓` 选择选项，或按 `Tab` 切到自定义输入框。多选题用 `Space` 勾选/取消，按 `Enter` 提交。
4. 按 `Esc` 返回收件箱而不提交。

broker 收到第一份有效答复即关闭该题；在聊天区打字不会作答。无人监听、最后一位监听者断开，或 daemon 在等待期间收到新消息时，请求结束且不返回答案。

### 工具审批

原生 `--permission ask` 的 shell 命令及受支持的外部工具权限请求显示在 **Tool approval** 下：

1. 按 `Enter` 查看完整命令、工作目录及厂商上报范围。
2. 用 `PgUp` / `PgDn` 读完整个请求（完整显示后才允许批准）。
3. 选择 **Deny**、**Allow once**，或在提供时选择 **Sandbox (safe)** / **Full access**（原生 shell 审批提供 **Deny / Allow once / Sandbox (safe) / Full access**；外部引擎审批提供 **Deny / Allow once / Full access**）。

**Allow once** 仅无沙箱执行这一次命令，不改变 daemon 的权限级别，也不批准后续调用。对于原生 shell 审批，**Sandbox (safe)** 与经二次确认的 **Full access** 会直接升级该 daemon 的实时 shell 权限并持久化到 daemon 记录（不改写会话的 resume 元数据）。对于外部引擎，经二次确认的 **Full access** 仅作用于该 daemon 当前引擎连接，不会写入厂商设置，也不会随 daemon 停止/恢复或重启沿用。原生 daemon 升级前逐条审批；等待期间收到新消息（含 `followup`）会撤回待答请求并拒绝该回合后续审批。

> 持有 broker token 的直连协议客户端也能查看并回答收件箱请求；已提交的选项不代表必然由人工输入。

## 下一步

- [Swarm 任务组](/zh/guide/multi-agent/swarm)：围绕同一目标编排多个后台 worker。
- [会话消息与群聊](/zh/guide/multi-agent/messaging)：`@session` 提及、群聊与 broker CLI。
- [网页网关](/zh/guide/multi-agent/gateway)：在浏览器管理机器人、聊天、日志与实时关系图。
- [后台外部 harness](/zh/guide/external-harnesses/background)：以 daemon 方式运行 Claude Code、Codex 与 Antigravity CLI。

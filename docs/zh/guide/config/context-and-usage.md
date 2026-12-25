# 上下文与用量

每个模型单次请求能读取的 token 数量都有限。使用 `/context` 查看上下文窗口的详细占用，使用 `/compact` 压缩较早的对话，使用 `/usage` 汇总当前工作区已保存会话的 token 用量。

## 上下文窗口（`/context`） {#context-window}

随时运行 `/context`（即使请求正在进行）查看**模型最近一次实际收到的请求**。尚未发送的草稿和尚未回传的工具输出不会计入。按 `Esc` 关闭面板。

![/context 页面：窗口仪表条、三项预算数字，以及各来源的 token 占比](/screens/context.svg)

标题下方显示当前会话的 `Workspace`（文件工具与 Shell 的工作目录）和 `Session`（会话存储文件路径）。

### 窗口仪表与阈值 {#window-gauge}

```text
Window   103,241 / 200,000 tokens   51.6% full
                      compacts at 160,000 tokens (80.0%) ▲
```

- **仪表颜色**表示距离压缩点的远近：远低于压缩点为绿色，达到压缩点的 75% 变为琥珀色（例如 `compact_percent = 80` 时为窗口的 60%），到达压缩点变为红色。
- **`▲`** 标出 `context_window` × `compact_percent` 的自动压缩线（如 200,000 的 80% 即 `160,000`）。到达该位置会在下一次请求前自动触发压缩。

![同一页面接近压缩阈值时的状态：琥珀色仪表条与一条压缩摘要](/screens/context-near.svg)

| 项目 | 含义 |
| --- | --- |
| `Used` | 最近一次请求消耗的 token 数（与 `Window` 行第一个数字一致）。 |
| `Until compaction` | 触发自动压缩前剩余的真实余量。 |
| `Free in window` | 距离模型拒收请求前窗口中剩余的 token 数。 |

### Token 构成拆分 {#token-breakdown}

堆叠条与下方列表按来源拆分本次请求：

| 来源 | 包含内容 |
| --- | --- |
| `System prompt` | ZettCode 基础指令（工具、工作区、日期），保持稳定以便前缀缓存。 |
| `Environment notes` | 项目指令（`AGENTS.md`）与会话启动说明。 |
| `Tool schemas` | 请求中提供的每个工具的名称、说明与参数 Schema（无论是否调用）。 |
| `User messages` | 你发给主对话的消息（不含 `/btw`）。图片按固定 token 数计，不按文件体积计。 |
| `Assistant messages` | 模型回复、返回的推理过程以及工具调用。 |
| `Tool output` | 文件内容、命令输出与搜索结果，通常是占比最大的一行。 |
| `Compaction summary` | 此前压缩生成、用于替代较早对话的摘要。 |

- **`Items`** 统计构成该项的消息、工具定义或摘要条数，而非对话轮数。
- **`Share`** 是各来源占**本次请求**的比例（各行之和为 100%），而非占整个窗口的比例。例如 `Tool output 60.1%`（`62,069` tokens）占 `103,241` 请求总量的 60.1%，而窗口总占用率为 `51.6%`。

### 服务商总数与本地拆分 {#provider-total}

**总数**来自服务商实际计费的 token 计数；由于服务商不上报分类明细，**各来源占比**由本地分词器估算，再按比例分摊服务商总数。

![刚恢复的会话：两项来源显示为 pending](/screens/context-resumed.svg)

恢复会话后、在当前进程尚未发出新请求之前，`Tool schemas` 和 `Environment notes` 显示为 `pending`，总数仅为本地估算下限（`Counted here; the provider has not reported this request yet`）。发送一条消息后重新运行 `/context` 即可看到完整数据。

## 上下文压缩 {#compaction}

### 调整压缩阈值

在 `/context` 中，用 `←` / `→`（每次 5%）或鼠标点击 `Compress at` 滑轨，可实时预览 `▲` 与 `Until compaction` 的变化。按 `Enter` 将新的 `compact_percent` 写回 `config.toml` 中当前模型的条目；按 `Esc` 取消。

以 `context_window = 1000000` 为例：
- `compact_percent = 80` 约在 **800,000 tokens** 时触发压缩。
- `compact_percent = 60` 约在 **600,000 tokens** 时触发，为大体积工具输出留出更多余量，但会更早触发总结。
- 避免设为 `100`，否则没有余量应对服务商计数偏差或单次大输出。

### 自动压缩、手动压缩与自压缩

当下一条请求将越过压缩线时，ZettCode 会将较早的对话总结为一条检查点，同时原样保留触发线内最新的四分之一内容。运行 `/compact` 可立即手动压缩。

- 摘要以 `Conversation checkpoint` 记录形式追加，不会删除历史，压缩后的会话仍可正常恢复。
- 压缩本身会发起一次模型调用（界面显示 `Compacting`）。如果生成的摘要并不比原文更短，ZettCode 会保留原文。
- 摘要可能省略细节；需要精确原文时，请让模型重新读取对应文件。
- 如需允许模型自行决定压缩时机，可通过 `/compact` 面板或在 `config.toml` 中设置 `[compaction] self = true` 开启**自压缩**（见[命令参考](/zh/guide/terminal/commands)）：

![/compact 面板：上方滑轨控制当前会话，下方滑轨控制其他会话的默认设置](/screens/compact.svg)

用 `↑` / `↓` 选择滑轨，`←` / `→` 切换选项，按 `Enter` 应用（`Esc` 取消）。

### 控制请求体积

- **按行范围读取文件**而非整文件读取；工具输出在被压缩前会在后续每轮请求中重复发送。
- **关闭不用的 MCP 服务器和 Skills** 以缩减 `Tool schemas`（见[Skills 与 MCP](/zh/guide/extend/skills-and-mcp)）。
- **保持前缀稳定**，让系统提示、项目指令与工具列表尽量命中服务商缓存。

## 状态行指标 {#status-line-metrics}

状态行实时展示当前会话的用量与速度，例如 `↑18.4k ↓900 · 71.2% cached · 74 tok/s · ctx 12.3%`：

| 字段 | 含义 |
| --- | --- |
| `↑` / `↓` | 服务商上报的本会话累计输入与输出 token。重复发送的历史上下文每次都会计入输入。 |
| `cached` | 累计缓存命中输入 ÷ 累计总输入。服务商未上报缓存读取时省略显示。 |
| `tok/s` | 输出 token 除以从首 token 到回复结束的时间（不含首字等待与工具执行时间）。外部 harness 使用[外部引擎用量](#external-harnesses)中所述的厂商实测生成窗口。 |
| `ctx` | 最近一次请求占当前模型 `context_window` 的百分比。 |

服务商按完全一致的请求**前缀**进行缓存。切换模型、触发压缩、变更工具定义或缓存过期都会降低命中率。状态行与 `/usage` 均非正式账单，实际扣费请以服务商后台为准。

## 外部引擎用量 {#external-harnesses}

外部引擎自行上报遥测数据。ZettCode 只保存厂商实际上报的值：厂商未上报的计数在 `/hub` 行详情中保持 `—`，状态行与轮次页脚会省略未测得的速率或调用次数。状态行显示实测速度，轮次页脚显示 token、缓存、速度与模型调用次数；外部引擎 daemon 的汇总则显示在 `/hub` 行详情与网页网关仪表盘中。

| 指标 | Claude Code | Codex | Antigravity CLI（AGY） |
| --- | --- | --- | --- |
| 输入/输出 token 与缓存 | 支持——输入包含缓存读取与缓存写入 | 支持——线程累计值 | 不支持 |
| 上下文占用 | 支持 | 支持 | 支持（ACP `usage_update`） |
| 速度（`tok/s`） | 实测：厂商累计 API 调用时间的增量与本轮输出 token 配对 | 实测：流式输出增量时间窗的并集与线程输出 token 增量配对 | 不支持 |
| 模型调用次数 | 本轮的 `num_turns` | 不支持（`—`） | 不支持（`—`） |

- **Claude Code：** 厂商的累计 API 调用时间包含请求延迟与首字等待、重试以及子代理的 API 调用，因此存在子代理或重试时，推算出的 `tok/s` 会偏保守。恢复旧版会话后的首轮没有基线，不报告速度。模型调用次数是该轮主循环的 `num_turns`，仅在结果携带精确、未注入、未中断的用量块时上报。
- **Codex：** 实测时间窗不含工具执行、首字等待与流式分片之间的间隔；输出只在一个增量中到达或从未以增量流式到达的轮次没有实测窗口。从未流式到达、却计入厂商输出计数的内容没有对应时间跨度，可能使速率偏高。
- **AGY：** ACP 只携带上下文占用，没有 token 总量、缓存、耗时或调用次数。切换模型时会丢弃上下文占用。
- 厂商未上报的轮次不计入速度或调用次数；测量出现断档时会重新建立基线，而不会把前后轮次强行配对。

## Token 用量（`/usage`） {#token-usage}

运行 `/usage` 汇总当前工作区所有已保存会话的用量。按 `Tab` 或 `1`–`3` 在 **Models**、**Sessions** 和 **Calendar** 三个视图间切换，按 `Esc` 或 `q` 关闭。

![/usage 的日历视图](/screens/usage-calendar.svg)

- **Calendar：** 类 GitHub 热力图，深浅按当前工作区各活跃日之间的相对用量着色。`←` / `→` 按周移动，`↑` / `↓` 按天移动。
- **Models：** 输入与输出条使用独立刻度，比较时请直接看数字。
- **Sessions：** 采用平方根刻度，使小会话的进度条同样可见。

::: details Models 与 Sessions 截图
![/usage 的模型视图](/screens/usage-models.svg)

![/usage 的会话视图](/screens/usage-sessions.svg)
:::

### 统计口径

- **`in` + `out`：** 总 token 数；每次重发的历史消息都会计入输入。
- **`cached`：** 由服务商缓存命中的输入占比（无输入或上报不全时显示 `-`）。
- **`reasoning`：** 服务商上报的推理 token 数（已包含在 `out` 中）。
- **Requests：** 记录了用量的模型调用次数，包括压缩调用。
- **Sessions：** 当前工作区已保存的会话数，不含子代理会话及其用量；分叉会话不重复计算已有历史。`/usage` 读取原生会话存储，因此不包含外部引擎会话；外部引擎会话由厂商上报的汇总显示在前台状态行与轮次页脚，外部引擎 daemon 的汇总显示在 `/hub` 行详情与网页网关仪表盘中。
- **日期：** 按本地时区汇总。

首次打开 `/usage` 会扫描会话并在 `~/.zettcode/sessions` 下生成 `usage.json` 索引缓存（每个会话的回复缓存在同目录隐藏的 `.usage` 文件夹中）；删除 `usage.json` 即可在下次打开时重建。

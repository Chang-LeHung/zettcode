# 核心工作流实战

除了单会话编码，ZettCode 提供五套高频工程工作流，帮助你减少上下文浪费、隔离评审验证并编排多个智能体并行推进。

## 1. 用 JIT harness 沉淀可复用工具

面对需要反复执行的步骤（如汇总仓库 `TODO`、解析定制构建日志），可以让模型直接生成一个可复用的 Python 工具，避免每轮都把大量中间读取塞进上下文：

```text
/harness gen 查找当前仓库中所有 TODO 注释，并按文件分组输出
```

模型会在同一轮内完成编写、加载和执行。后续再查只需调用该工具，上下文里只保留最终分组结果。

![Harness 浏览器，展示仓库、工具与文件标签页](/screens/harness.svg)

运行 `/harness` 可浏览已保存的工具库，`/harness reset` 仅在当前会话停用而不删除文件。详见 [JIT harness](/zh/guide/terminal/harness)。

## 2. 用 `/code-review` 跑独立评审闭环

提交代码前，唤起独立的只读评审 daemon 检查当前未提交改动：

```text
/code-review 重点检查 src/api.py 的错误处理
```

评审员只读 diff、不改文件，将问题发回主会话；主会话修复后自动复审，直到评审员返回 clean。详见 [代码评审闭环](/zh/guide/terminal/code-review)。

## 3. 用 `/bgagent` 派发后台并行任务

主会话继续开发的同时，把测试排查、代码调研或长耗时分析交给后台 agent：

```text
/bgagent 列出覆盖分页功能的测试并指出边界缺口，不要修改文件。
```

命令会立即返回后台 agent 的名称和 ID，不会阻塞当前输入。打开 `/hub` 切到 **Daemons** 可查看实时状态，结果会通过会话消息回传。

![/hub 中的 Daemons 标签页，展示各后台智能体的状态、当前耗时与工作区](/screens/hub.svg)

::: warning 并行修改代码请使用独立 worktree
`/bgagent` 默认复用当前工作区目录。若多个 agent 需要同时改代码，请为后台 agent 指定单独的 `git worktree`。
:::

需要多个智能体围绕同一目标组队协作时，可使用 [`/swarm`](/zh/guide/multi-agent/swarm)。完整生命周期管理见 [后台 Agent](/zh/guide/multi-agent/daemons)。

## 4. 在同一终端切换 Claude Code、Codex 与 AGY

执行 `/new` 后运行 `/model`，即可选择已检测到的 **Claude Code**、**Codex** 或 **Antigravity CLI** 模型。ZettCode 会自动切换为对应引擎的原生 `/` 命令与 `@` 补全，同时保持 `/model`、`/new`、`/resume`、`/effort`、`/hub` 等宿主命令一致。

也可以把外部引擎作为后台 daemon 启动，用 `@会话名` 与原生 ZettCode 会话互通协作。详见 [外部引擎集成](/zh/guide/external-harnesses/)。

## 5. 群组协作与网页网关 Graph 观测

启动本地网页网关，在浏览器或手机端统一管理后台 Bot、群聊、日志与实时流量图：

```bash
zettcode gateway start
```

- **点对点通信（`@会话`）**：在任意终端输入框键入 `@` 选择运行中的后台 agent 或其他会话，直接派发后续指令。详见 [会话通信与群组](/zh/guide/multi-agent/messaging)。
- **群组广播（`#群组`）**：将评审员与测试员拉入 `#release-check`，一条消息同步触达全部成员。

![创建群聊并收到后台智能体回复](/demo/group.gif)

- **Graph 拓扑与回放**：在网关 **Graph** 页面实时观察会话与群组间的消息流向，或使用 **Replay** 回放历史协作过程。

![网页网关 Graph 页面，展示会话与群组间的实时消息流向](/demo/graph.gif)

使用完毕后执行 `zettcode gateway stop`。如需从其他设备访问，请先配置 [登录令牌与访问控制](/zh/guide/multi-agent/gateway)。

# Swarm 任务组

`/swarm` 将单一目标拆分为多个并行子任务，由当前会话担任队长，启动一组临时原生 ZettCode daemon 协作完成。

```text
/swarm 评审这次改动，分别检查回归风险和测试覆盖缺口。不要修改文件。
```

## 何时使用 `/swarm`

| 模式 | Worker 数量 | 协作方式 | 适用场景 |
| --- | --- | --- | --- |
| `/bgagent` | 1 个原生 daemon | 单次派发，完成后回报调用方 | 在前台工作旁边并行跑一个后台任务 |
| `/swarm` | 1–4 个原生 daemon | 队长建群、私聊派单、汇总结果 | 多角度代码评审、并行调研或拆分实现 |
| `zettcode daemon spawn` | 任意数量（原生或外部） | 手动配置角色、权限、工作区与消息 | 常驻机器人、自定义 `--system` 角色或外部 harness |

## 使用流程

1. **开启队长权限。** 在可信工作区中，先在当前会话运行 `/permission full`。队长需要在沙箱外启动 daemon，`/swarm` 不会自动提升权限。
2. **启动任务组。** 运行 `/swarm <目标>`，明确范围和是否允许修改文件。
3. **派发任务。** 队长会话会：
   - 新建一个[群聊](/zh/guide/multi-agent/messaging#group-chats)。
   - 以 `safe` shell 权限启动 1 至 4 个拥有独立会话的原生 ZettCode daemon。
   - 在群里发布总目标与分工计划作为进度记录。
   - 通过私聊逐一派发任务（不靠群广播触发全体开工）。
   - 立即回报群名、worker ID 以及启动或派发失败项，不阻塞等待完成。
4. **汇总结果。** 保持队长会话在线。worker 通过私聊回报结果或阻塞，队长核实后同步汇总到群聊与当前对话。
5. **停止 worker。** 队长退出不会自动停止 worker；任务结束后手动停止：

```bash
zettcode daemon stop <id>
```

在 `/hub`（**Daemons** 或 **Subdaemons** 页）监控 worker 状态，或在[网页网关](/zh/guide/multi-agent/gateway#the-graph)查看实时通信图。

## 协作模式与边界

- **共用工作树：** worker 以 `safe` 权限运行在同一工作目录。`/swarm` 提示词要求调研与评审不修改文件，实施任务最多安排一名写入者；这些属于模型指令约束，并非只读沙箱或独立 Git worktree。
- **队长需保持在线：** 队长是唯一协调者，没有持久化任务板、自动超时或自动恢复机制。
- **无需网关：** `/swarm` 直接复用本地 broker 群聊与原生 daemon，不需要常驻机器人或网页网关。
- **定向跟进：** 可随时用 `@<名称>` 私聊任一 worker，或在 `/hub` 按 `h` 查看其完整对话。

## 与其他团队模式对比

| 工具 | 协作模型 |
| --- | --- |
| ZettCode `/swarm` | 一任务一群。队长显式派单与回收结果；群聊用于记录进展，不承担任务调度。 |
| [Claude Code Agent Teams](https://code.claude.com/docs/en/agent-teams) | 队友可直接沟通，并从带依赖关系的共享任务列表认领任务。`/swarm` 无共享任务板或自动认领。 |
| [Codex Multi-Agent](https://github.com/openai/codex/tree/main/codex-rs/core/src/tools/handlers/multi_agents_v2) | 父会话通过专用工具管理子线程的启动、发消息、等待与中断。`/swarm` 复用常规 daemon 与群聊工具，派单后立即返回。 |
| [oh-my-claudecode `/team`](https://github.com/Yeachan-Heo/oh-my-claudecode/blob/main/skills/team/SKILL.md) | 强制分阶段规划、执行、验证与限次修复。`/swarm` 要求队长汇总证据，不强制阶段流转也不自动重试失败子任务。 |

## 下一步

- [后台 agent](/zh/guide/multi-agent/daemons)：管理、查看并停止已启动的 daemon。
- [会话消息与群聊](/zh/guide/multi-agent/messaging)：私聊、群聊及 `steer` 与 `followup` 机制。
- [网页网关](/zh/guide/multi-agent/gateway)：在实时关系图中查看 swarm 流量。

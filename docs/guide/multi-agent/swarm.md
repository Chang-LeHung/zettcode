# Swarm task groups

`/swarm` decomposes one goal into parallel assignments executed by a temporary team of native ZettCode daemons coordinated by your current session.

```text
/swarm Review this change for regressions and gaps in test coverage. Do not edit files.
```

## When to use `/swarm`

| Mode | Workers | Coordination | Best for |
| --- | --- | --- | --- |
| `/bgagent` | 1 native daemon | Single handoff; reports back to caller | One background task alongside your foreground work |
| `/swarm` | 1–4 native daemons | Lead creates a group, assigns privately, aggregates reports | Multi-angle review, parallel research, or split implementation |
| `zettcode daemon spawn` | Any count (native or external) | Manual roles, permissions, workspaces, and messaging | Long-lived bots, custom `--system` roles, or external harnesses |

## Workflow

1. **Grant lead permissions.** In a trusted workspace, run `/permission full` in your current session. The lead needs unsandboxed shell access to spawn daemons; `/swarm` does not elevate your session's permission.
2. **Start the swarm.** Run `/swarm <goal>` with explicit scope and edit rules.
3. **Dispatch.** The lead session:
   - Creates a fresh [group chat](/guide/multi-agent/messaging#group-chats).
   - Spawns 1 to 4 native ZettCode daemons with `safe` shell permissions, each with its own conversation.
   - Posts the overall goal and planned assignments in the group as a progress record.
   - Sends each worker its specific assignment via private message (not a group broadcast).
   - Reports the group name, worker IDs, and any spawn/dispatch failures immediately without blocking.
4. **Collect and summarize.** Keep the lead session online. Workers send results or blockers back privately; the lead summarizes verified findings in both the group and your foreground conversation.
5. **Stop workers.** Daemons remain running after the lead exits. Stop them when finished:

```bash
zettcode daemon stop <id>
```

Watch worker status in `/hub` (**Daemons** or **Subdaemons**) or inspect traffic in the [Web gateway](/guide/multi-agent/gateway#the-graph).

## Coordination patterns and limits

- **Shared working tree:** workers run with `safe` permissions in the same workspace. `/swarm` instructs workers not to edit files during research or review and assigns at most one writer for implementation. These are model instructions, not a read-only sandbox or separate Git worktrees.
- **Lead stays online:** the lead session is the sole coordinator. There is no durable task board, automatic timeout, or automatic recovery.
- **No gateway required:** `/swarm` uses ordinary local broker groups and native daemons—no standing bots or web gateway needed.
- **Follow-ups:** message any worker directly with `@<name>` or inspect its conversation in `/hub` (`h`).

## Comparison with other agent teams

| Tool | Coordination model |
| --- | --- |
| ZettCode `/swarm` | One group per task. Lead explicitly assigns and collects work; the group records progress rather than scheduling tasks. |
| [Claude Code Agent Teams](https://code.claude.com/docs/en/agent-teams) | Teammates communicate directly and claim work from a shared task list with dependencies. `/swarm` has no shared task list or automatic claiming. |
| [Codex Multi-Agent](https://github.com/openai/codex/tree/main/codex-rs/core/src/tools/handlers/multi_agents_v2) | Parent manages child threads with dedicated spawn, message, wait, and interrupt tools. `/swarm` reuses standard daemon and group tools and returns after dispatch. |
| [oh-my-claudecode `/team`](https://github.com/Yeachan-Heo/oh-my-claudecode/blob/main/skills/team/SKILL.md) | Enforces staged planning, execution, verification, and bounded repair. `/swarm` asks the lead to summarize evidence without enforcing stages or auto-retrying failed assignments. |

## Next steps

- [Background agents](/guide/multi-agent/daemons): manage, inspect, and stop spawned daemons.
- [Messaging & groups](/guide/multi-agent/messaging): private messages, group chats, and `steer` vs `followup`.
- [Web gateway](/guide/multi-agent/gateway): visualize swarm traffic on the live graph.

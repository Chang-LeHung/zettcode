# Key workflows

Beyond a single chat loop, ZettCode gives you five practical workflows that save tokens, isolate verification, and scale across multiple agents.

## 1. Turn repeated steps into a JIT tool

When a task repeats across turns (such as scanning `TODO` markers or parsing custom build logs), ask the model to build a reusable Python tool instead of dumping raw file reads into every turn:

```text
/harness gen Find all TODO comments in this repository and group them by file
```

The model writes, loads, and runs the tool in the same turn. On later turns, it calls the tool directly and only sees the grouped output — keeping intermediate noise out of the context window.

![The harness browser with tabs for repositories, tools, and files](/screens/harness.svg)

Run `/harness` to inspect saved repositories and tools, or `/harness reset` to disable the harness for the current session without deleting its files. See [JIT harness](/guide/terminal/harness).

## 2. Run an independent `/code-review` loop

Before committing, ask a separate read-only reviewer daemon to inspect your uncommitted diff:

```text
/code-review error handling in src/api.py
```

The reviewer inspects the diff without editing files and reports findings back to your active session. Your main agent applies fixes and re-submits until the reviewer reports clean. See [Code review](/guide/terminal/code-review).

## 3. Delegate parallel work with `/bgagent`

Offload independent research, test audits, or long-running analysis to a background daemon while you keep coding:

```text
/bgagent List tests covering pagination and report edge-case gaps. Do not edit files.
```

The command returns immediately with the daemon's name and ID. Open `/hub` and switch to **Daemons** to monitor its state; results arrive back as session messages even if you close and reopen your terminal.

![The Daemons tab in /hub, showing each agent's state, current turn duration, and workspace](/screens/hub.svg)

::: warning Parallel edits need separate worktrees
`/bgagent` shares your current workspace directory by default. If two agents will edit code concurrently, point one at a separate `git worktree`.
:::

For multi-agent task groups where several agents coordinate on one objective, use [`/swarm`](/guide/multi-agent/swarm). See [Background agents](/guide/multi-agent/daemons) for full lifecycle control.

## 4. Drive Claude Code, Codex, and Antigravity CLI from one terminal

Run `/new`, then `/model`, and choose any discovered **Claude Code**, **Codex**, or **Antigravity CLI** model. ZettCode adapts `/` slash commands and `@` mentions to the active harness while keeping host commands (`/model`, `/new`, `/resume`, `/effort`, `/hub`) consistent across all of them.

You can also spawn external harnesses as background daemons and message them with `@name` alongside native ZettCode agents. See [External harnesses](/guide/external-harnesses/).

## 5. Coordinate sessions in groups & the Web Gateway

Start the local web gateway to manage bots, group chats, logs, and live inter-agent traffic from a browser or mobile device:

```bash
zettcode gateway start
```

- **Messaging (`@session`)**: Type `@` in any terminal composer to send follow-up instructions to a running daemon or peer session. See [Messaging & groups](/guide/multi-agent/messaging).
- **Groups (`#group`)**: Put a reviewer and tester into `#release-check` so one update reaches every member.

![Creating a group chat and receiving a reply from a background agent](/demo/group.gif)

- **Graph & Replay**: Open **Graph** in the gateway to watch messages flow between sessions and groups in real time, or replay stored traffic without resending anything.

![Gateway Graph showing messages traveling between sessions and groups](/demo/graph.gif)

Stop the gateway with `zettcode gateway stop`. Review [access and token settings](/guide/multi-agent/gateway) before exposing it beyond loopback.

# Bot Framework Architecture

This document records the agreed architecture and 4-PR roadmap for Orca-style **Bot** capabilities in ZettCode.

## Goals & Principles

1. **Mode-aware agent runtime over `zett-agent` without forking it.**
   - Every session carries a durable `mode` (default `"general"`, `"bot"` for Bot sessions) and optional `bot_id`, persisted in `SessionMetadata` (`metadata.json`).
   - Every `zett-agent` request injects `context.metadata["mode"]` (and `"bot_id"` when present) through `AgentClient.stream(..., metadata=...)` / `run(..., metadata=...)`.
   - Built-in coding tools (`CodingBundle`) remain available in `mode="bot"`; differences in behavior come from plugins dynamically inspecting `session_mode(context)` inside `on_tool(context)` and `on_state(context)` (injecting a Bot's role, orchestration prompt, and worktree task dispatch tools).
2. **First-class Bot entities with VS Code-style left hierarchy and an extensible right sidebar.**
   - Left sidebar splits into collapsible top-level sections: `BOTS` (each Bot is a first-class entity targeting a workspace/repo with one persistent primary `mode="bot"` conversation) and `WORKSPACES` (existing Workspace → Sessions hierarchy).
   - Right sidebar is a general, plugin-extensible slot (`RightPanelProvider` ABC in `zettcode-plugin-api`) with a draggable divider, cold-boot zero-overhead lazy loading, auto-open on matching `mode="bot"` sessions, auto-collapse on `"general"` sessions, and graceful collapse on narrow terminals.
3. **Strict layering (`packages/zettcode/tests/test_structure.py`).**
   - `zettcode-engine`: `mode`, `bot_id`, `session_mode()`, `BotRole` contract & registry. Imports nothing from `sdk`, `daemon`, `broker`, `server`, `tui`, or `app`.
   - `zettcode-plugin-api`: `RightPanelProvider` and `RightPanelContext` ABCs plus re-exports of engine mode/role contracts.
   - `zettcode-sdk` & `zettcode-server`: Bot registry (`~/.zettcode/bots.json`), git worktree manager, persistent task ledger (`pending`/`running`/`completed`/`failed`/`cancelled`) with dependency & concurrency queue (default 5), daemon orchestration (`--permission` per Bot, default `full`), and HTTP/stdio endpoints. The coordinator owns no broker session of its own: see *Host-owned task flow* below.
   - `zettcode-app`: Left `BOTS` + `WORKSPACES` sidebar hierarchy, right sidebar slot & divider, unified pointer/hover management, focus/keybinds, and the two host hooks a Bot needs (`bot_session_client`, `deliver_bot_wakeup`).
   - `zettcode-bots`: Program-internal plugin distribution (`zettcode.plugin` + `zettcode.tui`) providing built-in role presets (e.g. `orchestrator`), mode-gated prompt injection & task dispatch tools, the `bot_review_task` acceptance tool, interactive right-hand `BotTasksPanel` (task status, review verdict, daemon log, cancel, open the worker session), and `/bot` management.

## Host-owned task flow

The Bot's conversation is hosted by the process that holds it — the terminal's primary session, or a server slot. That
host, not a coordinator identity, is where a task is dispatched from and where its worker replies.

- **Dispatch.** `BotCoordinator` sends a task's brief with the Bot session's own client (`Client.send(...,
  direct=True)`), which the broker already allows between native sessions; the worker runs it as its own prompt and
  `send_back`s the answer to that session. A host may inject a `dispatch_prompt` callable instead; it must send from
  the Bot's session, which is every worker's `parent_session_id`.
- **Hosting.** `hosted(bot)` is true while the host holds the conversation (a custom dispatcher, or `bot_client(bot)`
  returning the session's client, in bot mode with the matching `bot_id`). An unhosted Bot claims nothing, launches
  nothing and is not reconciled: its tasks wait in `pending`. A Bot that stops being hosted mid-launch has its worker
  stopped, its worktree removed and the task returned to `pending`. When the worker cannot be stopped it is recorded
  on the task, the task fails and the task is marked: reconcile stops only marked workers of the Bot's current
  generation, and clears the mark once the worker is gone, so a later session that reuses the id is left alone.
- **Result file.** A worker started with `--result-file` writes its outcome once, before it replies
  (`~/.zettcode/bot-results/<bot_id>/<task_id>-<claim>.json`), only for a direct turn from the session that started
  it (its parent; without one nothing is recorded), and the file names that sender. `reconcile` applies a result only
  when it names the task's own worker and the Bot's own session, to a worker that is idle, gone or already on a later
  turn. The file stays until the notification is recorded; a result that can never apply is removed, and a finished
  task whose file is still there has its notification replayed unless the ledger already holds one for it.
- **Wakeups.** Completion wakeups are delivered through the host's `notify_bot` callable (the terminal queues a
  relayed message; the server holds one in the Bot's inbox). Each is written to the ledger before delivery and
  removed once the host has accepted it; delivery for one Bot is serialized. With no notifier, or when the host
  cannot take one, the wakeup stays in the ledger until the Bot is hosted again. Both hosts queue in memory, so a
  host that exits after accepting a wakeup and before the Bot's next turn takes it has lost it: a wakeup is durable
  until the host accepts it, not after.
- **Review.** Execution status and acceptance are separate: the host records `completed` / `failed`, and the Bot
  records `accepted` / `needs_changes` with `bot_review_task` after it has checked the branch.
- **Hosts.** The terminal binds host hooks for its primary session (`bot_session_client`, `deliver_bot_wakeup`) and
  resumes a Bot when its session is opened, bound, its panel is mounted or the broker connection comes up; a
  secondary session is hosted by its workspace's server process, which binds its own hooks and resumes a Bot after
  its conversation has joined the broker on a slot that stays open. Both prime the coordinator's worker map before
  the Bot becomes reachable, so a reply from a worker that was already running is consumed as a worker reply and not
  as an ordinary message.

## 4-PR Delivery Roadmap

| PR | Scope | Packages |
| --- | --- | --- |
| **PR 1** | Session `mode` / `bot_id` persistence & `AgentRunContext.metadata` injection, `BotRole` registry contract, `RightPanelProvider` ABC + `TuiGroups` hook, SDK/Server session `mode` plumbing | `zettcode-engine`, `zettcode-plugin-api`, `zettcode-sdk`, `zettcode-server`, `zettcode-app` (loader/groups) |
| **PR 2** | Left sidebar VS Code-style `BOTS` + `WORKSPACES` collapsible sections & Right extensible sidebar slot, draggable divider, width budget, auto show/hide, focus & keybinds | `zettcode-app` |
| **PR 3** | Bot registry (`~/.zettcode/bots.json`), git worktree manager, persistent task ledger & concurrency/dependency queue, worktree daemon launcher + broker completion wakeups, Server endpoints | `zettcode-sdk`, `zettcode-server` |
| **PR 4** | `zettcode-bots` plugin: built-in `orchestrator` role, mode-gated agent tools & prompt injection, right-sidebar `BotTasksPanel` with details/cancel, `/bot` & sidebar creation/editing, end-to-end tests | `zettcode-bots`, `zettcode-app`, `zettcode` |

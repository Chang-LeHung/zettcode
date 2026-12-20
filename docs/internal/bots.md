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
   - `zettcode-sdk` & `zettcode-server`: Bot registry (`~/.zettcode/bots.json`), git worktree manager, persistent task ledger (`pending`/`running`/`completed`/`failed`/`cancelled`) with dependency & concurrency queue (default 3), daemon orchestration (`--permission` per Bot, default `full`, broker `Choice` bridging), and HTTP/stdio endpoints.
   - `zettcode-app`: Left `BOTS` + `WORKSPACES` sidebar hierarchy, right sidebar slot & divider, unified pointer/hover management, and focus/keybinds.
   - `zettcode-bots`: Program-internal plugin distribution (`zettcode.plugin` + `zettcode.tui`) providing built-in role presets (e.g. `orchestrator`), mode-gated prompt injection & task dispatch tools, interactive right-hand `BotTasksPanel` (Running / Pending / Completed, task details & daemon output summary, cancel), and `/bot` management.

## 4-PR Delivery Roadmap

| PR | Scope | Packages |
| --- | --- | --- |
| **PR 1** | Session `mode` / `bot_id` persistence & `AgentRunContext.metadata` injection, `BotRole` registry contract, `RightPanelProvider` ABC + `TuiGroups` hook, SDK/Server session `mode` plumbing | `zettcode-engine`, `zettcode-plugin-api`, `zettcode-sdk`, `zettcode-server`, `zettcode-app` (loader/groups) |
| **PR 2** | Left sidebar VS Code-style `BOTS` + `WORKSPACES` collapsible sections & Right extensible sidebar slot, draggable divider, width budget, auto show/hide, focus & keybinds | `zettcode-app` |
| **PR 3** | Bot registry (`~/.zettcode/bots.json`), git worktree manager, persistent task ledger & concurrency/dependency queue, worktree daemon launcher + broker completion wakeups, Server endpoints | `zettcode-sdk`, `zettcode-server` |
| **PR 4** | `zettcode-bots` plugin: built-in `orchestrator` role, mode-gated agent tools & prompt injection, right-sidebar `BotTasksPanel` with details/cancel, `/bot` & sidebar creation/editing, end-to-end tests | `zettcode-bots`, `zettcode-app`, `zettcode` |

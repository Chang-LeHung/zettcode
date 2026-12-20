# Background daemons & gateway bots

Run Claude Code, Codex, or Antigravity CLI as supervised background daemons that communicate over ZettCode's local broker, or manage them from the Web Gateway.

## Spawn an external daemon

::: code-group

```bash [Claude Code]
zettcode daemon spawn --harness claude-code --name claude
```

```bash [Codex (macOS / Linux)]
zettcode daemon spawn --harness codex --name codex \
  --permission workspace-write --collaboration-mode plan
```

```bash [Antigravity CLI (macOS / Linux)]
zettcode daemon spawn --harness agy --permission auto --name reviewer
```

:::

All external daemons register with the same local broker as native sessions:

- Address them with `@name` from any terminal session or add them to `#groups`.
- While busy, `followup` queues the message and `steer` interrupts the active turn before running the new message (completed actions are not undone).
- Inspect local transcripts without starting the vendor process via `/hub` → **Daemons** → press <kbd>h</kbd>.
- Stop and resume with `zettcode daemon stop <id>` and `zettcode daemon spawn --resume <id>` — ZettCode preserves the local ID, harness, permission mode, and vendor resume handle.

## Harness-specific daemon rules

### Claude Code (`--harness claude-code`)

- **Permissions**: Defaults to Claude Code's **Auto** mode (`--permission auto`). Use Auto only in trusted workspaces. Pass `--permission deny` to expose only broker messaging and question tools without Claude's shell/file tools or workspace settings.
- **Model & resume**: Pass `--model <name>` from `zettcode daemon model --harness claude-code` to pin a model, or omit it for Claude Code's default. To change permission mode on resume, stop the daemon and pass `--permission auto|deny` with `--resume`.
- **History**: ZettCode stores local `events.jsonl` and metadata under `~/.zettcode/daemon/external-history/` (or `$ZETTCODE_DAEMON_DIR`). Keep these files so ZettCode can verify resume integrity.

### Codex (`--harness codex`)

- **Platform**: Supported on macOS and Linux (Windows Codex is interactive-only for now).
- **Permissions & Plan mode**: Defaults to `workspace-write`; pass `--permission read-only` to disallow writes and escalations. Pass `--collaboration-mode plan` (independent of sandbox) to route blocking questions to `/inbox`. Stop and resume to change either setting.
- **Model & effort**: Pass `--model <id>` from `zettcode daemon model --harness codex` and optionally `--effort <level>` from Codex's catalog.
- **Messaging**: New Codex daemons can call `list_sessions`, `list_groups`, and `send_message` to reach `@session` or groups they belong to.
- **Rules safety**: Refuses `workspace-write` if an active Codex config layer contains `.rules` files.

### Antigravity CLI (`--harness agy`)

- **Permissions**: `--permission auto` is required when spawning a new AGY daemon.
- **Model, effort & role**: Pass `--model` from `zettcode daemon model --harness agy`, optional `--effort`, and `--system` (fixed at creation; start a new daemon to change the role).
- **Resume**: `zettcode daemon spawn --resume <id>` reopens the exact saved AGY conversation and fails instead of silently starting fresh if missing.

## Handling live approvals & questions (`/inbox`)

When an external daemon needs a tool escalation or asks a blocking question (Claude Code Auto approvals/questions, Codex `workspace-write` escalations or Plan questions, AGY approvals/questions), open `/inbox` in any ZettCode terminal connected to the same broker:

- Press <kbd>Enter</kbd> on an item to review the full command, working directory, or question.
- Choose **Deny** or **Allow once** (one-time approval never changes the daemon's mode or saves a rule).
- If no terminal is connected to the broker, or the daemon accepts a new message while waiting, the request is withdrawn/denied.

See [Approvals & sandbox](/guide/terminal/approvals) for full `/inbox` keyboard controls.

## Gateway bots (`zettcode[code-agents]`)

Install `zettcode[code-agents]` (included in `zettcode[all]`) on the gateway machine to create and restore **Codex**, **Claude Code**, and **Gemini** bots directly from the Web Gateway's **New bot → Backend** page.

See [Web gateway & Graph](/guide/multi-agent/gateway) for credentials, model selection, and bot restart behavior.

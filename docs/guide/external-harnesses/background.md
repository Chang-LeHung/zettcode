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

## Live turns and usage

- While a watcher is connected (the Web Gateway), an external daemon publishes its running turn — `begin`, streamed `text`, `thinking`, `tool`/`tool_end`, and one `end` — and the watcher replaces the live view with the local journal record when the turn ends.
- The vendor-reported usage (tokens and cache, context occupancy, and measured speed and model calls where the vendor provides them) is saved in the daemon record and local journal and restored on resume. A daemon's totals appear in `/hub` row details and the Gateway Dashboard, and a foreground session's in the status line and turn footer; see [Context and usage](/guide/config/context-and-usage#external-harnesses) for the per-vendor table and caveats.

## Harness-specific daemon rules

### Claude Code (`--harness claude-code`)

- **Permissions**: Defaults to Claude Code's **Auto** mode (`--permission auto`). Use Auto only in trusted workspaces. Pass `--permission deny` to expose only broker messaging and question tools without Claude's shell/file tools or workspace settings.
- **Model & resume**: Pass `--model <name>` from `zettcode daemon model --harness claude-code` to pin a model, or omit it for Claude Code's default. To change permission mode on resume, stop the daemon and pass `--permission auto|deny` with `--resume`.
- **History**: ZettCode stores local `events.jsonl` and metadata under `~/.zettcode/daemon/external-history/` (`$ZETTCODE_DAEMON_DIR` replaces `~/.zettcode/daemon` when set). Keep these files so ZettCode can verify resume integrity.

### Codex (`--harness codex`)

- **Platform**: Supported on macOS and Linux (Windows Codex is interactive-only for now).
- **Permissions & Plan mode**: Defaults to `workspace-write` with Codex's **Approve for me** reviewer (`approvalPolicy="on-request"`, `approvalsReviewer="auto_review"`); residual command escalations and Plan questions route to **Needs you**. Pass `--permission read-only` to disallow writes and escalations (`approvalPolicy="never"`). Pass `--collaboration-mode plan` (independent of sandbox) to route blocking questions to **Needs you**. Stop and resume to change either setting.
- **Model & effort**: Pass `--model <id>` from `zettcode daemon model --harness codex` and optionally `--effort <level>` from Codex's catalog.
- **Messaging**: New Codex daemons can call `list_sessions`, `list_groups`, and `send_message` to reach `@session` or groups they belong to.
- **Rules safety**: Refuses `workspace-write` if an active Codex config layer contains `.rules` files.

### Antigravity CLI (`--harness agy`)

- **Platform**: Supported on macOS and Linux only (AGY's ACP transport needs POSIX process and stdio isolation).
- **Permissions**: `auto` is the only mode and the default for a new AGY daemon; passing `--permission auto` is optional and other modes are refused.
- **Model, effort & role**: Pass `--model` from `zettcode daemon model --harness agy`, optional `--effort`, and `--system` (fixed at creation; start a new daemon to change the role).
- **Resume**: `zettcode daemon spawn --resume <id>` reopens the exact saved AGY conversation and fails instead of silently starting fresh if missing.

## Handling live approvals & questions (Needs you)

When an external daemon needs a tool escalation or asks a blocking question (Claude Code Auto approvals/questions, Codex `workspace-write` escalations or Plan questions, AGY approvals/questions), open **Needs you** from the left sidebar (or press `Ctrl+X y`) in any ZettCode terminal connected to the same broker:

- Press <kbd>Enter</kbd> on an item to review the full command, working directory, or question inline inside the right sidebar (no stacked popup).
- Choose **Deny**, **Allow once**, or **Full access** when offered (native shell approvals also offer **Sandbox (safe)** and confirmed **Full access**, which upgrade the live daemon's shell permission and persist to its daemon record; external harness **Full access** requires a separate confirmation, applies only to that daemon's active vendor connection, is never saved to vendor settings, and is never carried across a daemon restart). **Allow once** never changes the daemon's mode or saves a rule.
- If no terminal is connected to the broker, or the daemon accepts a new message while waiting, the request is withdrawn/denied.

See [Approvals & sandbox](/guide/terminal/approvals) for full **Needs you** keyboard controls.

## Gateway bots

Open **New bot → Backend** in the Web Gateway and pick **Codex**, **Claude Code**, or **AGY**. All three are built in; the form lists the installed harnesses and marks one this platform cannot host unavailable (Codex and AGY daemons need macOS or Linux).

- **Permission:** each harness keeps its own modes instead of ZettCode shell levels — Claude Code **Deny / Auto** (default Auto), Codex **Read-only / Workspace write** (default Workspace write on macOS / Linux, with **Approve for me** escalations), AGY **Auto**. The gateway cannot widen them, and `--no-full` refuses creating and restarting external bots.
- **Model:** the picker loads the harness's model catalog for the chosen workspace, or leave **Default** to use the harness's own model configuration. Discovery falls back to the adapter's static model list when the vendor catalog cannot be read.
- **Restart:** a stopped harness bot restarts on the same conversation and keeps its harness, permission, model, effort, and Plan mode. A bot stopped before its first turn has nothing to resume.
- **Groups:** a listed harness bot can be added at group creation (the picker lists online ones) or with **Invite**; it receives group messages while connected and answers through the broker messaging tools its harness exposes (Codex exposes them; Claude Code and AGY as their adapters support).
- **History and stats:** threads read ZettCode's local external journal, with streamed answer deltas merged into one message; pictures are not served for harness threads; the Dashboard uses the counters in the daemon record.
- **Delete:** removing a harness bot deletes its daemon record; its local external journal stays on disk under `~/.zettcode/daemon/external-history/`.

**Gemini** is the one plugin-backed vendor backend: install `zettcode[code-agents]` (included in `zettcode[all]`) on the gateway machine. It is text-only and uses `GEMINI_API_KEY` or `GOOGLE_API_KEY`.

See [Web gateway & Graph](/guide/multi-agent/gateway) for credentials, model selection, group rules, and restart behavior.

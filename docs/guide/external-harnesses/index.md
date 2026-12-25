<script setup>
const cards = [
  {
    title: "Foreground sessions",
    description: "Switch between Claude Code, Codex, and Antigravity CLI in one terminal with per-harness / commands, @ mentions, /effort, and local approvals.",
    link: "/guide/external-harnesses/foreground",
    badge: "Interactive",
  },
  {
    title: "Background daemons & gateway bots",
    description: "Spawn external harnesses as supervised daemons, manage them in /hub or the Web Gateway's New bot form, and message them alongside native agents.",
    link: "/guide/external-harnesses/background",
    badge: "Daemons & Gateway",
  },
];
</script>

# External harnesses

ZettCode lets you run **Claude Code**, **Codex**, and **Antigravity CLI (AGY)** inside the same terminal UI, as background daemons, and as Web Gateway bots, on the same session history and multi-agent broker you use for native ZettCode sessions.

Each vendor keeps its own authentication, model catalog, tools, and resume state; ZettCode provides the unified terminal interface, local event history, approval/question panels, gateway bot management, and inter-session messaging.

<DocCards :items="cards" :columns="2" />

## Capability matrix

| Capability | Claude Code | Codex | Antigravity CLI (AGY) |
| --- | --- | --- | --- |
| Foreground terminal (`/model`) | Yes | Yes | macOS / Linux |
| Background daemon (`--harness`) | `claude-code` | `codex` (macOS / Linux) | `agy` (macOS / Linux) |
| Gateway bot (**New bot → Backend**) | Built in | Built in (macOS / Linux) | Built in (macOS / Linux) |
| Telemetry (tokens, cache, context, speed, calls) | Tokens, cache, context, speed, calls | Tokens, cache, context, speed (no calls) | Context only |
| Native `/` commands & `@` mentions | Discovered live + passive | `/compact` + `@skill` discovery | ACP `available_commands_update` |
| Reasoning effort (`/effort`) | Managed by vendor | Catalog-backed picker | Catalog-backed picker |
| Local approvals & structured questions | Tool/shell/file + `AskUserQuestion` | Escalations + Plan questions | Approval + structured questions |
| Session resume (`/resume`) | Local history + vendor resume | Local history + thread resume | Local history + vendor resume |
| Broker messaging (`@session` / `#group`) | Yes | Yes | Yes |

## Prerequisites

ZettCode never signs you in to a vendor or forwards your ZettCode API key to external harnesses:

- **Claude Code**: Install Claude Code and authenticate with your local Claude setup.
- **Codex**: Configure your local Codex provider (ChatGPT sign-in or a Responses API provider in Codex config). ZettCode does not run `codex login`.
- **Antigravity CLI (AGY)**: Install Antigravity CLI 1.5.30 on macOS or Linux, sign in with `agy`, and place `agy` on `PATH` (or at `~/.local/bin/agy`).

## Next steps

- [Foreground sessions](/guide/external-harnesses/foreground) — switch harnesses in `/model`, use native `/` and `@` completion, and configure modes.
- [Background daemons & gateway bots](/guide/external-harnesses/background) — run external harnesses as persistent daemons or gateway bots.
- [Context and usage](/guide/config/context-and-usage#external-harnesses) — what each vendor reports for tokens, cache, speed, and model calls.
- [Approvals & sandbox](/guide/terminal/approvals) — how approval panels and `/inbox` work across harnesses.

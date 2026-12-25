# Foreground sessions

Start an interactive Claude Code, Codex, or Antigravity CLI session directly inside `zettcode`.

## Switch harnesses with `/model`

Start a fresh draft with `/new`, open `/model`, and pick any discovered external model (or pass a qualified ID directly, such as `/model codex:gpt-5.4`).

- Model discovery queries the vendor catalog without sending a prompt.
- Switching harnesses happens on a new conversation (`/new`) or by resuming an existing one (`/resume`).
- `/resume` lists both native and interactive external sessions for the current workspace (excluding daemon conversations). Opening a saved external session shows the latest 200 recorded events immediately without starting the vendor process; scroll up or press <kbd>PgUp</kbd> to load earlier events.

## Per-harness `/` commands and `@` mentions

When an external harness is active, ZettCode adapts completion and submission to that harness instead of forcing native ZettCode commands:

| Command / mention | Behavior in external harnesses |
| --- | --- |
| **Host session commands** (`/model`, `/new`, `/resume`) | Always handled by ZettCode so you can switch models, start fresh, or resume any session. |
| **Host shell commands** (`/codex`, `/effort`, `/help`, `/hub`, `/inbox`, `/tree`, `/theme`, `/pet`, `/statusline`, `/quit`, `/exit`) | Always handled by ZettCode's terminal shell. |
| **Harness slash commands** | Discovered on demand when you type `/` (and updated live once connected), then forwarded to the harness — for example Codex `/compact`, Claude Code's slash commands/skills, and AGY ACP commands. |
| **`/clear`** | Blocked in external harnesses to avoid desyncing local and vendor state — use `/new` instead. |
| **`@` mentions** | Offers workspace `@file` paths plus harness-discovered mentions (such as Codex `@skill`). Native `@session` chips and host prompt expansion are disabled. |

::: tip Discovery stays passive
ZettCode only runs read-only input discovery when you open `/` or `@` completion. Passive discovery never executes workspace hooks or sends a prompt.
:::

## Codex modes (`/codex`)

New terminal Codex sessions default to `workspace-write` on supported POSIX hosts and `read-only` on Windows (and unsupported hosts), with `default` collaboration mode. Before sending the first message, set sandbox and collaboration modes independently:

| Command | Effect |
| --- | --- |
| `/codex workspace-write` | Allow normal edits inside the workspace (POSIX only); Codex's **Approve for me** reviewer auto-approves routine escalations, and a residual escalation opens a local **Deny / Allow once / Full access** panel. |
| `/codex read-only` | Read-only sandbox with no writes or escalations (`approvalPolicy="never"`). |
| `/codex plan` | Enable Plan mode with local structured question panels (independent of sandbox). |
| `/codex default` | Leave Plan mode. |
| `/codex` | Print the active sandbox and collaboration modes. |

- Sandbox network access stays off, and Codex extensions without a per-action approval callback (MCP servers, hooks, plugins, apps, browser/computer use, multi-agent) are disabled for the session without modifying your Codex config.
- If `workspace-write` cannot open safely (for example, inherited `.rules` files), ZettCode stops before sending your message. Run `/codex read-only` in the same draft to restore your message in the composer and resubmit.
- Both selections persist on `/resume`; start `/new` to change them.

## Claude Code & Antigravity CLI behavior

- **Claude Code**: Defaults to Claude Code's **Auto** permission mode (`permission_mode="auto"`); actions Claude already permits run without prompting in ZettCode. ZettCode renders `AskUserQuestion` prompts and vendor escalations — supported tool, shell, or workspace file approvals (including `Subagent: <tool>` attribution) — in local panels.
- **Antigravity CLI (Auto)**: Runs in AGY's **Auto** permission mode (not ZettCode's `safe` sandbox). AGY may run tools without asking; when it does ask or send a structured question, ZettCode opens a local **Deny / Allow once / Full access** or question panel. With the broker connected, AGY can also exchange text messages with other sessions via ZettCode messaging tools.

::: warning Full access is connection-scoped
**Full access** in an approval panel requires a separate confirmation and applies only to the active harness connection: the rest of that foreground turn, or the daemon's connection until it stops. It is never written to vendor settings and never carried across `/resume`, a new session, or a daemon restart.
:::

## Usage, speed, and model calls

The status line and turn footer show the usage the vendor reported: tokens and cache, context occupancy, and measured speed and model calls where the harness provides them. Claude Code reports tokens, cache, context, speed, and model calls; Codex reports tokens, cache, context, and speed without a call count; AGY reports context occupancy only. See [External harness usage](/guide/config/context-and-usage#external-harnesses).

## Reasoning effort (`/effort`)

- **Codex & AGY**: `/effort` populates levels directly from the vendor's model catalog. Set it before the first message or between turns; `/resume` restores the saved choice.
- **Claude Code**: Reasoning effort is managed by Claude Code rather than ZettCode's picker.

Press <kbd>Esc</kbd> or <kbd>Ctrl-C</kbd> to dismiss an open panel or interrupt a running turn (completed actions are not undone).

## Next steps

- [Background daemons & gateway bots](/guide/external-harnesses/background) — run Claude Code, Codex, or AGY in the background or as gateway bots.
- [Approvals & sandbox](/guide/terminal/approvals) — approval rules across native and external sessions.
- [Context and usage](/guide/config/context-and-usage#external-harnesses) — what each vendor reports for tokens, cache, speed, and calls.

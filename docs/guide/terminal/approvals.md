# Approvals & Permissions

Control how ZettCode executes shell commands, handles interactive external harness prompts, and routes background daemon requests through the Operator Inbox.

## Shell permission levels

In native ZettCode sessions, `bash` is the only tool that asks for approval. Change the level between turns with `/permission <level>`:

| Level | Shell behavior |
| --- | --- |
| `deny` | Blocks all shell commands. The model continues using file tools. |
| `ask` | Prompts before every shell command. Default for new sessions. |
| `safe` | Runs commands without prompting inside an OS sandbox. |
| `full` | Runs commands with full account access, no prompt, and no sandbox (`auto` is accepted as an alias). |

`/permission` governs the shell tool only — file edits and MCP tools do not prompt, so `deny` is not a read-only mode. Resumed sessions retain their last permission level.

## Approval prompt

At `ask`, ZettCode displays the command and its working directory before running:

![The approval prompt under a conversation: the command, the directory it runs in, and the five numbered answers with their keys](/screens/approval.svg)

| Key | Action |
| --- | --- |
| `y` | Run this command once. |
| `p` | Run and allow this exact command text for the rest of the session (matches command text, not directory). |
| `s` | Run and switch to `safe` (sandboxed, no prompts). Not offered when already at `safe`. |
| `a` | Run and switch to `full` (unrestricted, no sandbox). |
| `Esc` | Refuse. The model is notified that the command was denied. |

## What the `safe` sandbox allows {#the-safe-sandbox}

On macOS (`sandbox-exec` / Seatbelt) and Linux (`bwrap` / bubblewrap), sandboxed commands:

- **Can write** only to the workspace and the temporary directory.
- **Can read** the rest of the filesystem except credential directories (`~/.ssh`, `~/.aws`, `~/.gnupg`).
- **Cannot access the network**, unless `network = true` is set under `[shell]` in `config.toml`.
- **Cannot modify** `.git/hooks`, `.git/config`, or shell startup files, even inside the workspace.
- **Receive** only a minimal set of environment variables.

On Windows and on Linux without `bwrap`, no OS sandbox is available: `safe` auto-runs only commands whose every segment is on a read-only allowlist (`ls`, `cat`, `grep`, `git status`, etc.) and prompts for everything else, including `;`, `&&`, redirects, and `$(…)`.

`safe` prevents writes, not disclosure — a read-only command can still print secrets stored in the workspace. Use `ask` in untrusted repositories where `.git/config` could name external executables.

## External harness approvals {#external-harness-approvals}

External harness approvals are separate from `/permission` (which controls ZettCode's own `bash` tool). Interactive Claude Code sessions use Claude's native tools and default permission rules; actions Claude already permits run without prompting in ZettCode.

When Claude requests approval, ZettCode opens a bottom approval panel displaying the tool name, full input (including skills, MCP tools, and subagent launches), and any reason or blocked path supplied by Claude:

- **Subagents**: Approving a subagent launch does not approve its subsequent tool calls. Subagent tool requests appear individually as `Subagent: <tool>` with the subagent's `agent_id` in the scope.
- **File & shell limits**: `Read`, `Edit`, and `Write` approvals stay scoped to the workspace. `Bash` displays the full command (without effective working directory or sandbox status); requests to run Bash in the background or explicitly disable sandboxing are denied. If a request cannot be displayed in full or no approval panel is available, ZettCode denies it rather than falling back to a native prompt.
- **Controls & timeout**: **Deny** is selected by default; `Esc` and `Ctrl+C` deny. **Allow once** permits only the displayed call without changing permission rules. Use `PgUp` / `PgDn` to review long payloads — all content must be viewed before approving. Requests are auto-denied if another interactive panel is open or after 60 seconds without a decision.
- **Full access**: Offered only by adapters that support it (not currently offered by Claude Code). Requires separate confirmation, applies only to the active connection, and never persists across resume.

## Claude Code questions {#claude-code-questions}

When Claude Code calls `AskUserQuestion` in an interactive session, ZettCode opens a dedicated question panel:

- `PgUp` / `PgDn` scrolls long prompts.
- Arrow keys select an option; `Tab` switches to custom text input.
- For multi-select questions, `Space` toggles options and `Enter` submits.
- Multiple questions in one call appear sequentially. `Esc` or `Ctrl+C` declines the entire batch even if earlier questions were answered.

Batches are automatically declined if another interactive panel is open or if the batch is not completed within 60 seconds. Answers do not grant tool permissions and are not sent to `/inbox`.

## Operator inbox {#operator-inbox}

Run `/inbox` to inspect local notes and respond to live background daemon questions and tool approvals. When pending items exist, a red dot, `/inbox`, and the pending count appear in native and external conversation headers (and on panels with room). The count combines local SQLite notes and live broker choices; answering in another window clears live choices across windows, and local notes refresh within a few seconds.

- **Pending** (default tab): Select a local note and press `Enter` to read, `Enter` again to choose an option or mark handled, and `Enter` to record (`Esc` backs out). Opening a note does not clear it.
- **History** (`Tab` or click): Shows handled notes with recorded choices and the latest 200 read-only tool approval receipts (older receipts remain in SQLite). History items do not count toward the badge.

Post notes from a shell or script:

```sh
zettcode inbox post 'Build finished' 'The test report is ready.'
zettcode inbox post 'Review time' '**Which slot works?**' --markdown --option Morning --option Afternoon
```

Pass `-` as the body to read from stdin. The inbox is shared across workspaces per OS account at `~/.zettcode/inbox.sqlite3`; set `ZETTCODE_INBOX_DB` in both the terminal and posting process to override the path.

Stored notes are display-only — selecting an option records a label without running commands or changing permissions. With [messaging](/guide/multi-agent/messaging) enabled, live [daemon choices](/guide/multi-agent/daemons) appear above local notes and update live over the broker without waiting on SQLite. Ordinary choices do not grant permissions; only Claude Code Auto requests marked **Tool approval** can authorize one exact call. Foreground approvals stay in their own panels.

When the broker acknowledges a terminal's **Deny** or **Allow once** response, that terminal writes a local receipt containing only the confirmation timestamp (UTC), requesting session ID, outcome, and deduplication request ID (no prompt, arguments, or answer text). Receipts are shared across terminals using the same inbox DB, are never replayed, do not prove tool execution, and are not a broker-wide audit log.

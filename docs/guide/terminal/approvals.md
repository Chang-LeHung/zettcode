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

External harness approvals are separate from `/permission` (which controls ZettCode's own `bash` tool). Each harness starts in its own automatic default — Claude Code **Auto** (`permission_mode="auto"`), Codex **workspace-write** with **Approve for me** (`approvalsReviewer="auto_review"`) on POSIX, and Antigravity CLI **Auto** — and actions the harness already permits run without prompting in ZettCode. Only vendor escalations reach the host.

When a vendor escalation reaches ZettCode, it opens a bottom approval panel displaying the tool name, full input or command scope, and any reported reason, blocked path, or directory:

- **Claude Code scope**: Subagents: approving a subagent launch does not approve its subsequent tool calls. Subagent tool requests appear individually as `Subagent: <tool>` with the subagent's `agent_id` in the scope. Escalations show the exact tool name, bounded literal input, and any reported reason or blocked path. In a restricted foreground session without Auto, `Read`, `Edit`, and `Write` approvals additionally stay scoped to the workspace, and `Bash` denies requests to run in the background or explicitly disable sandboxing.
- **Codex scope**: A workspace-write escalation must be a plain local command request matching the live `item/started` command and directory; file, network, and persistent grants are declined. Auto-review notifications (`item/autoApprovalReview/*`, `guardianWarning`, strict-review notices) are tolerated and never grant anything by themselves. Plan questions remain a separate local panel.
- **Controls & timeout**: **Deny** is selected by default; `Esc` and `Ctrl+C` deny. **Allow once** permits only the displayed call without changing permission rules. Use `PgUp` / `PgDn` to review long payloads — all content must be viewed before approving. Requests are auto-denied if another interactive panel is open or after 60 seconds without a decision. A request that cannot be displayed in full is denied rather than falling back to a native prompt.
- **Full access**: Offered by Claude Code, Codex, and AGY; requires a separate confirmation (choose **Full access…**, review the warning, select **Confirm Full access**, then press <kbd>Shift</kbd>+<kbd>F</kbd>). It applies only to the active harness connection — the rest of the current foreground turn, or the daemon's connection until it stops or is resumed. Claude Code receives an in-memory session-scoped `bypassPermissions` mode update (never written to settings files), Codex switches later turns to no approvals with full access and auto-accepts residual requests on that connection, and AGY auto-approves matching requests on that connection. Full access is never carried across resume, a new foreground turn/session, or a daemon restart.

## Claude Code questions {#claude-code-questions}

When Claude Code calls `AskUserQuestion` in an interactive session, ZettCode opens a dedicated question panel:

- `PgUp` / `PgDn` scrolls long prompts.
- Arrow keys select an option; `Tab` switches to custom text input.
- For multi-select questions, `Space` toggles options and `Enter` submits.
- Multiple questions in one call appear sequentially. `Esc` or `Ctrl+C` declines the entire batch even if earlier questions were answered.

Batches are automatically declined if another interactive panel is open or if the batch is not completed within 60 seconds. Answers do not grant tool permissions and are not sent to **Needs you**.

## Operator inbox {#operator-inbox}

Click **Needs you** in the left sidebar (or press `Ctrl+X y`) to open the right-sidebar panel for pending workbench approvals/questions, live background daemon choices, local notes, and read-only replied history. When pending items exist, a red dot and `Needs you · N` appear in native and external conversation headers, matching the sidebar count. Answering in another window clears live choices across windows, and local notes refresh within a few seconds.

- **Pending**: When pending items exist, opens here by default. Select a local note and press `Enter` to read, then choose an option or mark handled inline (`Esc` backs out). Opening a note does not clear it.
- **History** (`Tab` or click; default when nothing is pending): Shows handled notes, recent answered questions/approvals from `reply_history`, and the latest 200 read-only tool approval receipts (older receipts remain in SQLite). History items do not count toward the badge.

Post notes from a shell or script:

```sh
zettcode inbox post 'Build finished' 'The test report is ready.'
zettcode inbox post 'Review time' '**Which slot works?**' --markdown --option Morning --option Afternoon
```

Pass `-` as the body to read from stdin. The inbox is shared across workspaces per OS account at `~/.zettcode/inbox.sqlite3`; set `ZETTCODE_INBOX_DB` in both the terminal and posting process to override the path.

Stored notes are display-only — selecting an option records a label without running commands or changing permissions. With [messaging](/guide/multi-agent/messaging) enabled, live [daemon choices](/guide/multi-agent/daemons) and pending workbench approvals/questions appear above local notes in the **Needs you** right-sidebar panel and update live over the broker without waiting on SQLite. Ordinary choices do not grant permissions; only requests marked **APPROVAL** authorize tool execution — **Allow once** for one exact call, **Always this command** (in-process native sessions), **Sandbox (safe)** for native shell sessions/daemons, or separately confirmed **Full access** (connection-scoped for external harnesses, persisted to the daemon record for native daemons, or remembered for native workbench sessions).

When the broker acknowledges a terminal's tool approval response, that terminal writes a minimal immutable receipt in `approval_receipts` containing only the confirmation timestamp (UTC), requesting session ID, `allowed`/`full_access` flags, and deduplication request ID. Alongside it, `reply_history` in the same local SQLite database keeps a bounded, read-only display history (including prompts and reply summaries for **Denied**, **Allowed once**, **Always allow**, **Sandbox (safe)**, **Full access**, and answered questions) so you can review past replies in the **History** tab. History is never replayed, does not prove tool execution, and is not a broker-wide audit log.

# Background agents

A daemon is a headless ZettCode session running in its own workspace while your terminal is closed. Reach it by sending a message from another session, the CLI, or the web gateway.

For Claude Code, Codex, and Antigravity CLI daemons, see [Background external harnesses](/guide/external-harnesses/background).

## Delegate from a conversation

```text
/bgagent implement a cache and add regression tests
```

`/daemon` is an alias for `/bgagent`. Pass a task description after the command; an empty task prints usage without starting a turn.

The current agent spawns a named daemon in the session's workspace, sends it the task with context and verification criteria, and returns the daemon's name and session ID without waiting for completion. The daemon sends results or blockers back later. Watch progress with `/hub` or follow up with `@<name>`.

- **Shell level inheritance:** `full` stays `full`, `safe` stays `safe`, and `ask` becomes `safe` so the daemon can run without a live inbox. Under `deny`, `/bgagent` refuses to start a daemon.
- **Queuing:** if a turn is already running, `/bgagent` queues behind it.
- **Worktrees:** `/bgagent` shares the current working tree by default. Specify in the task if edits require an isolated Git worktree.

To list daemons instead of delegating, open `/hub` or run `zettcode daemon list`.

## Start a daemon from the shell

```bash
zettcode daemon spawn --name builder --title "tool builder" --permission safe
```

`spawn` prints the session ID. The daemon accepts messages as soon as the command returns.

| Option | Effect |
| --- | --- |
| `-w DIR` | Working directory (default: current directory). |
| `--model NAME` | Model from `zettcode daemon model` (default: first configured model). With `--harness <id>`, an ID from `zettcode daemon model --harness <id>` (omitting it uses that harness's default). |
| `--effort LEVEL` | Reasoning effort: for native daemons, the middle of the model's supported range; an external harness uses the saved level or the vendor's default. |
| `--harness ID` | Run an external harness (`codex`, `claude-code`, `agy`) as a daemon instead of a native ZettCode session. See [Background external harnesses](/guide/external-harnesses/background). |
| `--collaboration-mode MODE` | `default` or `plan` for a harness that supports it (Codex); independent of the sandbox. |
| `--compact PERCENT` | Auto-compact threshold as a percentage of context window (`> 0` and `<= 100`, e.g., `60` or `60%`). Overrides `compact_percent` for this run only; pass again on `--resume` to keep it. Native daemons only; an external harness daemon refuses it. |
| `-n`, `--name LABEL` | Label shown in `daemon list`. |
| `--title TEXT` | Session title (default: generated after the first reply). |
| `--system TEXT` | Role appended to the system prompt on every turn. |
| `--permission LEVEL` | For native daemons: `deny`, `ask`, `safe`, or `full` (default for new daemons). An external harness takes its own modes (`read-only`, `workspace-write`, `deny`, `auto`) as listed in its section; new external daemons default to Claude Code Auto, Codex `workspace-write` on POSIX (with **Approve for me** escalations) or `read-only` elsewhere, and AGY Auto. Resumed daemons keep their saved level unless overridden. |
| `--resume SESSION` | Resume an existing stored session instead of starting a new one. |
| `--parent-session-id SESSION` | Record an online parent session by exact ID. Inside a ZettCode shell, `self` resolves to `ZETTCODE_SESSION_ID`. |
| `--json` | Output structured JSON. |

### Shell permission levels

| Level | Behavior |
| --- | --- |
| `full` | Default for new daemons. Runs commands with your user permissions, no sandbox, network allowed. Use only in trusted workspaces. |
| `safe` | Runs commands in the sandbox (writes restricted to workspace and temp dirs; network follows `[shell] network`, off by default). Commands like `pip install --user`, SSH `git push`, and `gh` fail. |
| `ask` | Every shell command requires a [live inbox approval](#daemon-choices). Approved commands run once with your user permissions without a sandbox. |
| `deny` | Disables the shell tool; the daemon can still read, edit, and message. |

### Parent links

`--parent-session-id` records lineage for `/tree` and `/hub` (**Subdaemons** tab). The parent must be online only when the link is first recorded; resuming preserves the link even if the parent is offline. Parent links do not route messages or stop child daemons when the parent exits.

A native daemon's conversation is a standard stored session. After `zettcode daemon kill <id>`, resume it interactively with `zettcode resume <id>`.

## Assign a role

```bash
zettcode daemon spawn --name reviewer --permission safe \
  --system "You review changes. Never edit files: report required changes file by file with line numbers."
```

`--system` appends role instructions to the daemon's system prompt on every turn (delegated subagents keep their own profile prompts). The role belongs to the daemon record—shown as `role` in `daemon list`—and persists across restarts (`daemon update --permission`, `broker restart`, `/hub`, or Gateway **Restart**). Opening the session interactively with `zettcode resume <id>` uses the standard prompt without the daemon role.

To change a daemon's role, stop and resume it with a new `--system` value:

```bash
zettcode daemon stop <id>
zettcode daemon spawn --resume <id> --system "You build. Run tests before calling a change done."
```

## Talk to a daemon

- **From a session:** reference it with `@<name>` or let the model call `send_message(to="<id>", message="...")`.
- **From a shell:** run `zettcode daemon prompt <id> "Run the unit tests"` to send one message without opening a session. The daemon does not reply to the shell, but the turn is saved.

A daemon processes one message at a time. While busy, up to 64 queued messages batch into the next turn, each labeled with its sender; beyond 64, the broker buffers messages until space opens. Transient failures (timeouts, dropped connections, rate limits) retry up to three times from the point of failure. An external-harness daemon also publishes its running turn to watchers (see [Web gateway](/guide/multi-agent/gateway)), so the gateway shows a live turn and replaces it with the local journal record when the turn ends.

## Manage daemons

| Command | Action |
| --- | --- |
| `zettcode daemon list` | List all daemons on the machine (status, workspace, model, context, shell level, parent, role). |
| `zettcode daemon log <id>` | Print recent log lines (`-n N` sets line count). |
| `zettcode daemon stop <id>` | Stop the daemon and keep its record (`dead`) for later `--resume`. |
| `zettcode daemon kill <id>` | Stop the daemon and remove its record; keep the stored session. |
| `zettcode daemon delete <id>` | Remove both the daemon record and the stored session permanently. |
| `zettcode daemon update <id>` | Update `--model`, `--effort`, `--name`, `--title`, or `--permission`. |
| `zettcode daemon model` | List models accepted by `spawn --model` (`--harness <id>` for an external harness; `--json` for scripts). |

- `stop` and `kill` refuse while a turn is active; pass `--force` to override.
- `--model` and `--effort` updates apply on the next turn for ZettCode daemons; external harnesses keep the conversation's model (and effort, where the harness supports it), so stop them and resume with `spawn --resume` to change either.
- `--permission` restarts a running daemon and is refused during an active turn.
- `--title` renames a running native daemon without restarting it or interrupting the active turn, updating `/hub` and the broker `@handle`. External harnesses and older daemons must be stopped first.
- A daemon that exits unexpectedly (reboot, Ctrl-C) stays recorded as `dead` until you `kill` or `delete` it.
- When upgrading the shared broker, wait for active turns to finish, close older foreground sessions and gateways, then run `zettcode broker restart` with the new version (and matching `ZETTCODE_BROKER_DIR` if set).

## Monitor with `/hub`

![The /hub Daemons tab showing context size, cache hit rate, and other details for three daemons](/screens/hub.svg)

Open `/hub` in the terminal and press `Tab` to switch across **Graph**, **Sessions**, **Daemons**, **Subdaemons** (daemons linked to the current session via `--parent-session-id`), and **History**.

### Table navigation and actions

| Key | Action |
| --- | --- |
| `h` | Open saved conversation history without resuming (running or stopped; also on **History**). |
| `Enter` | Start or resume the selected daemon. |
| `t` | Restart the daemon (stops a running one first). |
| `s` | Stop the daemon and keep its record. |
| `d` | Delete the record and conversation (press twice to confirm). |
| `i` | Open full row details (IDs, workspace, model, effort, compaction threshold, usage). |
| `[` / `]` | Scroll wide tables horizontally (`Shift` + wheel or `Alt+←` / `Alt+→` also work). |
| `/` | Filter rows in the active tab (`Esc` clears search before closing `/hub`). |
| `r` | Refresh snapshot. |

`Enter`, `t`, `s`, and `d` are refused if another daemon record on the machine shares the same session ID; `i` and `h` remain available. Inside history view, jump between messages addressed to the session with `Alt+↑` / `Alt+↓` (or `Ctrl+↑` / `Ctrl+↓`), drag or press `Ctrl+C` to copy, and press `Esc` to return.

### Metrics columns

- **`CTX`:** latest measured context tokens and percentage of the recorded model window. On **Daemons** and **Subdaemons**, `→ 80%` (or `— · compact at 80%` before the first call) marks the auto-compaction threshold. A `*` indicates a fallback reading from saved native session metadata when the daemon has not yet reported live context.
- **`MODEL`:** recorded model name plus the last reported reasoning effort (e.g., `GPT-6.2-sol · high`).
- **`CACHE`:** cache-read tokens divided by total input tokens across the selected conversation branch (including tool loops, excluding ephemeral `/btw` questions, compaction summaries and abandoned rewind branches). `0.00%` is a measured miss; `—` means no measured input or missing cache counters. External harnesses display vendor-reported counters only: a cache share comes from the harness's own snapshot (Codex thread totals, Claude Code tracked turns), and row details state its coverage or that no vendor cache measurement was reported.

Row details (`i`) also show **Tokens**, **Speed**, and **Model calls** from the daemon record. External harnesses show only what the vendor reported — Claude Code reports speed and model calls, Codex reports speed without a call count, and AGY reports neither; see [External harness usage](/guide/config/context-and-usage#external-harnesses).

### Hub Graph tab

The **Graph** tab renders recent messaging activity: one box per active or recently messaging session, edges labeled with message counts across the newest window (64 messages, expanding in steps of 64 up to 1024 to fill the view; lifetime totals appear in grey when space allows). Working sessions receive priority slots up to half the view. Navigate boxes with arrow keys, clear focus with `Esc`, and refresh with `r`.

## Browse the session tree

Open `/tree` in the terminal or run `zettcode daemon tree` from the shell to inspect parent-child lineage across workspaces.

- Press `Tab` / `Shift+Tab` to toggle **Active** (broker-connected sessions, running daemons, and needed offline ancestors) and **All** (adds locally indexed history).
- Navigate with `↑` / `↓`, fold or unfold a branch with `←` / `→` or `Enter`, and fold/unfold an entire subtree with `Shift+←` / `Shift+→`.
- `*` marks the current session; `…` indicates omitted ancestor steps; unknown parents are never guessed.
- Press `i` for full row details, `b` to read a truncated broker notice, and `Esc` to close.
- From the shell, pass `--all` for history, `--json` for flat rows with depths and parent IDs, or `--current SESSION` to mark an exact session ID.

`/tree` is read-only. Reopen it for a fresh snapshot.

## Live inbox choices {#daemon-choices}

When a native daemon (`--permission ask`), Claude Code, Codex (Plan mode or `workspace-write` command escalation), or Antigravity CLI sends a blocking question or tool approval request, open **Needs you** from the left sidebar (or press `Ctrl+X y`) in any ZettCode terminal connected to the same session broker.

Any interactive `zettcode` terminal with messaging enabled shares the per-user broker by default, even from a different workspace. If you set `ZETTCODE_BROKER_DIR`, use the same value in both processes.

### Answering questions

1. Select the live question in **Needs you** and press `Enter`.
2. Read long prompts with `PgUp` / `PgDn`.
3. Select an option with `↑` / `↓`, or press `Tab` to switch to the custom answer field. For multi-select questions, toggle options with `Space` and press `Enter` to submit.
4. Press `Esc` to return to the **Needs you** list without answering.

The first valid answer accepted by the broker clears the question. Typing in chat does not answer an inbox request. If no listener is connected, the last listener disconnects, or the daemon accepts a new message while waiting, the request ends unanswered.

### Tool approvals

Shell commands under native `--permission ask` and eligible external tool requests appear under **Tool approval**:

1. Press `Enter` to open the full command, working directory, and vendor-reported scope.
2. Page through the entire request with `PgUp` / `PgDn` (every part must be viewed before approving).
3. Choose **Deny**, **Allow once**, or — when offered — **Sandbox (safe)** / **Full access** (native shell approvals offer **Deny / Allow once / Sandbox (safe) / Full access**; external harness approvals offer **Deny / Allow once / Full access**).

**Allow once** runs that single command without a sandbox and does not change the daemon's permission level or approve future calls. For native shell approvals, **Sandbox (safe)** and separately confirmed **Full access** upgrade the live daemon's shell permission and persist it to the daemon record (without changing session resume metadata). For external harnesses, separately confirmed **Full access** applies only to that daemon's active vendor connection: it is never written to vendor settings and never carried across daemon stop/resume or restart. Native daemons review one command at a time until upgraded. A new incoming message (including `followup`) withdraws pending choices and denies further shell approvals in that turn.

> Direct protocol clients holding the broker token can also view and answer inbox requests; a submitted choice does not prove human input.

## Next steps

- [Swarm task groups](/guide/multi-agent/swarm): coordinate multiple background workers on one goal.
- [Messaging & groups](/guide/multi-agent/messaging): `@session` mentions, group chats, and broker CLI.
- [Web gateway](/guide/multi-agent/gateway): manage bots, chats, logs, and live graphs in a browser.
- [Background external harnesses](/guide/external-harnesses/background): run Claude Code, Codex, and Antigravity CLI as daemons.

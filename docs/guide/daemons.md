# Background agents

A daemon is a session with nobody at the keyboard. It works in a workspace of its own while your terminal is closed,
and you reach it by sending it a message. Use it for work that should happen beside you: a reviewer that reads a diff,
an explorer that runs the failing tests while you keep editing.

## Delegate from the conversation

```text
/daemon implement a cache and add regression tests
```

`/daemon` is an alias for `/bgagent`. The text after it is a task: `/daemon list the failing tests` delegates work.
To list daemons instead, use `/hub` in the conversation or `zettcode daemon list` from the shell.
The current agent starts a named daemon in this session's workspace and sends it the task with the context and
checks it needs. Both names work in the terminal and the server's command API; the conversation and usage messages
use `/bgagent`. The agent reports the name and session id after the handoff, without waiting for completion; the
daemon sends its result or blocker back later. Use `/hub` to watch it or `@` its name to follow up.

The handoff uses the session's shell level: `full` stays `full`, `safe` stays `safe`, and `ask` becomes `safe` so the
daemon can work without a live inbox. Under `deny`, the command refuses to start it. An empty task shows
usage instead of opening a turn. If a request is already running, `/daemon` waits its turn.

The command creates a prompt, not a process: the current agent performs the handoff. If startup or delivery fails,
it reports why rather than claiming the work is running. This is not a separate worktree automatically; say so in
the task if the daemon's edits need an isolated worktree.

## Browse the session tree

Open `/tree` in the terminal, or run `zettcode daemon tree` from the shell. **Active** shows the broker's
connected sessions and this machine's running daemons across workspaces, with any offline ancestors needed to
show how they are connected. A parent the tree cannot find is marked unknown, not inferred from a title or name.

Use Tab or Shift+Tab to switch between **Active** and **All**, which adds locally indexed history. The summary counts
sessions and shows how many a fold hides. Use ↑/↓ to move, ←/→ or Enter to fold and unfold a branch, and Esc to close.
Shift+← folds the entire selected subtree; Shift+→ unfolds it, including historical descendants that only appear in
**All**. `*` marks the current session independently of the cursor, and `…` in a branch means some ancestor steps were
omitted.

Wider terminals have room for `STATE`, the reported `MODEL` (with effort when it fits), and `WORKSPACE`. Press `i`
for the selected row's full session and parent IDs, workspace, harness, and any reported model and usage details.
Esc returns to the same row. Missing values are not inferred from session names or conversation text.

Reopen `/tree` for a new snapshot. If the broker roster cannot be read, the tree still shows local records and tells
you why. Press `b` for the full broker notice if it does not fit. History without reliable liveness information is
marked **unseen** in this view, not **offline**. From
the shell, pass `--all` for history, `--json` for flat rows with depths and parent IDs, or `--current SESSION` to mark
an exact ID. The shell does not guess which session is yours.

An online daemon can attach a child using the same `spawn --parent-session-id` option as any other live session.
The tree is read-only: it does not start daemons, change permissions, or show message traffic like `/hub`'s Graph.
Older conversations may be listed without their parent if it was not indexed and no daemon record supplies it.
The tree does not scan transcripts to recover these links.

## Start one

```bash
zettcode daemon spawn --name builder --title "tool builder" --permission safe
```

It prints the session id. The daemon is reachable as soon as `spawn` returns.

| Option | What it does |
| --- | --- |
| `-w DIR` | The directory it works in (default: current). |
| `--model NAME` | A model from `zettcode daemon model` (default: the first configured). |
| `--effort LEVEL` | The reasoning level (default: the middle of what the model takes). |
| `--compact PERCENT` | Automatically compact at this share of the model's context window, e.g. `--compact 60` or `--compact 60%`. Must be greater than 0 and at most 100. Omit it to use the model's configured `compact_percent`. The override does not change the configuration file and is not saved for restarts. To keep it when resuming, pass `--compact` again. |
| `-n`, `--name LABEL` | A label for `daemon list`. |
| `--title TEXT` | The session's name; otherwise it names itself after the first answer. |
| `--system TEXT` | A role, added to the system prompt of every request it makes (default: none). |
| `--permission LEVEL` | `deny`, `ask`, `safe` or `full` (the default for a new daemon). A recorded daemon resumes at its saved level unless you pass a new one. |
| `--resume SESSION` | Continue a stored session instead of starting empty. |
| `--parent-session-id SESSION` | Record a parent for this daemon. Use the exact ID of an online session. Optional. |
| `--json` | Print the same facts as JSON. |

`daemon list` shows the recorded parent. The parent only needs to be online when the link is first recorded;
resuming the daemon keeps the link even if the parent has gone offline. The link does not route messages or stop
the daemon when the parent exits. Inside a ZettCode session's shell, `self` means the exact calling session; it is
read from `ZETTCODE_SESSION_ID` and is never guessed from the directory or another session.

Choose the native daemon's shell level before starting it:

- `ask`: each shell command requires a [live inbox approval](#daemon-choices). An approved command runs once with
  your access, without a sandbox. Use `safe` instead when commands should stay sandboxed.
- `full` (default for a new daemon): every command runs with your access, no sandbox, network allowed. Use it only in a workspace you
  would give a shell to.
- `safe`: every command runs in the sandbox, which writes only the workspace and temporary directories; the network
  follows `[shell] network` (off by default). `pip install --user`, `git push` over SSH and `gh` will fail.
- `deny`: no shell at all; it reads, edits and talks.

A ZettCode daemon's conversation is an ordinary stored session. After `daemon kill` you can `zettcode resume <id>`
and carry on by hand.

## Run a Claude Code daemon

```bash
pip install zettcode
zettcode daemon spawn --harness claude-code --name claude
```

The default harness is `zettcode`. `claude-code` uses the Claude Agent SDK and Claude Code's own authentication and
conversation store. Pass a Claude model name with `--model`, or omit it for Claude Code's default. A new daemon uses
Claude Code's own **Auto** permission mode (`--permission auto`), not ZettCode's `full`. It uses Claude Code's
built-in tools and leaves settings, instructions, skills, and configured MCP servers to Claude Code and its SDK.
ZettCode adds broker messaging and group tools. If the SDK cannot confirm Auto at startup, the daemon refuses to
start rather than switching modes. Use Auto only in a trusted workspace; Claude can run actions without asking
ZettCode. Choose `--permission deny` for only broker tools and the native question bridge, without Claude's shell,
file tools, or workspace settings. ZettCode's reasoning and compaction settings don't apply.

Both harnesses can message each other. `/hub` shows the harness type. When Claude Code is busy, `followup` waits and
`steer` interrupts the current turn, then runs the new message first in the same conversation. Interrupting does not
undo actions that already happened.

Stop a Claude Code daemon and run `zettcode daemon spawn --resume <id>` to resume it; the daemon record remembers
its harness and permission mode, including previously saved `deny`. To change mode, stop the daemon and pass
`--permission auto` or `--permission deny` with `--resume`. ZettCode also saves the visible conversation locally,
separately from Claude Code's resume data. This includes tool arguments and text results, which may contain
sensitive information. It also records the model each turn reports and shows it in the daemon's record and the
session tree; that report is displayed, not used to choose the model a resume runs. ZettCode passes the model given
with `--model`, or otherwise the model the daemon was already asked to run, and leaves the choice to the vendor when
neither names one. A call with no recorded result is unconfirmed, not necessarily undone. Deleting the daemon record
does not delete either copy of the history.
In `/hub`, highlight the daemon on **Daemons** or **Subagents** and press `h` to read its local history without
resuming it. Scroll with the mouse wheel or arrow keys, click a tool row to expand it, and press Esc to return.
Scroll up at the top to load older events. `zettcode resume` still does not open
external sessions. ZettCode keeps an `events.jsonl` log and a metadata file per session under
`~/.zettcode/daemon/external-history/` (under `$ZETTCODE_DAEMON_DIR` if set). Keep them: they let ZettCode detect when a previous turn's
Claude transcript is missing. If the local log is missing but its metadata remains, ZettCode refuses to recreate
it: restore the log from a backup or spawn a fresh daemon without resuming. If both ZettCode's local history and
the Claude transcript are removed, resuming may start with no prior context.

## Run a Codex daemon

```sh
zettcode daemon spawn --harness codex --name codex
zettcode daemon stop <id>
zettcode daemon spawn --resume <id>
```

Codex daemons are supported on macOS and Linux. Windows terminal Codex is separate; daemon stop on Windows
cannot yet guarantee that its Codex process is cleaned up.

Use the same Codex credentials as for [terminal Codex](./models#use-codex-in-the-terminal). Omit `--model`
for Codex's default or pass a Codex model ID with no `codex:` prefix. The daemon accepts text over the broker and
replies in its one-to-one chat. `followup` queues; `steer` interrupts an active turn and waits for it to end before
starting the next one.

New Codex daemons default to `workspace-write` on supported platforms. Use `--permission read-only` to allow
ordinary sandboxed reads without writes, sandbox network access, or escalation. In `workspace-write`, Codex allows
ordinary workspace edits and sends eligible command escalations to [the Inbox](#daemon-choices). **Allow once**
runs the exact displayed command in its displayed directory outside the normal sandbox; ordinary sandboxed actions
need no approval. Sandbox network access stays off. Requests for extra permissions, persistent rules, network
access, or file-change approval are not offered as one-time approvals. The daemon refuses to open in `workspace-write`
if an active Codex configuration layer has `.rules` files, which could otherwise bypass review. Use a rules-free
Codex configuration for this mode; ZettCode does not modify your existing rules.

`--collaboration-mode plan` is independent of the sandbox. It sends Codex's native non-secret, blocking questions to
[the Inbox](#daemon-choices), even with `read-only`. Default mode does not enable the experimental Default-mode
question tool. Stop and resume to change either setting; omitted settings keep their saved values.

```sh
zettcode daemon spawn --harness codex --permission workspace-write --collaboration-mode plan
```

In a new Codex daemon, you can also ask Codex to send a message to `@session` or `#group`. It can call
`list_sessions`, `list_groups`, and `send_message` as the daemon's own session. It can write only to a group it
already belongs to; add it from the gateway or another member. A normal final reply is not a group broadcast.
Having these tools does not grant group management, inbox approvals, or sandbox network access.

`/hub` → **Daemons** → `h` shows the local transcript without opening Codex. Stop and resume keep the local ID
and use the saved Codex thread after the first submitted message. Missing Codex history fails rather than
starting over. If the daemon never received a message, there is no Codex transcript to restore. A thread already
used before messaging was introduced resumes without these tools; start a new daemon to get them.

An explicit `--model` and `--effort` select a level from Codex's model catalog. Stop and resume with a different
`--effort` to change it; Codex must confirm the exact level before the daemon accepts messages.

### Ask for a live inbox choice {#daemon-choices}

For a live question from ZettCode, Claude Code, or Codex in Plan mode, open `/inbox` in any ZettCode terminal
connected to the same session broker. An ordinary interactive `zettcode` terminal with messaging
enabled uses the same per-user broker as the daemon by default, even in a different workspace. If you set
`ZETTCODE_BROKER_DIR` (for example, to isolate a test in tmux), use the same value for both processes; a terminal on
another broker cannot see the request.

Press `Enter` on a live question to open its prompt and answer controls together. The inbox shows the source's handle,
title, model, and harness when available, or its session ID if the roster entry is missing. Use `PgUp` / `PgDn` to read
long prompts, `Up` / `Down` to choose, or type or paste your own answer when offered. `Tab` switches between choices
and the answer field; `Enter` sends, and `Esc` goes back without answering.
For a multi-select question, use `Up` / `Down` to move between rows and `Space` to check or uncheck each option.
Press `Enter` on the options to send the checked choices. To send a custom answer instead, press `Tab` to move to
the answer field, then type or paste and press `Enter`. No prefix is needed. If a ZettCode multi-select question has
more than 12 options or labels longer than 100 characters, it can show the suggestions in the prompt instead, with a
text-only answer field.
Claude shows a batch of questions one at a time. Rich previews and special text and number widgets are not supported.
No additional flags or credentials are needed. The first answer accepted by the broker takes the question off the inbox.
Typing a reply in chat does not answer the request.

If nobody is listening, the last listener disconnects, or the daemon accepts a new message while waiting, the request
ends without an answer. An interrupted batch sends no partial answers back to Claude. Ordinary questions and their
answers are not stored in the inbox and do not grant permission to run tools.

With native `--permission ask`, each shell command appears under **Tool approval**. Claude Code in Auto uses the
same review when it sends a tool permission request to the SDK. Press `Enter` to open the review directly. For native
shell calls, check the full command and working directory; the quoted strings preserve whitespace and special characters.
Choose **Deny** or **Allow once**. Use `PgUp` and `PgDn` for long requests; every part must be shown before you can
approve. Press `Esc` to return to the inbox without answering. Allowing a call does not change the shell level,
change Claude's rules, or approve later calls. ZettCode sets no answer deadline.
A native daemon reviews one command at a time, even if the model requests several in parallel. Each command needs
its own answer. A request is denied if nobody is listening or the last listener disconnects. A new accepted message,
even a `followup`, withdraws an outstanding choice and denies further shell approvals in that turn. The old turn must
end before another starts. Restart a native `ask` daemon from `/hub` or with `zettcode daemon spawn --resume <id>`.
For a ZettCode bot created in the [Gateway](/guide/gateway), the bot's **Restart** action also keeps its saved shell level.

A direct protocol client with the broker token can see and answer these requests too. A selection is not proof that a
human entered it.

## Run an Antigravity CLI daemon

```bash
zettcode daemon spawn --harness agy --permission auto --name reviewer
```

Use the same AGY 1.5.30 installation and local login as [terminal AGY](./models#use-antigravity-cli-in-the-terminal).
`--permission auto` is required for a new AGY daemon. This is AGY's own Auto mode, not a ZettCode shell level:
AGY can run tools without asking ZettCode. You can pass `--model` and optionally `--effort` as vendor IDs. The
daemon refuses to start if AGY doesn't offer or confirm the selected settings.

When AGY sends a structured question or a tool permission request, open `/inbox` in a connected ZettCode terminal.
Review the vendor-reported scope before choosing **Deny** or **Allow once**. An unanswered request is withdrawn on
interruption or disconnect; when nobody is listening it is refused. Allowing once does not change Auto or grant
permission for later requests. If the vendor leaves out information essential to your decision, deny the request.

Use `zettcode daemon spawn --resume <id>` after stopping it. This keeps the original local conversation and
reopens the exact saved AGY conversation; it does not silently start another. The `--system` role is fixed when
AGY creates its conversation. To change that role, start a new AGY daemon.

## Give it a role

```bash
zettcode daemon spawn --name reviewer --permission safe \
  --system "You review changes. You never edit files: you report what to change, file by file, with line numbers."
```

`--system` adds that text after the instructions in the system prompt of each turn the daemon answers, so one
background agent is a reviewer and another a builder without either being reminded in every message. (A subagent it
delegates to runs on its own profile's prompt, not the daemon's.) It is the daemon's, not the session's:
`daemon list` shows it as `role`, every restart on the same session keeps it — `daemon update --permission`, the
broker restart, `/hub`, the gateway's Restart — and `zettcode resume <id>` opens the same conversation with the usual
prompt and no role. To change it, stop the daemon and spawn it again on its session:

```bash
zettcode daemon stop <id>
zettcode daemon spawn --resume <id> --system "You build. You run the tests before you call a change done."
```

## Start a task group with `/swarm` {#swarm}

```text
/swarm Review this change for regressions and gaps in test coverage. Do not edit files.
```

Use `/bgagent` to hand off one assignment, or `/swarm` when a single goal benefits from several independent
assignments. The current session leads: it creates a fresh [group](/guide/messaging#group-chats), starts one to four
native ZettCode daemons with separate conversations, and posts the goal and planned assignments. It assigns work
by private message, not by broadcasting a prompt to the group. After dispatch it reports the group, worker IDs and
any failures without waiting. Workers send results or blockers back privately; the lead summarizes in the group
and the current conversation. No standing bot or gateway is required.

In a trusted workspace, run `/permission full` first: the lead needs to launch daemons outside the shell sandbox.
The command does not change your permission. Workers use `safe` and share the working tree. The preset asks workers
not to edit during research or review and assigns at most one writer for implementation. These are model instructions,
not a read-only sandbox or separate Git worktrees.

Keep the lead session online to receive reports. The preset has no durable task board, automatic timeout or recovery.
The daemons don't stop when the lead exits; use `zettcode daemon stop <id>` to stop them when you're done.

### How it compares

| Tool | How the team coordinates |
| --- | --- |
| ZettCode `/swarm` | One group per task. The lead explicitly assigns and collects work; the group is a record of progress rather than a scheduler. |
| [Claude Code Agent Teams](https://code.claude.com/docs/en/agent-teams) | Teammates communicate directly and can claim work from a shared task list with dependencies. `/swarm` has no shared task list or automatic claiming. |
| [Codex Multi-Agent](https://github.com/openai/codex/tree/main/codex-rs/core/src/tools/handlers/multi_agents_v2) | The parent manages child threads with dedicated tools for spawning, messaging, waiting and interruption. `/swarm` reuses ordinary daemon and group tools and returns after dispatch. |
| [oh-my-claudecode `/team`](https://github.com/Yeachan-Heo/oh-my-claudecode/blob/main/skills/team/SKILL.md) | Adds a staged planning, execution, verification and bounded repair workflow. `/swarm` asks the lead to summarize evidence; it doesn't enforce those stages or retry failed assignments. |

## Talk to one

Name it with `@` in your prompt, or send from another session's model with `send_message(to="<id>", message="...")`.
From a shell, `zettcode daemon prompt <id> "..."` sends one message without opening a session; the daemon does not
answer a shell sender, but the turn is stored.

A daemon handles one message at a time. While it works, up to 64 wait and then run together as one turn, each under a
line saying who sent it; past 64 the broker holds the message until there is room. It answers with `send_message`, so
the asking session reads the answer as a message of its own. A turn that failed in a way that may pass — a timeout, a
dropped connection, a rate limit — is retried up to three times from where it stopped.

## Manage one

| Command | What it does |
| --- | --- |
| `zettcode daemon list` | Every daemon on the machine: status, workspace, model, context, shell. |
| `zettcode daemon log <id>` | The last lines it wrote about itself; `-n N` sets how many. |
| `zettcode daemon stop <id>` | Stop it and keep its record (shown as `dead`); `spawn --resume` starts it again. |
| `zettcode daemon kill <id>` | Stop it and remove its record. The session stays. |
| `zettcode daemon delete <id>` | Remove the record and the conversation. Cannot be undone. |
| `zettcode daemon update <id>` | Change `--model`, `--effort`, `--name`, `--title`, or `--permission`. |
| `zettcode daemon model` | List the models `spawn --model` accepts; `--json` for scripts. |

A daemon that exits any other way, such as a reboot or Ctrl-C, keeps its record too: it is listed as `dead` in
`daemon list` and in `/hub` (Daemons tab). A daemon created as a gateway bot also stays in **Chats**; once it
has a conversation, it can be restarted there. Only `kill` and `delete` remove the daemon record.

![The /hub Daemons tab showing context size, cache hit rate, and other details for three daemons](/screens/hub.svg)

In `/hub`, press `Tab` to move through Graph, Sessions, Daemons, Subagents, and History. **Subagents** shows only
daemons explicitly linked to the current session via `--parent-session-id`, including stopped daemons. Their `CTX`
column shows the latest measured context size in tokens. It also shows a percentage when the recorded model window
is larger than that count. On **Daemons** and **Subagents**, `→ 80%` marks the daemon's reported automatic compaction
threshold, not the time of its last compaction. The runtime uses its own estimate to decide whether a request exceeds
that threshold; the measured `CTX` on the left comes from the latest model call. Until that call has been measured the
threshold is written as a hint instead, `— · compact at 80%`, because an arrow out of `—` would read as a conversion.
A narrow window keeps `CTX` and `CACHE` and leaves the hint out rather than shortening it to another number. Press `i`
for **Auto-compact at**, including the exact token limit. A `--compact` override is reflected here. A native record
from before the threshold was recorded says `Not reported`, which is not a guess at one, and an external harness,
whose compaction policy this program does not read, says `—`.

On **Daemons** and **Subagents**, `MODEL` writes the model the record names and, after it, the reasoning level its
process last reported — `GPT-6.2-sol · high`. That level is what the daemon runs at, not one a reader asked for and not
a default from the configuration, so a record that never reported one is shown by its model name alone; **History**
rows have no record at all and show only the model. A narrow window drops the level whole rather than cutting it into
another level's name, and keeps the model and the columns beside it. Press `i` for **Effort** on a line of its own.

For native ZettCode rows on **Sessions**, **Daemons**, **Subagents**, and **History**, `CACHE` uses the terminal status
line's cache-hit rate: cache-read tokens divided by total input tokens, including reads and writes. The two displays
round differently. The tally follows the selected conversation branch, not every branch ever written. It includes
recorded side questions and individual calls in tool loops, across model switches. Compaction keeps earlier calls on
the branch; the summary call itself is not counted. Rewind leaves out the abandoned branch, and a fork counts usage
only for replies it copied. `0.00%` is a measured miss; `—` means there is no input to measure or at least one counted
call lacks a recorded cache measurement. The status line omits its cache figure in those cases. Press `i` for details.

Hub can recover the selected branch's counters from older native conversations without changing them. Recovery is
bounded: very large histories may show `—`, and some values may appear on a later refresh. Hub never guesses from
message text, the old single-call percentage, or the older lifetime tally. Native broker peers without a branch
report show `—`. A stopped daemon keeps its own last branch snapshot. For an older daemon with no snapshot, Hub can
show the matching local conversation's current saved branch instead; its details say this is not a daemon report.

For external harnesses, `CACHE` uses only vendor-reported counters and never recovers them from transcripts. Codex
reports thread totals without a call count; a turn with no new usage report does not erase the last valid total.
Claude Code's rate uses only measured main-loop turns. Press `i` to see the counters and coverage.
Antigravity shows the model, effort, and context reported over ACP; its cache stays `—`.
When upgrading the shared broker, let running daemon turns finish and close old foreground sessions, gateways, and
other clients using that broker across all workspaces. In a terminal, run `zettcode broker restart` with the new
version and the same `ZETTCODE_BROKER_DIR` if you set it. If it finds running daemons, it asks before stopping and
resuming them. Reopen clients with the new version only after the restart succeeds.

On **Daemons** and **Subagents**, a `*` beside `CTX` means the value came from saved native session metadata, not from
the daemon. Hub uses it only when the daemon has not reported its context and the workspace and full session ID match.
It needs both the count and window for the same model, and is not the daemon's current context. This metadata fallback
is only for `CTX`. An older saved context reading is still shown unless the conversation is known to have moved since;
the details say when freshness cannot be verified. One whose conversation is known to have moved, or whose model or
window disagrees, is left empty. Press `i` to see the source or why a value is missing.

If the columns do not fit, use `[` / `]` or `Shift` + mouse wheel over the table to reveal
more columns without moving the selection. `Alt+←` / `Alt+→` also work when the terminal reports them. The name stays
on the left; unmodified arrow keys keep their usual behavior. On any table tab, follow the **i row details** hint to
open the selected row's identity, activity, and model usage. Full values such as the title, workspace path, and session
ID wrap instead of being cut off. Scroll to read them, then press `Esc` to return to the same row and table view.

| Key | On the Daemons and Subagents tabs |
| --- | --- |
| `h` | Read the saved conversation, whether the daemon is running or stopped. Also works for native sessions on **History**. |
| `Enter` | Start the daemon; an offline one resumes its session. |
| `t` | Restart it — a running one is stopped first. |
| `s` | Stop it and **keep** its record so you can resume it later. |
| `d` | Delete the record **and its conversation**. Two presses: the first asks, any other key forgets. |

`Enter`, `t`, `s` and `d` are refused while another daemon record on this machine uses the same session ID: those
actions are keyed by the ID, so the page will not guess which record is meant. Press `i` or `h` to read the row — both
use its own workspace and still work.

In either native or external history, use `Alt+Up` / `Alt+Down` (or `Ctrl+Up` / `Ctrl+Down`) to jump between user
messages, just as in the live conversation. Drag to select and copy, or press `Ctrl+C` to copy the selection. In
external history, scroll up at the top to load older events. `Esc` returns to the Hub list without resuming the session.

### The Graph tab

It is a picture of the recent past: a box per session, a line between two that have messaged each other, and the
number on the line is what they said in the newest stretch of messages — 64 of them, widened to 128, 192 and so on
until the picture has enough sessions to fill it, and no further than 1024. When the two have said more over time, the
whole history is written beside that number in grey, though there is only room for it on some lines.

So a session that has said nothing in that stretch is not drawn, and a daemon nobody has written to for a week keeps
its record on the other tabs without a box here; one that is working right now gets a box ahead of the talkers — up to
half the picture, so a machine with many of them working still draws the conversation. The line over the picture says
how many of the sessions the broker has recorded are shown (`9 of 208 nodes`). Arrow keys move to the nearest box and
dim the rest, `Esc` lets go of it, and `r` reads the machine again.

`/` searches the tab, `r` reads the machine again, and `Esc` clears the search before it closes the page.

`stop` and `kill` refuse a daemon in the middle of a turn; add `--force` to stop it anyway. A model or effort change
takes effect from the next turn. Changing permission restarts a running daemon, so the command refuses while a turn
is active. Wait for the turn to finish before changing permission.

`zettcode daemon update SESSION --title "New title"` renames a ZettCode daemon's session without restarting it or
interrupting its current turn. The command waits a few seconds for the daemon to confirm the saved title. `/hub`
shows it on refresh, and the broker updates the session's display title and may change its `@handle`. If the broker
is offline, it gets the new title when the daemon reconnects. If the command cannot confirm the change, check
`daemon list` before retrying. Stop the daemon first if it runs an older ZettCode version or uses an external harness
such as Claude Code. For a stopped external daemon this changes only its local display title, not the vendor's
conversation.

## Next steps

- [Talking between sessions](/guide/messaging): messages, groups and the broker.
- [Web gateway](/guide/gateway): start, watch and stop daemons from a page.
- [Codex, Claude Code & Gemini](/guide/code-agents): create vendor bots in the gateway.

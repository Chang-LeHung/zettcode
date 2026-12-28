# Bot Framework Architecture

This document describes the Bot-task architecture as implemented today: durable Bot records, a per-Bot task record
ledger, worktree dispatch through the Bot's own hosted session, and the plugin/UI surface built on top. The Bot
decides and records what happens to a task; the program only dispatches it.

## Goals & principles

1. **Mode-aware agent runtime over `zett-agent` without forking it.**
   - Every session carries a durable `mode` (default `"general"`, `"bot"` for Bot sessions) and optional `bot_id`,
     persisted in `SessionMetadata` (`metadata.json`).
   - Every `zett-agent` request injects `context.metadata["mode"]` (and `"bot_id"` when present) through
     `AgentClient.stream(..., metadata=...)` / `run(..., metadata=...)`.
   - Built-in coding tools (`CodingBundle`) remain available in `mode="bot"`; mode-specific behavior comes from
     plugins that inspect `session_mode(context)` and `on_state`/`on_tool` (role prompt and Bot task tools).
2. **First-class Bot entities with a VS Code-style left hierarchy and an extensible right sidebar.**
   - The left sidebar splits into collapsible top-level sections: `BOTS` (each Bot is a first-class entity targeting a
     workspace/repo with one persistent primary `mode="bot"` conversation) and `WORKSPACES`.
   - The right sidebar is a plugin-extensible slot (`RightPanelProvider` in `zettcode-plugin-api`); `zettcode-bots`
     contributes the `BotTasksPanel` for `mode="bot"` sessions.
3. **Strict layering (`packages/zettcode/tests/test_structure.py`).**
   - `zettcode-engine`: `session_mode` (`mode`, `bot_id`, `BotRole` contract & registry), `paths` defaults. Imports
     nothing from `sdk`, `daemon`, `broker`, `server`, `tui`, or `app`.
   - `zettcode-plugin-api`: `RightPanelProvider` and `RightPanelContext` ABCs plus re-exports of the engine's
     mode/role contracts.
   - `zettcode-sdk`: Bot registry (`bots.py`), task record store (`bot_tasks.py`), coordinator and worker transcript
     helpers (`bot_runner.py`), Git worktree manager (`worktrees.py`). The coordinator owns no broker session of its
     own: see *Host-owned dispatch* below.
   - `zettcode-server`: Bot registry and task routes (`app.py`, `schemas.py`, `serialize.py`) and the host binding
     for the Bot conversations it holds open (`runner.py`).
   - `zettcode-bots`: program-internal plugin distribution (`zettcode.plugin` + `zettcode.tui`) providing built-in
     role presets, mode-gated prompt injection and task tools, the interactive right-hand `BotTasksPanel`, `/bot`
     management, and left-sidebar `BOTS` creation/editing.
   - `zettcode-app`: left `BOTS` + `WORKSPACES` sidebar hierarchy, the right sidebar slot and divider, and the Bot
     host hook (`bot_session_client`) that binds dispatch for its primary session.

## Task record store (`zettcode.sdk.bot_tasks`)

Each Bot owns one JSON ledger of the worktree tasks it has dispatched: `~/.zettcode/bot-tasks/<bot_id>.json` (or a
`tasks_dir` passed to `BotTaskStore`). A record stands for a **user-assigned task** — a deliverable the user asked
the Bot for — not for the Bot's own internal review or verification passes; the prompts and tool guidelines teach
that distinction (see *Plugin surface* below), and the store itself accepts whatever is dispatched. Writes are atomic
(temp file + replace, mode `0600`) and serialized per ledger by a file lock beside it (reads take no file lock and see
a whole file); an unreadable ledger is preserved as `<bot_id>.json.corrupt.<stamp>` before being replaced.

The on-disk schema is versioned (`"version": 2`, tasks keyed by task id). A ledger whose `version` is not 2 (no
version marker, an older version, or a newer release's format) is **discarded on read**, not migrated: the store
returns an empty task list and the next write stores the current format. Records whose `task_id` key, `bot_id`, or
shape do not match are dropped on load.

`BotTask` is a frozen record with these fields:

| Field | Meaning |
| --- | --- |
| `bot_id`, `task_id` | Owning Bot and the task's id (`t-<8 hex>` allocated at dispatch, or an explicit valid id). |
| `title`, `prompt` | Human title and the instructions the worker received. |
| `status` | `running`, `completed`, `failed`, or `cancelled` (`VALID_TASK_STATUSES`). |
| `note` | Free-form Bot note (empty by default). |
| `branch`, `base_ref` | Git branch created/used for the worktree and the base ref it started from. |
| `worktree_path` | Worktree directory (`Path` or `None`). |
| `daemon_session_id` | Worker daemon session id when a daemon was spawned, else `None`. |
| `model`, `effort`, `permission` | Resolved worker settings for this dispatch. |
| `created_at`, `updated_at` | Unix seconds; `updated_at` moves on every status/note update. |

`BotTaskStore` exposes `allocate_task_id(bot_id)`, `create_task(bot_id, title, prompt, *, task_id=None, branch="",
worktree_path=None, daemon_session_id=None, model=None, effort=None, permission=None, base_ref=None)`,
`list_tasks(bot_id)` (ordered by `created_at`, then `task_id`), `get_task(bot_id, task_id)`, `update_task(bot_id,
task_id, *, status=None, note=None)`, `delete_task(bot_id, task_id)`, and `delete_bot_tasks(bot_id)`. Titles and
prompts must not be blank; task ids match `[A-Za-z0-9][A-Za-z0-9._-]*` and must be unique per Bot; an unknown
status raises `ConfigurationError` and an unknown task raises `BotTaskNotFoundError`.

There is **no queue, scheduler, lease, dependency graph (`depends_on`), result file, wakeup record, or review
state** in the ledger. A record is created once by dispatch and afterwards only its `status` and `note` change: the
Bot sets them through `bot_update_task` (or `PATCH /bots/{bot_id}/tasks/{task_id}`), and an explicit cancel marks the
record `cancelled`.

## Host-owned dispatch

The Bot's conversation is hosted by the process that holds it — the terminal's primary session, or a server slot.
That host, not a coordinator identity, is where a task is dispatched from and where its worker replies.

- **Hosting.** `bot_client(bot)` is the host hook: it returns the session's client when the process holds the Bot's
  conversation in `bot` mode with the matching `bot_id` (a locked or different session is not a host).
  `hosted(bot)` is true while that client answers with the Bot's `session_id`; `bind_host(*, bot_client=None)`
  replaces or clears the hook. `dispatch_task` requires the Bot record to have a `session_id` and this process to
  host it; otherwise it raises `SendError("offline", ...)` before creating anything. There is no separate
  `dispatch_prompt` hook.
- **Dispatch lifecycle.** `BotCoordinator.dispatch_task(bot_id, title, prompt, *, branch=None, base_ref=None,
  permission=None, model=None, effort=None)` serializes per Bot and then:
  1. validates the hosted Bot session and non-blank title/prompt;
  2. allocates a task id and creates the worktree (`WorktreeManager.create(bot_id, task_id, workspace, branch=...,
     base_ref=base_ref or bot.base_branch)`);
  3. resolves `permission`/`model`/`effort` from the arguments or the Bot record (`permission` is normalized, so
     `auto` means `full`) and spawns a worker daemon in the worktree (name `bot-<bot_id>-<task_id>`, title `<bot
     name>: <title>`, `parent_session_id=bot.session_id`);
  4. persists the `running` task record with the worktree, branch, base ref, daemon id, and resolved settings;
  5. formats the brief with `format_worker_prompt(bot, task, worktree)` and sends it through the Bot's own client:
     `send(daemon_session_id, brief, direct=True, mode="followup")`. A delivery that does not report `direct` raises
     `SendError("rejected", ...)`.
  6. On any failure after a worktree, daemon, or record exists, it cleans up all three best-effort (stop daemon,
     remove worktree, delete the created branch when the dispatch created it, delete the record). `ZettCodeError`
     subclasses are re-raised unchanged; other exceptions are wrapped in `ConfigurationError`; cancellation passes
     through unwrapped. A successful dispatch emits a change notification for the Bot.
- **Worker session.** The worker daemon runs the brief as a direct prompt and **stays idle after the turn** in the
  same worktree and branch. Follow-ups go to its `daemon_session_id` with the session `send_message` tool. Its
  final reply is sent back to the Bot session (its parent) and arrives there as an **ordinary incoming message**:
  neither the terminal nor the server intercepts or consumes it, and the program never updates the task record from
  it. The Bot inspects the branch diff and test output, then records the outcome itself with `bot_update_task`.
- **No reconciliation.** Opening or joining a Bot conversation starts no background work: there are no wakeups to
  deliver, no result files to apply, and no pending tasks to reconcile. A Bot reads its ledger with `bot_list_tasks`
  and `bot_get_task` when it is next prompted. `bot_get_task` adds live daemon state (from the daemon list) and a
  bounded excerpt of the worker's latest assistant reply by reading the worker's persisted session transcript
  (`read_worker_transcript`).

## Bot-managed status and note

Execution and judgement are the Bot's own: the program writes `running` when it creates the record, and `status` and
`note` change only through `BotTaskStore.update_task` (reached from `BotCoordinator.update_task` — the
`bot_update_task` tool and `PATCH /bots/{bot_id}/tasks/{task_id}` — and from `cancel_task`). Invalid statuses
(anything outside `running`/`completed`/`failed`/`cancelled`) and missing tasks are refused before any write. Every
successful update moves `updated_at`; the coordinator's update and cancel notify change listeners, and the worker
daemon is never touched by a status/note update. `bot_update_task(status=None, note=None)` leaves a field unchanged
when it is omitted; `note=""` clears the note.

## Cancellation, deletion, and teardown

- `BotCoordinator.cancel_task(bot_id, task_id, *, cleanup_worktree=False)` stops the recorded worker daemon (a missing
  daemon is ignored; any other stop failure propagates and leaves the record unchanged so the caller can retry), marks
  the record `cancelled`, and, when asked, removes the worktree. A failed worktree removal is logged and never blocks
  the cancellation (`cleanup_worktree` defaults to false, and the branch is kept).
- `BotCoordinator.delete_task(bot_id, task_id, *, remove_worktree=False)` stops the worker best-effort (any failure is
  logged), optionally removes the worktree best-effort, and deletes the record. The deleted `BotTask` is returned.
- `BotCoordinator.delete_bot(bot_id, *, cleanup_worktrees=False)` marks the Bot `deleting=True`, then stops every
  recorded worker and, when asked, removes every recorded worktree (both best-effort), deletes the Bot's ledger,
  detaches its session metadata back to `general`, and removes the registry entry. A deletion that fails after it
  starts leaves the record `deleting=True`, visible to `GET /bots` and `GET /bots/{bot_id}`, and deleting it again
  finishes the teardown; task routes treat a deleting Bot as unavailable (`404 not_found`).
- `max_concurrency` is stored on the Bot record as an advisory limit for the Bot's own prompt; nothing enforces or
  schedules against it. Likewise `worker_permission`, `model`, `effort`, and `base_branch` are defaults the dispatch
  resolves overrides against.

## Plugin surface (`zettcode-bots`)

- **Roles.** Built-in `BotRole` presets (`orchestrator`, `implementer`, `reviewer`, `debugger`, `maintainer`) whose
  prompts teach the task-record lifecycle: dispatch, review the worker's diff/tests yourself, record the outcome with
  `bot_update_task`, follow up with `send_message`, and treat `max_concurrency` as advisory. Every role also teaches
  that task records are for **user-assigned work only**: `bot_dispatch_task` records a user-assigned task in the Bot
  task ledger and Bot Tasks panel, so it is used for the user's deliverables (one task per deliverable or workstream
  requested by the user). Internal quality steps the Bot starts for itself — independent code review, re-review
  rounds, verification or fix passes on an existing deliverable — are **not** user tasks: the Bot does not call
  `bot_dispatch_task` for them and creates no task record. Instead it starts a plain daemon directly (`daemon spawn
  --name <label> --workspace <worktree> --parent-session-id self`, then `send_message` and wait for its reply, just
  like `/code-review` does), keeps it read-only where appropriate, and handles any fixes within the recorded task
  they belong to. The reviewer role states the same rule for its domain: a review deliverable the user assigned is
  recorded as a task, while its own follow-up re-review and verification daemons are plain daemons, not new task
  records. No role mentions the removed review tool, dependency graph, or wakeups.
- **Tools.** In `mode="bot"` (and never for a subagent run) the plugin registers `bot_dispatch_task(title, prompt,
  branch=..., base_ref=..., permission=..., model=..., effort=..., harness=...)`, `bot_list_tasks(status=None)`,
  `bot_get_task(task_id)` (record + live daemon info + bounded last reply), `bot_update_task(task_id, status=None,
  note=None)`, `bot_cancel_task(task_id, cleanup_worktree=False)`, `bot_delete_task(task_id,
  remove_worktree=False)`, and `bot_set_title(title)`. The `bot_dispatch_task` guidelines say the same as the role
  prompts: the tool is only for a user-assigned task, and internal review or verification daemons are spawned directly
  as plain daemons and never recorded. `bot_list_tasks` and `bot_get_task` describe their records as user-assigned
  tasks; the distinction is prompt guidance only, not a runtime check.
- **Conversation title (`bot_set_title`).** `bot_set_title(title)` lets a Bot name or rename its **own** current
  conversation — strictly distinct from worktree task titles (`bot_dispatch_task(title=...)` and the Bot Tasks panel).
  It takes no `session_id` argument and is enforced to target only the Bot's own bound conversation session. Titles
  are trimmed (embedded line breaks collapsed to spaces) and validated with the same 1–200 character (`MAX_TITLE`)
  bounds as `Session.rename` / `SessionStore.set_title`. Persistence flows through `BotCoordinator.set_bot_session_title`
  (preferring the hosted `Client.session.rename`, which updates `metadata.json` atomically and pushes the new title to
  the broker roster, with a scoped `SESSION_STORE` fallback for non-hosted daemon runs); a Bot-set title behaves like
  a user-set manual title so background automatic titling (`title_session`) will not overwrite it, and live TUI
  (primary and server-hosted secondary), sidebar, and Gateway views refresh immediately.
- **Panel.** `BotTasksPanel` groups rows by stored status (`Running`, `Completed`, `Failed`, `Cancelled`), newest
  first within a group, with collapsible sections and a details overlay carrying the task record, overview and log
  tabs, live daemon state, and the last worker reply. List keys: `Enter`/`i`/space open details, `o`/`L` open details
  on the log tab, `↑`/`↓` (or `j`/`k`) move the selection, `PgUp`/`PgDn` and `Home`/`End` (`g`/`G`) jump by a page or
  to either end, the wheel scrolls independently of the selection, `x`/`c` stop a running task, `s` open the worker
  session, `d` twice to delete, `r` refresh, `e` edit the Bot, `←`/`→` (or `h`/`l`) fold or expand sections
  (`→`/`l` on a task opens details), and `Esc` cancels a pending delete. Detail keys: `Tab`/`←`/`→` (or `h`/`l`)
  switch tabs (`1` overview, `2`/`o`/`L` log), `↑`/`↓` (or `j`/`k`), `PgUp`/`PgDn` (or `b`/space) and `Home`/`End`
  (`g`/`G`) scroll (the wheel and the scrollbar drag too), `s` open the worker, `x`/`c` stop a running task, `d` twice
  to delete, `r` refresh, and `Esc` cancels a pending delete before closing the overlay. There is no review verdict
  control.
- **Commands.** `/bot [list | new | tasks | dispatch | cancel | delete]` on any host, with the terminal's interactive
  `/bot` adding `edit` and `open`; `/tasks`, `/dispatch`, and `/cancel` are the mode-gated shortcuts for bot sessions
  (the TUI registers all three; a headless host registers `/tasks` and `/cancel`). `/bot new`, `/bot edit`, `/bot
  dispatch`, and the interactive `BotEditorPage` modal expose the Bot's default worker `harness` (adapting the offered
  worker permission choices to that harness's supported daemon permissions). The sidebar's `BOTS` section creates and
  edits Bot records.

## Server API

`packages/zettcode-server` exposes the registry and task ledger under `/bots` and `/bot-roles` (see
`docs/server/api.md` for payloads): Bot list/create/get/update/delete (counts summarised from the ledger:
`running`, `completed`, `failed`, `cancelled`, `total`), task list (optional `status` filter; counts over all tasks)
and get, `POST /bots/{bot_id}/tasks` (dispatch; `404 unreachable` when the Bot is not hosted, `409 worktree_error`
when the worktree fails), `PATCH /bots/{bot_id}/tasks/{task_id}` (status and/or note), `DELETE
/bots/{bot_id}/tasks/{task_id}?remove_worktree=false`, and `POST /bots/{bot_id}/tasks/{task_id}/cancel` with an
optional `{"cleanup_worktree": bool}` body. The runner binds `bot_client` for the coordinator it creates (injected
coordinators keep their own hooks) and leaves worker replies as ordinary inbox messages (`GET /messages`, answered
with `POST /messages/{id}`).

## Test map

- SDK: `test_bots_and_worktrees.py` (registry, worktree manager, task store + v2 discard, coordinator CRUD,
  dispatch lifecycle, host binding, update/cancel/delete, transcripts, worker prompt), `test_daemon_result_file.py`
  (the daemon's optional result file, which Bot dispatch does not pass).
- Bots plugin: `test_bot_task_tools.py` (tools, detail formatting, `bot_dispatch_task` guideline wording),
  `test_bot_open_worker.py` (panel worker switch), `test_bots_plugin.py` (roles and their user-assigned-task vs.
  plain-daemon prompt guidance, tools registration, panel grouping, `/bot`), `test_bot_host_binding.py` (plugin host
  binding, no relay interceptor).
- Server: `test_bots_api.py` (bots/tasks endpoints, dispatch, PATCH, DELETE, cancel, counts, offline/unhosted and
  worktree errors, worker reply as an ordinary message), `test_bot_host.py` (hosted slot, host binding, no wakeup or
  resume plumbing), `test_bot_task_serialize.py` (task payload and counts).
- App: `test_bot_host_hooks.py` (primary-session host hook, no wakeup plumbing),
  `test_bot_sidebar_and_right_panel.py` (sidebar hierarchy and right panel layout).
- Layering: `packages/zettcode/tests/test_structure.py`; load-bearing rules: `docs/internal/invariants.md` rows
  `BOT-W1`…`BOT-W11` and `B1`…`B4`.

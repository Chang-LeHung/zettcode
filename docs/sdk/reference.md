---
title: API reference
---

# API reference

Every public name of the SDK, grouped by module. Signatures are those of the released package; the descriptions point to the page that explains the behaviour in context.

The package exports the everyday names from `zettcode.sdk`. Everything else is in a submodule, which is just as light to import.

| Module | Holds |
| --- | --- |
| [`zettcode.sdk`](#zettcode-sdk) | `Client`, `Session`, `RunStream`, `prompt`, `prompt_sync`, `RunResult`, `Usage`, `Image`, `PlainCommand` and its results, common events and handlers, Bot registry and task types, worktree management, and common errors |
| [`zettcode.sdk.client`](#zettcode-sdk-client) | `Client`, `Sessions`, `PluginReport`, `prompt`, `prompt_sync` |
| [`zettcode.sdk.session`](#zettcode-sdk-session) | `Session`, `RunStream` |
| [`zettcode.sdk.events`](#zettcode-sdk-events) | every event, `AnyEvent` |
| [`zettcode.sdk.types`](#zettcode-sdk-types) | the values methods return |
| [`zettcode.sdk.history`](#zettcode-sdk-history) | `HistorySource`, `NativeHistory`, `HistoryRead` |
| [`zettcode.sdk.external_history`](#zettcode-sdk-external-history) | `HistoryPage`, `HistoryEvent` |
| [`zettcode.sdk.handlers`](#zettcode-sdk-handlers) | approval rules and handler types |
| [`zettcode.sdk.models`](#zettcode-sdk-models) | `list_models`, `available_models`, `add_model`, `update_model`, `remove_model` |
| [`zettcode.sdk.bots`](#zettcode-sdk-bots) | `BotRecord`, `BotRegistry`, registry helpers |
| [`zettcode.sdk.bot_tasks`](#zettcode-sdk-bot-tasks) | `BotTask`, `BotTaskStore`, `TaskStatus`, `VALID_TASK_STATUSES` |
| [`zettcode.sdk.worktrees`](#zettcode-sdk-worktrees) | `WorktreeInfo`, `WorktreeManager`, `sanitize_branch_name` |
| [`zettcode.sdk.bot_runner`](#zettcode-sdk-bot-runner) | `BotCoordinator`, coordinator helpers, worker prompt and transcripts |
| [`zettcode.sdk.errors`](#zettcode-sdk-errors) | SDK errors |

## zettcode.sdk

The names importable from the package itself:

```python
from zettcode.sdk import (
    CacheMode,
    Client,
    Session,
    RunStream,
    prompt,
    prompt_sync,
    RunResult,
    PlainCommand,
    PlainCommandContext,
    TextCommandResult,
    TurnCommandResult,
    Usage,
    Image,
    TextDelta,
    ReasoningDelta,
    ToolStarted,
    SubagentActivity,
    ToolProgress,
    ToolFinished,
    ServerToolStarted,
    ServerToolFinished,
    ApprovalRequested,
    QuestionAsked,
    Finished,
    approve_all,
    approve_commands,
    deny_all,
    add_model,
    available_models,
    list_models,
    update_model,
    remove_model,
    BotCoordinator,
    BotRecord,
    BotRegistry,
    BotTask,
    BotTaskStore,
    WorktreeInfo,
    WorktreeManager,
    BotNotFoundError,
    BotTaskNotFoundError,
    WorktreeError,
    ZettCodeError,
    ConfigurationError,
    RunError,
)
```

They are loaded on first use, so importing the package costs next to nothing. `dir(zettcode.sdk)` lists them without loading anything.

## zettcode.sdk.client

### `prompt`

```python
async def prompt(
    text,
    /,
    *,
    workspace=None,
    config=None,
    config_path=None,
    models=None,
    model=None,
    effort=None,
    permission=None,
    resume=None,
    images=(),
    mentions=False,
    on_approval=None,
    on_question=None,
    on_event=None,
    timeout=None,
    cache=None,
    **settings,
) -> RunResult: ...
```

Makes a client, runs one request, closes the client, and returns the result. Takes the arguments of `Client` and of `Client.run`. See [Running prompts](./running#one-shot-calls).

### `prompt_sync`

```python
def prompt_sync(text, /, **options) -> RunResult: ...
```

The blocking form of `prompt`, for code that is not async. Raises `RuntimeError` when called from inside a running event loop.

### `Client`

```python
class Client:
    def __init__(
        self,
        workspace=None,
        *,
        config=None,
        config_path=None,
        models=None,
        model=None,
        effort=None,
        permission=None,
        resume=None,
        **settings,
    ) -> None: ...
```

The agent for one workspace. An async context manager. Every configuration field is a keyword argument of its own, named and typed (`store=`, `max_iterations=`, `sessions_enabled=`, … — see [Settings](./client#settings)); a name that is not one is a `TypeError`.

| Raises | When |
| --- | --- |
| `ConfigurationError` | The configuration, or a model, effort or permission chosen from it, is not usable. |
| `WorkspaceConflictError` | Another open client works in a different directory. |
| `DaemonStartError` | A background agent was started and never became reachable. |
| `SendError` | `send` could not reach anyone; `reason` says why. |
| `SessionNotFoundError` | `resume` names a session that cannot be read. |

#### Properties

| Property | Type | Meaning |
| --- | --- | --- |
| `workspace` | `Path` | The resolved workspace directory. |
| `config` | `ZettCodeConfig` | The configuration in force. |
| `closed` | `bool` | Whether `aclose()` has run. |
| `session` | `Session` | The current conversation. |
| `sessions` | `Sessions` | The stored conversations. |
| `models` | `tuple[ModelInfo, ...]` | The models available — the file's and the ones plugins offer — with the active one marked. |
| `model` | `ModelInfo` | The active model. |
| `effort` | `str` | The reasoning level the next run uses. |
| `efforts` | `tuple[str, ...]` | The levels the active model accepts. |
| `permission` | `str` | The shell permission level. |
| `permissions` | `tuple[str, ...]` | `("deny", "ask", "safe", "full")`. |
| `harness` | `bool` | Whether the just-in-time harness is on. |
| `usage` | `Usage` | What the current session has spent. |
| `plugins` | `PluginReport` | The plugins that loaded, every one a switch can reach (`entries`), and the failures. |
| `bot_roles` | `tuple[BotRole, ...]` | Bot role templates registered by the loaded plugins. `BotRole` is defined in `zettcode.session_mode`. |
| `deliver(prompt, *, mode="steer", images=(), mentions=False, instructions=None, origin="event")` | `str` | Hands this session a message from something that is not the reader — another session, a timer, a webhook. `"steer"` goes into the request that is running; `"followup"` (or a message that arrives while nothing runs) becomes the next turn. Returns `"steered"`, `"queued"` or `"started"`. |
| `self_compaction` | `bool` | Whether the model may compact this session itself. |
| `self_compaction_choice` | `bool \| None` | This session's own choice, or `None` when it follows the configuration. |

#### Methods

| Method | Returns | Does |
| --- | --- | --- |
| `prompt(prompt, *, images, mentions, instructions, on_approval, on_question, on_event, timeout, raw, keep_events, defer_answers, cache, relay)` | `RunStream` | Sends a prompt on the current session. Await the result for a `RunResult`; iterate it for events. Optional `relay` records incoming broker provenance beside a `direct` user message. |
| `stream(...)` | `RunStream` | The same method as `prompt`. |
| `run(prompt, *, images, mentions, instructions, on_approval, on_question, on_event, timeout, keep_events, cache)` | `RunResult` (awaitable) | `await client.prompt(...)` as a call. Has no `raw`. |
| `use_model(name)` | `ModelInfo` | Chooses the model; takes a name or a `ModelInfo`. A name is looked for as a display name first, then as a model id; each must name one model (`ConfigurationError` otherwise). |
| `config_file` | `Path` | The configuration file the models are read from and written to. |
| `model_entries()` | `tuple[tuple[ModelInfo, Mapping], ...]` | Each model the file lists with the keys the file writes for it, in file order (a token left to an environment variable is absent). |
| `add_model(entry)` | `ModelInfo` | Adds a model to the file and to this client; the model in use does not change. |
| `update_model(which, changes)` | `ModelInfo` | Changes a model by name or by its place in `model_entries()`; a `None` value removes the key. |
| `remove_model(which)` | `ModelInfo` | Removes a model; returns the one in use afterwards. The only model cannot go. |
| `use_effort(name)` | `str` | Chooses the reasoning level. |
| `use_compact_percent(percent)` | `tuple[ModelInfo, str \| None]` | Moves the compaction point (a share of the window, above 0 and at most 100) from the next request on, and rewrites the configuration file. The second value says why the file was not written, or is `None`. |
| `use_permission(name, *, remember=True)` | `str` | Chooses the permission level; applies from the next shell command. `remember=False` leaves the session's remembered level alone, for a choice that covers this run only. |
| `mentions(query="", *, limit=50)` | `tuple[MentionInfo, ...]` | The `@` resources matching a query, for a completion menu. With `sessions_enabled=True`, the other running sessions come first, as they do in the terminal. |
| `set_plugin_enabled(name, enabled)` | `PluginEntry` | Records whether the next start does one plugin's work, and returns it as the list now shows it. Both write the program's configuration file (`config_file`): a plugin with a setting in its own key, any other in `[plugins] disable`. A `config_path=` a client was built with is read, not written by this call. Nothing loads or unloads in this process. Raises `ValueError` when the name cannot be switched. |
| `await join_sessions(on_message, *, direct=False)` | `bool` | Join the session broker, so other ZettCode sessions can find this one and send it messages. `on_message` is called with each `IncomingMessage` and returns a `Receipt`; `False` means sessions are switched off for this client. `direct=True` says this client runs a message with `IncomingMessage.direct` set as its reader's own prompt (see `send_back`). |
| `await send(to, text, *, direct=False, mode="steer")` | `Delivered` | Sends a message to another session by handle or id, as the reader's own words; needs `join_sessions`. `mode` says what a busy recipient does with it: `"steer"` (the default) hands it to the request that is running, and `"followup"` waits until that request ends. With `direct=True`, a session that can (`Peer.direct`) runs the text as its own prompt and sends its final answer back; for any other the flag is ignored (`Delivered.direct` says what happened). Raises `zettcode.sdk.errors.SendError` (its `reason` says why) when nobody could be reached. |
| `await send_back(message, text)` | `Delivered \| None` | Sends the final answer of a turn that ran a `direct` message back to its sender, as this session's agent. A sender that has gone is not an error: `None` says it was not sent. |
| `reachable` | `bool` | Whether the session broker is connected right now. |
| `handle` | `str` | The name the other sessions call this one by, or `""` before it is registered. |
| `peers()` | `tuple[Peer, ...]` | The other sessions registered with the broker, from memory (nothing is asked). |
| `watch_peers(callback)` | — | Calls `callback()` (no arguments) whenever the peers change or the broker is lost or found; `None` stops the calls. Read `peers()` and `reachable` for the state. |
| `send_limits` | `SendLimits` | What the broker accepts from a sender, so a front end can refuse before it sends. |
| `watch(session_id)`, `unwatch(session_id)` | — | Ask to be told, as it happens, what another session's turns say; kept across a lost connection. A session streams only while someone watches it. |
| `watch_streams(callback)` | — | Calls `callback(StreamEvent)` on the event loop for every event of a watched session's turn; `None` stops the calls. What is streamed is a view, not a record: pieces can be missed, and the stored conversation is what is true once the turn ends. |
| `relay(message, *, on_approval, on_question, on_event, timeout, raw, keep_events, defer_answers)` | `RunStream` | Runs one turn for a message another session sent, framed with who it came from. |
| `await usage_ledger()` | `WorkspaceUsage` | What every stored session of the workspace spent, by session, model and day. |
| `await session_stats(ids=None)` | `tuple[SessionStatsInfo, ...]` | Stored totals of some sessions, or of the current one. |
| `self_compaction_default` | `bool` | What a session that has made no choice does (`[compaction] self`). |
| `use_self_compaction_default(enabled)` | `Path` | Writes that default into the configuration file and applies it now; raises `ConfigurationError` when the file is missing or cannot be edited. |
| `use_self_compaction(choice)` | `bool` | Let the model compact this session itself (`True`), stop it (`False`), or follow the default (`None`). |
| `await check_models(*, timeout=30)` | `tuple[ModelCheck, ...]` | Ask every available model (the file's and the plugins') one short question. |
| `aclose()` | — | Stops a run in progress, leaves the broker and releases everything. Safe to call twice. |

`use_model`, `use_effort` and `use_permission` raise `ConfigurationError` for a choice that does not exist, with the valid ones in the message.

### `Sessions`

`client.sessions`.

| Method | Returns | Does |
| --- | --- | --- |
| `await list(*, limit=20)` | `list[SessionInfo]` | Stored sessions, most recently active first. |
| `new(*, mode="general", bot_id=None)` | `Session` | Starts an empty conversation in the given mode and makes it current. |
| `await delete(session_id, *, workspace=None, expected_bot_id=None)` | `None` | Permanently deletes a stored native session. See below for workspace selection and ownership checks. |
| `await open(session_id)` | `Session` | Continues a stored conversation and makes it current. |
| `await latest()` | `Session \| None` | Continues the most recently active one. |
| `await read_history(source, *, before=None)` | `NativeHistory \| HistoryPage` | Reads [local conversation history](./sessions#reading-history) without opening the session. |
| `await read(session_id)` | `StoredSession` | Reads a stored conversation without making it current: the expensive half of `open`. Safe beside a run. |
| `read_blocking(session_id)` | `StoredSession` | The same on the calling thread, for code that is already on a worker. |
| `install(stored)` | `Session` | Makes a `StoredSession` current: the cheap half of `open`. Raises `SessionBusyError` during a run. |

For `delete`, an omitted or blank `workspace` means the client's workspace. A different workspace (a string or
`Path`) selects that workspace's sessions under the same store root, without switching the client's conversation.
Deleting the client's current session switches to a fresh one first. With `expected_bot_id`, the target must still
be in `bot` mode and owned by that ID when the directory is removed; the check runs under the lifecycle lock.

`delete` raises `SessionNotFoundError` for an unknown or invalid session ID, `SessionBusyError` if deleting the
current session during a run, `SessionLockedError` if another process holds the session, `ConfigurationError` for
a mode or ownership mismatch, or `ClientClosedError` if the client was closed. An invalid nonblank
`expected_bot_id` raises `ValueError`.

`StoredSession(id, title, model, usage, records)`: `records` is the parsed file for a front end that draws the conversation itself; its type belongs to the engine, so do not depend on its shape.

### `HarnessLibrary`

`client.harnesses`: the user-level library of named harnesses (`zettcode harness` in a shell, shared by every
workspace). A download must be seen before it is kept, so installing and updating are two calls: the `preview_*` call
downloads and inspects (nothing is imported or kept) and returns a `HarnessPreview`; the other sends back its `commit`
and `digest` and keeps the download only when it is still what was shown. Each method raises `ValueError` with the
library's own words (git missing, a name taken, an update refused).

| Method | Returns | Does |
| --- | --- | --- |
| `await entries()` | `list[HarnessEntry]` | Every harness, with its manifests and files. |
| `await entry(name)` | `HarnessEntry` | One harness. |
| `await preview_add(source, *, name=None)` | `HarnessPreview` | `owner/repo`, `owner/repo@ref` or a GitHub URL, inspected. |
| `await add(source, *, commit, digest, name=None)` | `HarnessEntry` | Keeps what `preview_add` showed, pinned to its commit. |
| `await preview_update(name, *, force=False)` | `HarnessPreview` | What an update would change (`changes`, `up_to_date`). |
| `await update(name, *, commit, digest, force=False)` | `HarnessEntry` | Replaces the harness with what `preview_update` showed. |
| `await fork(name, new)` | `HarnessEntry` | Copies it under a new name, with no upstream. |
| `await remove(name)` | — | Deletes it; refused while it is in use or being updated. |

`HarnessEntry(name, origin, commit, state, in_use, repositories)`: `state` is `ok`, `changed`, `missing` or `damaged` when asked
for one harness with `entry(name)`, and empty in the `entries()` list, which does not read the harness's bytes.
`HarnessRepository(name, version, description, tools, files, error, file_count)`: `entries()` leaves `files` empty and
fills `file_count` (and leaves `HarnessEntry.state` empty, since reading it takes every byte); `entry(name)` has both. `HarnessPreview(action, name, source, commit, digest, version,
description, tools, banned, files, size, changes, up_to_date, caution, links)`: `links` is each symbolic link in `files`
and where it points, which a front end shows beside the file list. `commit` is the 40 and `digest` the 64 hexadecimal
digits a preview reports, anything else is a `ValueError` before a download starts. Downloads, updates, forks and removals
run one at a time per library (`client.harnesses` is one per client): a second while one runs raises `ValueError`
instead of waiting. `update` and `remove` take a `guard` that runs right before the files change. `in_use` is read when
asked from the configuration file the client was given, so a `/harness use` made after the start is seen. The library needs no model, so `zettcode-server` answers it before one is configured. Choosing the harness every
session works in (`/harness use`) and saving a session's own are commands, not methods here.

### `PluginReport`

Frozen dataclass: `loaded: tuple[str, ...]`, `failures: tuple[str, ...]`, `plain_commands: tuple[PlainCommand, ...]`,
`entries: tuple[PluginEntry, ...]`, `triggers: tuple[TriggerInfo, ...]`. `triggers` is empty until the runtime has
started; then it is where each trigger a plugin registered is — a `TriggerInfo(name, scope, state, detail)`, with
`scope` `process` or `machine`, `state` `pending`, `standby`, `running`, `skipped`, `finished`, `failed` or `stopped`,
and `detail` saying why for `standby`, `skipped` and `failed`.

## zettcode.sdk.models

The configuration file's models, for setting up a machine before there is a client. See [Models before there is a client](./client#models-before-there-is-a-client).

```python
def list_models(path=None) -> tuple[ModelInfo, ...]: ...
def available_models(workspace=None, *, path=None, failures=None) -> tuple[ModelInfo, ...]: ...
def add_model(entry, *, path=None) -> tuple[ModelInfo, ...]: ...
def update_model(name, changes, *, path=None) -> tuple[ModelInfo, ...]: ...
def remove_model(name, *, path=None) -> tuple[ModelInfo, ...]: ...
```

`list_models` reads only the configuration file. `available_models` also loads the installed plugins' model providers for `workspace` (without building a client or opening a session); each plugin load failure is appended to `failures` when given.

`entry` and `changes` are the file's keys (`model`, `token`, `display_model`, `base_url`, `anthropic`, `responses_api`, `chat`, `multimodal`, `temperature`, `context_window`, `compact_percent`, `reasoning_efforts`). `path` defaults to `$ZETTCODE_CONFIG` or `~/.zettcode/config.toml`. Every call returns the whole list, with no model marked active, and refuses a file it cannot read back; the last model cannot be removed. In `changes`, a key whose value is `None` is removed from the entry: `{"temperature": None}` goes back to the provider's own, and `{"anthropic": None, "chat": True}` moves a model to chat completions without leaving `anthropic = false` behind.

## zettcode.sdk.session

### `Session`

A handle on one stored conversation. Obtain it from `client.session`, `client.sessions`, or `Session.fork()`.

#### Properties

| Property | Type | Meaning |
| --- | --- | --- |
| `id` | `str` | The session's identity. |
| `title` | `str \| None` | Its name, or `None` until it has one. |
| `usage` | `Usage` | What this session has spent in total. |
| `locked` | `bool` | Whether another process has it open. |
| `retake()` | `bool` | Tries again to take the lock of a conversation another process had open; `True` once this client holds it. |
| `tasks()` | `tuple[TaskInfo, ...]` | The plan the model keeps for this session; `TaskInfo(status, content)`, `status` being `pending`, `in_progress` or `completed`. |
| `path` | `Path` | The file the conversation is stored in. |
| `current` | `bool` | Whether the next run would use it without switching. |
| `mode` | `str` | The session's operating mode (`general` by default; `bot` for Bot sessions). |
| `bot_id` | `str \| None` | The owning Bot ID, if set. |

`set_mode(mode, *, bot_id=None, remember=True)` returns the normalized mode and saves the mode and owner by
default. `remember=False` changes only the current session in memory. Raises `SessionLockedError` if the
session is locked or `ValueError` for an invalid value.

#### Running

| Method | Returns |
| --- | --- |
| `prompt(prompt, *, images, mentions, instructions, on_approval, on_question, on_event, timeout, raw, keep_events, defer_answers, cache, relay)` | `RunStream` |
| `stream(...)` | `RunStream` (same method) |
| `await run(prompt, *, images, mentions, instructions, on_approval, on_question, on_event, timeout, keep_events)` | `RunResult` |
| `await ask(question, *, on_event=None, timeout=None, cache="read", origin="reader", watched=None)` | `str` |
| `ask_stream(question, *, on_event=None, timeout=None, cache="read", origin="reader", watched=None)` | `RunStream` |
| `side_stream(question, *, cache="read")` | `RunStream` over saved history, in a separate non-persistent lane |
| `steer(prompt, *, images=(), mentions=False)` | `str \| None` |
| `await resumable()` | `ResumeInfo \| None` |
| `resume_stream(*, on_approval, on_question, on_event, timeout, raw, keep_events, defer_answers)` | `RunStream` |
| `await resume(*, on_approval, on_question, on_event, timeout)` | `RunResult` |

`cache` is `"read_write"` (the default), `"read"` or `"off"`; a side question starts at `"read"`, because its answer
is never replayed and is not worth writing into the cache. See `CacheMode` in `zettcode.sdk.types`.

`origin` says who is asking, and is recorded with the exchange: `"reader"` for the reader's own question, or the
name of the plugin asking for itself (`"recap"`). A resumed session restores the reader's side questions and leaves a
plugin's out, so the model's instructions to itself do not come back as the reader's words; draw the part of the
answer you want as a message of your own. `watched` overrides what the origin implies, and it is only about a reopen:
it does not make the front end draw the exchange — a terminal still drops a question it did not ask — so a plugin that
sets it and drew nothing gets a `btw` row restored that nobody ever saw live. Neither field says anything about the
stream: every event of the run still reaches whoever iterates it, and the front end is what decides whether to draw
them. A session file written before either field existed is restored as if nobody watched it.

`prompt` raises, at the call: `ValueError` (empty prompt, bad `timeout`), `TypeError` (a piece that is not text or `Image`), `ConfigurationError` (images for a model that cannot read them), `SessionBusyError`, `ClientClosedError`. Awaiting or iterating the run raises `RunError`, `RunTimeoutError`, `SessionLockedError`, a `ValueError` for a `cache` word the engine does not know (checked when the run starts), and whatever a handler raises.

#### Working on the conversation

| Method | Returns | Raises |
| --- | --- | --- |
| `await history()` | `list[Message]` | `SessionNotFoundError` |
| `await nodes_page(cursor=None, limit=50)` | `NodePage`; recent or earlier bounded conversation previews, all branches | `SessionNotFoundError` for read/cursor/limit failures, `ClientClosedError` |
| `await node(message_id)` | Original `TreeNode \| None`; may read the full log | `SessionNotFoundError`, `ClientClosedError` |
| `await tree()` | `list[TreeNode]`; `[]` before the first stored request | `SessionNotFoundError` for corrupt/unreadable files, `ClientClosedError` |
| `await rewind(message_id: str \| None)` | `bool`; select after a node or the empty root; `False` if already there (no write or reinstall) | `ValueError`, `SessionNotFoundError` on activation, `SessionBusyError`, `SessionLockedError`, `ClientClosedError`, `OSError` |
| `await rename(title)` | `str` | `ValueError`, `SessionLockedError`, `SessionBusyError` |
| `await name_it()` | `str \| None` | — |
| `await fork()` | `Session` | `SessionNotFoundError`, `SessionBusyError` |
| `await export(path=None)` | `Path` | `ValueError` when nothing is stored |
| `await context()` | `ContextReport \| None` | — |
| `await compact()` | `Compaction \| None` | `NothingToDoError`, `SessionLockedError`, `SessionBusyError` |

See [Sessions](./sessions).

### `TreeNode`

Frozen dataclass from `zettcode.sdk.session`, also exported as `zettcode.sdk.TreeNode`.

| Field | Type | Meaning |
| --- | --- | --- |
| `id` | `str` | Raw message node ID. |
| `parent_id` | `str \| None` | Previous node; `None` is the empty root. |
| `message` | `Message \| None` | Public message, or `None` for hidden/system messages. |
| `active` | `bool \| None` | Selected ancestry membership from `tree()`; unknown (`None`) from `nodes_page()` and `node()`. |
| `in_context` | `bool` | Raw `include_in_messages` flag; `False` for side requests such as `/btw` and recap. Defaults to `True` when constructed. |
| `created_at` | `datetime \| None` | Stored message creation time in UTC. Defaults to `None` when constructed without a timestamp. |

### `NodePage` and `NodeCursor`

Frozen dataclasses exported from `zettcode.sdk` and `zettcode.sdk.session`.
`NodePage.nodes: tuple[TreeNode, ...]` holds chronological raw previews (text capped at 160 characters, no images
or full tool payloads). SYSTEM/AGENT instructions are excluded; `limit` counts visible nodes. A call refills from
at most three raw pages, so empty/partial nodes can still have a cursor. `NodePage.cursor: NodeCursor | None`
points to earlier records; only `None` ends pagination.
`NodeCursor.session_id: str` captures the session; `NodeCursor.offset: int` is an exclusive byte boundary in its
append-only file. Fetch with `nodes_page(cursor=page.cursor)` only when needed; newer appends are excluded.
No full read, header check or branch scan is required. `in_context` means replay eligibility, not active membership.
`node(message_id)` obtains original text at confirmation and may parse the full file; `tree()` remains the full-tree API.
SDK pages retain conversation roles and side messages; the terminal `/rewind` picker filters every batch to display
only `role="user"` and `in_context=True`, including old/compacted prompts. Empty filtered batches retain their cursor.

### `RunStream`

One run. Returned by `prompt`, `stream` and `resume_stream`.

| Member | Meaning |
| --- | --- |
| `await run` | Takes the rest of the events and returns the `RunResult`. |
| `async for event in run` | Yields the events as they happen. |
| `async with run` | Closes the run on leaving the block. |
| `await run.aclose()` | Stops the run and frees the client. Safe to call twice. |
| `run.result` | The `RunResult`, or `None` until the run has ended on its own. |

## zettcode.sdk.events

Every event is a frozen dataclass deriving from `Event(session_id: str)`.

| Class | Fields beyond `session_id` |
| --- | --- |
| `TextDelta` | `text` |
| `ReasoningDelta` | `text` |
| `ReasoningStarted` | — |
| `ReasoningFinished` | — |
| `ToolStarted` | `call_id`, `name`, `arguments` |
| `SubagentActivity` | `call_id` of the parent `task` call, `activity` — a one-line live status, not a tool result |
| `ToolProgress` | `call_id`, `output` — live partial output emitted while a shell tool is running |
| `ToolFinished` | `call_id`, `name`, `output`, `ok`, `skipped=False` |
| `ServerToolStarted` | `call_id`, `name`, `arguments` — a tool the endpoint runs, such as a web search |
| `ServerToolFinished` | `call_id`, `name`, `arguments`, `output`, `ok` — the query, the pages, and whether it worked |
| `ApprovalRequested` | `call_id`, `command`, `timeout_seconds=None`, `remember_supported=False` |
| `QuestionAsked` | `call_id`, `question`, `options=()`, `allow_multiple=False` |
| `UsageUpdated` | `usage` |
| `CompactionStarted` | — |
| `CompactionDelta` | `text` |
| `CompactionFinished` | `applied`, `compaction=None` |
| `ModelStopped` | `reason`, `message=None` |
| `Steered` | `text` |
| `SteeringFinished` | — |
| `SteeringInterrupted` | `text` |
| `Notice` | `text`, `level` |
| `Finished` | `text` |
| `RawEvent` | `event` |

`AnyEvent` is the union of all of them.

### `ApprovalRequested`

| Member | Meaning |
| --- | --- |
| `approve(*, remember=False)` | Let the command run. `remember` applies only if `remember_supported`. |
| `deny()` | Refuse it. |
| `answered` | Whether it was settled, by you or the run's handler. |
| `approved` | `True`, `False`, or `None` while unanswered. |

### `QuestionAsked`

| Member | Meaning |
| --- | --- |
| `answer(text)` | Answer it. Raises `ValueError` for an empty answer. |
| `decline()` | Tell the model it was cancelled. |
| `answered` | Whether it was answered or declined. |

The first answer wins. Repeating it is harmless; the opposite raises `ValueError`. See [Approvals & questions](./approvals#answering-twice).

## zettcode.sdk.types

All are frozen dataclasses with `__slots__`, except `CacheMode`, which is the words a cache mode is written with.

### `CacheMode`

`"read_write"` (the default, and what a turn of the conversation uses), `"read"` (reuse a warm prefix without marking
this request's own content — what a side question uses, since its answer is never replayed) or `"off"` (no cache
directive at all). What a provider can honour is its own: one that caches automatically has no client-side write
control, so `"read"` and `"read_write"` behave the same there, and `"off"` only drops a routing key.

### `Usage`

`input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens` (all `int`, default `0`), `seconds: float`, `requests: int`, `context_tokens: int`, `cache_reported: bool` (default `True`; last, so the positional order stays).

| Member | Meaning |
| --- | --- |
| `total_tokens` | Input plus output. |
| `cache_hit_rate` | Cached share of the input, or `None` before any input or when the cache was not measured. |
| `output_rate` | Tokens per second of model time, or `None`. |
| `since(earlier)` | What was spent after `earlier`; counters never below zero, and the later reading's `cache_reported`. |

### `RunResult`

| Field | Type |
| --- | --- |
| `text` | `str` |
| `session_id` | `str` |
| `usage` | `Usage` |
| `tools` | `tuple[ToolRecord, ...]` |
| `stop` | `str \| None` |
| `stop_message` | `str \| None` |
| `questions` | `tuple[str, ...]` |
| `events` | `tuple[Event, ...]` |

Properties: `ok` (`stop is None`) and `failed_tools`.

### `ToolRecord`

`id`, `name`, `arguments: dict`, `output: str`, `ok: bool`, `skipped: bool = False`.

### `Image`

`Image(data: bytes, media_type: str)` and `Image.from_path(path)`. Media types: `image/png`, `image/jpeg`, `image/gif`, `image/webp`. Raises `ValueError` for empty data or another type.

### `ModelInfo`

`name`, `model`, `context_window: int`, `multimodal: bool`, `efforts: tuple[str, ...]`, `active: bool = False`, `provider: str or None = None`. `provider` names the plugin host that offered the model; it is `None` for an entry in the configuration file.

### `SessionInfo`

`id`, `title: str or None`, `created_at: datetime`, `updated_at: datetime`, `model`, `context_tokens`,
`context_window`, `cache_hit_rate`, `session_cache`, `mode: str = "general"`, and `bot_id: str or None = None`.

### `Message` and `ToolCallInfo`

`Message(role, text, tool_calls=(), tool_call_id=None, tool_name=None, ok=True, images=0)`.
`ToolCallInfo(id, name, arguments)`.

### `MentionInfo`

`token`, `kind`, `name`, `description`.

### `PluginEntry`

`name`, `origin`, `required`, `enabled`, `failure`, `setting`, `switchable`, `why`. One plugin as `plugins()` lists it: what it calls itself, the entry-point name it is published under (the name a switch is written with), whether the program cannot run without it, whether the **next start** does its work, why it could not load here when it could not, the configuration key that decides the plugin (`"skills.enabled"`) — empty for one that `[plugins] disable` holds — whether a panel may draw a switch at all, and why it may not when it may not.

### `IncomingMessage`

`sender_id`, `sender`, `text`, `via`, `hops`, `direct`, `mode`. A message another ZettCode session sent: what `join_sessions` hands its callback, and what `relay` answers. `via` is `"user"` when the sender's reader typed it, `"agent"` when its agent did, `"external"` for a program that is not a ZettCode session. `mode` is `"steer"` (the default: hand it to the request that is running) or `"followup"` (wait until that request ends); a front end that cannot steer holds it as a follow-up and answers `"queued"`.

### `Receipt`, `Delivered`

`Receipt(accepted, reason="", disposition="")` is what the `join_sessions` callback returns to the sender: whether the message was taken, why not, and whether its turn `"started"`, was `"steered"` into the running request, is `"queued"`, or was `"delivered"` to a chat window. `Delivered(to, disposition, direct)` is what `send` returns: the handle of the session that took the message, the same disposition, and whether the broker handed it over as the session's own prompt. `IncomingMessage.direct` is set when the sender is a person's one-to-one chat: run `text` with `session.prompt()` and give the final answer back with `send_back`; the `DIRECT_FAILED`, `DIRECT_UNFINISHED` and `DIRECT_EMPTY` lines in `zettcode.sdk.types` are what to send back when a turn failed, did not finish, or wrote nothing, and `is_direct_notice(text)` tells them from an answer.

### `Peer`, `SendLimits`, `StreamEvent`, `Relay`

`Peer(session_id, handle, title, workspace, status, kind, direct, work_started_at, started_at)` is another registered session (`status` is `"idle"` or `"working"`; `kind` is `"zettcode"` or `"external"`; `direct` says it runs a direct message as its own prompt). `SendLimits(max_text, rate_limit, rate_window, max_hops)` is what the broker accepts. `StreamEvent(session_id, kind, text, call_id, name, brief, ok)` is one thing a watched turn said: `kind` is `"begin"`, `"text"` (more of the answer), `"thinking"`, `"tool"` (started; `name` and a one-line `brief`), `"tool_end"` (`ok`), or `"end"` (what the turn produced is in the stored conversation). `Relay(sender_id, sender, via, hops, group)` is `Message.relay`: who sent a stored user message that came from another session (and which group chat, if any), `None` for what the reader typed.

`started_at` is the reporting client's start; `work_started_at` is the current turn's start. Both are epoch seconds or `None` when unknown; ending a turn clears only `work_started_at`. A daemon driver can call `Client.report_work(start)` around retries and naming, then `Client.report_work(None)` when the enclosing turn ends.

### `DaemonInfo` and `zettcode.sdk.daemons`

Background agents are run and listed from `zettcode.sdk.daemons`: `list_daemons()` returns `DaemonInfo` (including `session_id`, `workspace`, `status`, `name`, `title`, `model`, `effort`, `permission`, `pid`, `started_at`, `updated_at`, and `work_started_at`) for each one on this machine; `await spawn_daemon(...)` starts one and returns its `DaemonInfo` (`DaemonStartError` when it never became reachable); its `result_file` names a file the daemon writes its first direct turn's outcome to, once, before it answers the sender; it writes only for a direct turn from the session that started it (its `parent_session_id`), and records nothing when it was started without one; `await stop_daemon(session_id)` stops one; `daemon_log(session_id, *, lines=200)` reads the end of its log.

### `Totals`

What a tally in the usage ledger holds: `requests`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `reasoning_tokens` (all `int`), and `cache_reported` (`False` when a counted reply did not report its cache read), with `total_tokens` and `cache_share` (`None` with no input or when it was not measured) worked out.

### `SessionTotals`, `ModelTotals`, `DayTotals`, `WorkspaceUsage`

`SessionTotals(id, title, started, updated, tokens, models, entries)`; `ModelTotals(model, tokens)`; `DayTotals(day, tokens)`. `WorkspaceUsage(sessions, models, days, total)` is what `usage_ledger()` returns: sessions most recently active first, models busiest first, days oldest first.

### `SessionStatsInfo`

`id`, `entries`, `requests`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `reasoning_tokens`, `cache_reported`, with `total_tokens` and `cache_share` (`None` with no input or when it was not measured) worked out. One row of the terminal's `/resume` panel.

### `ModelCheck`

`model`, `model_id`, `ok`, `seconds`, `detail`, `input_tokens: int | None`, `output_tokens: int | None`. One model's answer to `check_models()`.

### `ContextReport` and `ContextShare`

`ContextReport(window, used, measured_by, shares=(), partial=False, from_provider=False)` with properties `free` and `fraction`, and `measured` (what the tokenizer counted, which `shares` add up to; `used` may be the provider's own count), `estimated` (the shares are a characters-per-token guess) and the methods `percent(tokens)` (a share of the window) and `share(tokens)` (a share of `measured`, which is where the context goes). `ContextShare(name, tokens, items=0)`.

### `Compaction` and `ResumeInfo`

`Compaction(summary, compressed, kept)`. `ResumeInfo(kind, description)`.

## zettcode.sdk.history

`HistorySource(session_id, workspace=None, harness="zettcode")` identifies local history. An omitted or blank workspace uses the client's workspace; an omitted or empty harness selects native history.

`HistoryRead` is `NativeHistory | HistoryPage`. `NativeHistory.messages` contains the active native branch, including compacted messages. It is a snapshot and does not accept a cursor.

## zettcode.sdk.external_history

`HistoryPage(events, older)` contains chronological `HistoryEvent(turn, kind, payload)` records. Pass a non-`None` `older` back as `before` with the same source to read the preceding page. A page can split a turn or a tool call and its result; pair tools by turn and call ID. See the [history guide](./sessions#reading-history) for the reading contract.

## zettcode.sdk.handlers

| Name | Meaning |
| --- | --- |
| `approve_all(request)` | Approves everything. |
| `deny_all(request)` | Denies everything. |
| `approve_commands(*commands)` | Returns a handler that approves the named commands and denies the rest. Raises `ValueError` for a blank rule or one containing a shell character. |
| `ApprovalHandler` | `Callable[[ApprovalRequested], bool \| None \| Awaitable[bool \| None]]` |
| `QuestionHandler` | `Callable[[QuestionAsked], str \| None \| Awaitable[str \| None]]` |
| `SHELL_META` | The characters that stop a command from matching a prefix rule. |

## zettcode.sdk.bots

`BotRecord` has `bot_id`, `name`, `workspace` (`Path`), `role`, `session_id`, `worker_permission`, `max_concurrency`,
`model`, `effort`, `custom_prompt`, `base_branch`, `pinned`, `deleting`, `generation`, `created_at`, and `updated_at`.
The registry sets `generation` on creation so a Bot recreated with the same ID is a new identity. The timestamps are
Unix seconds. The default role is `orchestrator`, worker permission `full`, and max concurrency 5.

`BotRegistry(path=None, *, clock=None)` stores records in JSON (`~/.zettcode/bots.json` by default). `list`, `find`,
and `get` skip `deleting` records unless passed `include_deleting=True`. `find` returns `None` when a record is
unavailable; `get` raises `BotNotFoundError`. `delete(bot_id, *, include_deleting=True, expected_generation=None)`
removes only the registry entry; it can refuse a stale generation. Use `BotCoordinator.delete_bot` for teardown.

Module helpers `list_bots(*, path=None)`, `get_bot(bot_id, *, path=None)`,
`create_bot(name, workspace, *, path=None, ...)`, `update_bot(bot_id, *, path=None, **fields)`, and
`delete_bot(bot_id, *, path=None)` mirror the registry operations. `create_bot` accepts the record's settings from
`bot_id` through `pinned`. `verify_bot_session_ownership(workspace, session_id, bot_id, *, root=None)` checks the
stored mode and owner; `detach_bot_session_metadata(workspace, session_id, bot_id, *, root=None, strict=False)`
resets an owned session to `general` under its locks without deleting its history. With `strict=True`, contention
or write failures raise `ConfigurationError`.

## zettcode.sdk.bot_tasks {#zettcode-sdk-bot-tasks}

Each Bot owns one JSON ledger of the worktree tasks it has dispatched (`~/.zettcode/bot-tasks/<bot_id>.json` by
default). The ledger is versioned (`"version": 2`); a ledger whose version is not 2 (no version marker, an older
version, or a newer release's format) is discarded on read rather than migrated, and the next write stores the current
format.

`BotTask` records `task_id`, `bot_id`, `title`, `prompt`, `status`, `note`, `branch`, `base_ref`,
`worktree_path` (`Path` or `None`), `daemon_session_id`, `permission`, `model`, `effort`, `created_at`, and
`updated_at`. `TaskStatus` is `running`, `completed`, `failed`, or `cancelled` (`VALID_TASK_STATUSES`). The record is
created once by dispatch with status `running`; afterwards only `status` and `note` change, through `update_task` or
`cancel_task` (an explicit cancel), never automatically from a worker reply. There is no queue, dependency graph,
result file, or review state.

`BotTaskStore(tasks_dir=None, *, clock=None)` persists the per-Bot ledgers under file locks and backs up an unreadable
ledger beside itself before replacing it. `allocate_task_id(bot_id)` returns a fresh `t-<8 hex chars>` id.
`create_task(bot_id, title, prompt, *, task_id=None, branch="", worktree_path=None, daemon_session_id=None,
model=None, effort=None, permission=None, base_ref=None)` creates and persists a `running` record (blank titles or
prompts, malformed task ids and duplicate ids raise `ConfigurationError`). `list_tasks(bot_id)` returns tasks ordered by
`created_at` then `task_id`; `get_task(bot_id, task_id)` raises `BotTaskNotFoundError` when absent.
`update_task(bot_id, task_id, *, status=None, note=None)` changes only the Bot-owned fields, validates the status
against the four stored values, moves `updated_at`, and raises `ConfigurationError` for an invalid status or
`BotTaskNotFoundError` for a missing task. `delete_task(bot_id, task_id)` returns the removed record, and
`delete_bot_tasks(bot_id)` removes the whole ledger (a missing ledger is not an error).

## zettcode.sdk.worktrees

`WorktreeInfo(path, branch, base_ref, repo_root, head_commit="", branch_created=False)`: `path` and `repo_root` are
`Path` values; `branch_created` reports whether the create call made the branch instead of reusing one.
`WorktreeManager(root=None)` manages Git worktrees. `await create(bot_id, task_id, workspace, *, branch=None,
base_ref=None, generation="", attempt="")` returns `WorktreeInfo`; `generation` and `attempt` scope the directory
and default branch to one launch. `await remove(workspace, worktree_path, *, force=True, delete_branch=None)`
removes the worktree and, if named, its branch. `list_worktrees(workspace)` and `status_summary(worktree_path)`
are async. `sanitize_branch_name(raw)` normalizes a branch name, raising `WorktreeError` if nothing usable remains.

## zettcode.sdk.bot_runner {#zettcode-sdk-bot-runner}

`BotCoordinator` coordinates Bot CRUD, worktree task dispatch, and task record updates. It owns no broker session of
its own: dispatch sends the execution brief through the Bot session's own client (`bot_client`), and the worker
replies to that session as an ordinary incoming message. `bind_host(*, bot_client=None)` installs or clears the host
hook; `hosted(bot)` is true while this process holds the Bot conversation (the client's session id must equal the
Bot's `session_id`). There is no queue, scheduler, reconciliation, wakeup, review, or result-file handling in the
coordinator.

`list_bots(*, include_deleting=False)` can include records left in teardown. `get_bot`, `create_bot`, and
`update_bot` mirror the registry helpers; `update_bot` detaches a previous workspace's session metadata after the new
record validates. `await delete_bot(bot_id, *, cleanup_worktrees=False)` marks the record `deleting=True` first, then
stops recorded workers and optionally removes worktrees (both best-effort), removes the ledger, detaches the session,
and deletes the Bot record; if teardown fails after it starts, the record stays `deleting=True` and deletion can be
retried. `unbind_session(workspace, session_id)` clears any Bot bound to a session that was deleted.

`list_tasks(bot_id)` and `get_task(bot_id, task_id)` read the Bot's ledger. `await dispatch_task(bot_id, title,
prompt, *, branch=None, base_ref=None, permission=None, model=None, effort=None)` requires the Bot to have a
`session_id` that this process hosts; otherwise it raises `SendError` with `reason == "offline"` before creating
anything. It allocates a task id, creates the worktree, spawns a worker daemon in it (parent: the Bot session),
persists the `running` record, and sends the brief with `Client.send(..., direct=True, mode="followup")`. A
`permission` override is normalized like the Bot's own setting (`auto` means `full`). A failed dispatch cleans up the
daemon, worktree, and record best-effort; `SendError` with `reason == "rejected"` means the
worker did not accept the direct prompt. `await update_task(bot_id, task_id, *, status=None, note=None)` updates the
Bot-owned fields and notifies change listeners. `await cancel_task(bot_id, task_id, *, cleanup_worktree=False)` stops
the worker (a missing daemon is ignored; any other stop failure propagates before the status changes), marks the task
`cancelled`, and optionally removes its worktree (a removal failure is logged and the cancellation stands). `await
delete_task(bot_id, task_id, *, remove_worktree=False)` stops the worker best-effort, optionally removes the worktree
best-effort, deletes the record, and returns it. `max_concurrency` on the Bot record is advisory and is not enforced.

| Helper | Result |
| --- | --- |
| `get_default_coordinator()` | The current context's override, or a lazily created process-wide `BotCoordinator`. |
| `set_default_coordinator(coordinator)` / `reset_default_coordinator()` | Replace (and return) or clear the process-wide coordinator; neither closes the previous instance. |
| `use_bot_coordinator(coordinator)` | Context manager that temporarily sets a context-local override. Pass `None` to use the process-wide default in the block. |
| `format_worker_prompt(bot, task, worktree)` | The initial execution brief as a string. |
| `read_worker_transcript(task, *, max_messages=60, log_lines=120, store_root=None)` | A best-effort `WorkerTranscript` with live daemon status, recent persisted messages, and log tail. |

`WorkerTranscript(daemon_session_id, daemon_status=None, messages=(), log_tail="")` holds a tuple of
`WorkerMessage(role, text, tool_calls=(), tool_name="", is_error=False)`. A task with no daemon id has no transcript;
missing logs or conversation data leave the corresponding fields empty.

## zettcode.sdk.errors

See [Errors & timeouts](./errors) for the hierarchy and when each is raised.

| Class | Bases | Extra attributes |
| --- | --- | --- |
| `ZettCodeError` | `Exception` | — |
| `ConfigurationError` | `ZettCodeError`, `ValueError` | — |
| `ClientClosedError` | `ZettCodeError` | — |
| `SessionBusyError` | `ZettCodeError` | — |
| `SessionLockedError` | `ZettCodeError` | — |
| `SessionNotFoundError` | `ZettCodeError`, `LookupError` | — |
| `BotNotFoundError` | `ZettCodeError`, `LookupError` | — |
| `BotTaskNotFoundError` | `ZettCodeError`, `LookupError` | — |
| `WorktreeError` | `ZettCodeError` | — |
| `NothingToDoError` | `ZettCodeError` | — |
| `WorkspaceConflictError` | `ZettCodeError` | — |
| `DaemonStartError` | `ZettCodeError` | `log` |
| `SendError` | `ZettCodeError` | `reason` |
| `RunError` | `ZettCodeError` | `retryable`, `partial_text` |
| `RunTimeoutError` | `RunError`, `TimeoutError` | `seconds` |

## Types you may want in annotations

```python
from zettcode.sdk import Client, Session, RunStream, RunResult
from zettcode.sdk.events import AnyEvent
from zettcode.sdk.handlers import ApprovalHandler, QuestionHandler
from zettcode.sdk.types import ModelInfo, SessionInfo, Message, ContextReport
```

The package ships a `py.typed` marker, so type checkers read the annotations.

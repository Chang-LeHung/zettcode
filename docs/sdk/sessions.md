---
title: Sessions
---

# Sessions

A session is one stored conversation. This page covers finding them, switching between them, reading what they hold, and the operations on a conversation: rename, fork, export, compact, measure, and resume.

## The model

`client.session` is the current conversation. A new client starts with an empty one. `client.sessions` is the collection of what is stored for the workspace. A `Session` is a lightweight handle: it holds an id and asks the client to do the work.

```python
import zettcode.sdk as zc

async with zc.Client(".") as client:
    session = client.session
    print(session.id, session.title, session.current)
    print(session.path)  # the file the conversation is stored in
```

Sessions are written in the terminal's own format, in the same store. A conversation begun in code can be continued in the terminal with `/resume`, and one begun in the terminal can be continued here.

A session is written to disk when its first request is made. Until then it exists only in memory, which is why `history()` on a brand-new one raises `SessionNotFoundError`.

## Finding sessions

```python
async with zc.Client(".") as client:
    for info in await client.sessions.list(limit=10):
        print(info.id[:8], f"{info.updated_at:%Y-%m-%d %H:%M}", info.title or "(untitled)")
```

`list()` returns `SessionInfo(id, title, created_at, updated_at)`, most recently active first. `limit` defaults to 20 and must be a positive integer.

| Call | Does |
| --- | --- |
| `await client.sessions.list(limit=20)` | Lists the stored sessions of this workspace. |
| `client.sessions.new()` | Starts an empty conversation and makes it current. |
| `await client.sessions.open(id)` | Continues a stored conversation and makes it current. |
| `await client.sessions.latest()` | Continues the most recently active one, or returns `None`. |
| `await client.sessions.history_of(id, *, workspace=None, full=True)` | The messages of any stored session by its id, without making it current or taking its lock. |
| `await client.sessions.read_history(source, *, before=None)` | Reads a native snapshot or a page of external history without opening the session. |
| `client.sessions.stamp(id, *, workspace=None)` | A value that changes whenever a stored session's file does (one `stat`), or `None`; poll it and read the conversation only when it moved. |
| `client.sessions.open_elsewhere(id, *, workspace=None)` | Whether some process has the stored session open, which is what holds its lock; a snapshot. |
| `Client(resume=id)` | Starts the client on a stored conversation. |

`open()` raises `SessionNotFoundError` for an id that does not exist, cannot be read, or would leave the store. It continues on the model the session last used, when the configuration still has it.

```python
async with zc.Client(".") as client:
    session = await client.sessions.latest()
    if session is None:
        session = client.session  # nothing stored; start fresh
    result = await session.prompt("where did we leave off?")
```

## Switching between conversations

Handles stay valid when the client moves to another conversation. The next call that needs a session makes it current again, with its own history and usage.

```python
async with zc.Client(".") as client:
    review = client.session
    await review.prompt("review the parser")

    feature = client.sessions.new()
    await feature.prompt("sketch a design for caching")

    await review.prompt("one more point on the parser")  # back to the first
    print(review.usage.total_tokens, feature.usage.total_tokens)
```

Switching is refused while a run is in progress, with `SessionBusyError`: a client runs one thing at a time.

## Reading history

```python
messages = await client.session.history()
for message in messages:
    print(f"{message.role:>9}: {message.text[:80]!r}")
```

`history()` returns the messages the model is working with: the compaction summary first if there is one, then what followed it. `history(full=True)` returns the whole conversation on the active branch as it was written instead: the messages a compaction folded away are there, and each summary stands, as a `summary` message, where the compaction happened. A client that reopens a session shows that one. It does not include system messages or side questions, and a user message shows what the person typed, not the instructions an `@` reference added behind it. Reading takes no lock, so it works on a session another process has open.

| `Message` field | Meaning |
| --- | --- |
| `role` | `user`, `assistant` or `tool`; `summary` for the text a compaction left in place of the older messages, which nobody typed. |
| `text` | What was said. |
| `tool_calls` | For an assistant message, a tuple of `ToolCallInfo(id, name, arguments)`. |
| `tool_call_id`, `tool_name`, `ok` | For a tool message, the call it answers, the tool, and whether it succeeded. |
| `images` | How many images the message carries. |

### Reading another conversation without opening it

Pass `HistorySource(session_id, workspace=None, harness="zettcode")` from `zettcode.sdk.history` to `client.sessions.read_history()`. Omit `workspace` to use the client's workspace. Use the recorded harness ID (for example, `claude-code`) for an external conversation, and ZettCode's session ID, not the vendor's resume handle.

- `NativeHistory.messages` contains the active native branch, including compacted messages. Native history does not accept `before`.
- `HistoryPage.events` contains a page of external journal events in chronological order. If `page.older` is not `None`, pass it as `before=page.older` with the same source. A turn or a tool call and its result can span pages. See `zettcode.sdk.external_history.HistoryEvent` for the event kinds and payload fields.

Both result types are available from `zettcode.sdk.history`. Reading does not change the current session or resume a daemon or a vendor conversation.

### Reconstructing what the agent did

```python
for message in await session.history():
    for call in message.tool_calls:
        print("called", call.name, call.arguments)
    if message.role == "tool" and not message.ok:
        print("failed:", message.tool_name, message.text[:120])
```

## Titles

```python
await session.rename("Parser refactor")  # returns the title as stored (trimmed)
title = await session.name_it()  # asks the model, unless it already has one
print(session.title)
```

`rename` raises `ValueError` for a blank or over-long title. `name_it` leaves an existing title alone and returns `None` when there is no exchange yet to name.

## Forking

`fork()` copies the conversation's context into a new session and returns it. The original is left as it is, and the two do not affect each other.

```python
base = client.session
await base.prompt("read the project and tell me its structure")

attempt_a = await base.fork()
await attempt_a.prompt("refactor with dataclasses")

attempt_b = await base.fork()
await attempt_b.prompt("refactor with attrs")
```

This is the way to try two approaches from one understanding. The context the fork starts with is the one the model has, so a compacted conversation forks as compacted. Forking an empty session raises `SessionNotFoundError`.

## Rewinding {#rewinding}

For a large history, use `await session.nodes_page(cursor=None, limit=50)` rather than `tree()`.
It returns a frozen `NodePage`: `nodes: tuple[TreeNode, ...]` in chronological file order, and
`cursor: NodeCursor | None` for the earlier page. Start with the recent page; fetch earlier pages only as needed.
The frozen `NodeCursor` contains `session_id: str` and `offset: int`, an exclusive byte boundary. Passing it to
another session is refused; subsequent appends are excluded. `None` means no earlier records remain.
Limits are 1–200 visible messages; SYSTEM/AGENT instructions are excluded. Refilling reads at most three raw pages
per call, so partial or empty `nodes` can still have a non-None cursor: continue from that cursor, not from the
number of nodes. Blank lines, headers, head selections and compaction records are skipped; messages
from all branches, including compacted-away and side messages, remain available. An unwritten/empty file returns
an empty page without a header check or full-session read. An invalid final record is tolerated; earlier corruption
is reported when reached. These are append-only-file cursors: reopen after a file is replaced or shortened.

Page `message` values contain at most 160 characters of preview, not full tool results, images or tool-call payloads.
`active=None` means unknown (no branch scan); `in_context` is replay eligibility, not current branch membership.
Use `await session.node(message_id)` for the original `TreeNode | None` at confirmation; it may parse the full log
but decodes only the selected message. `nodes_page()` and `node()` do not activate or mutate a session, need no lock,
and raise `SessionNotFoundError` for read/cursor failures or `ClientClosedError` after client close.
Opening the terminal picker reads at most three SDK pages. Without an included user prompt it opens with no
selection and an Up-to-load-older hint while a cursor remains; only exhausted history reports no user prompts.
The SDK pages still include conversation roles and side messages for other consumers. The terminal filters each batch
and displays only `role="user"` nodes with `in_context=True`, including old branches and compacted-away prompts.
Assistant, tool, unknown and side messages are omitted from the picker. An empty filtered batch does not exhaust its
cursor. Confirmation selects before the user and may replay the full branch.
`NodePage` and `NodeCursor` are exported from `zettcode.sdk` and `zettcode.sdk.session`.

`tree()` returns every raw message node in file order, including old branches, without taking a lock. A new,
unwritten session returns `[]`; a corrupt or unreadable file raises `SessionNotFoundError`.

```python
nodes = await session.tree()
prompts = [node for node in nodes if node.in_context and node.message and node.message.role == "user"]
selected = prompts[-1]
await session.rewind(selected.parent_id)
await session.prompt(selected.message.text + " Try a different approach.")
```

`rewind(message_id)` selects the context **after** that node; pass a user prompt's `parent_id` to select before it,
or `None` for the empty root. It keeps the same session ID, retains all branches and checkpoints, and persists the
selection even without another prompt. Only checkpoints on the selected ancestry apply. Files and shell actions
are not undone. Returns `True` when changed, or `False` when already at that head (including the empty root),
without another head record or context reinstall. Unlike the terminal's user-only `/rewind` picker, the SDK accepts
arbitrary raw node boundaries (subject to tool safety) and does not manage a composer draft.

Each frozen `TreeNode` (also exported as `zettcode.sdk.TreeNode`) has `id: str`, `parent_id: str | None`,
`message: Message | None` (`tree()`, `node()` and `nodes_page()` all hide SYSTEM/AGENT instructions;
`tree()` and `node()` retain their nodes with `message=None`, while pages exclude them and return bounded conversation previews), `active: bool | None`
(on the selected ancestry for `tree()`, unknown for pages/`node()`), `in_context: bool` (the raw message's `include_in_messages` flag; defaults to `True` when constructed),
and `created_at: datetime | None` (the stored message's UTC creation time; defaults to `None` when constructed
without a timestamp).
Side requests such as `/btw` and recap have `in_context=False` and are not editable conversation prompts.
`rewind()` raises `ValueError` for unknown IDs, missing stored sessions, or incomplete/malformed tool boundaries,
`SessionNotFoundError` if activation cannot read the session, `SessionBusyError` during a run,
`SessionLockedError` if another process owns the session, and
`ClientClosedError` after closing the client. File failures can raise `OSError`. `tree()` also raises
`ClientClosedError` after closing the client.

## Exporting

```python
path = await session.export("reports/refactor.html")
print(path)  # absolute path that was written
```

The conversation is written as a single HTML page rendered like the terminal shows it, with the request the next turn would send beside it. Without a path, the file is `zettcode-<id8>.html` in the workspace. A relative path is taken from the working directory, which is the workspace while a client is open. A session with nothing stored raises `ValueError`.

## Measuring the context

```python
report = await session.context()
if report is not None:
    print(f"{report.used:,} / {report.window:,} tokens ({report.fraction:.0%}), {report.free:,} free")
    for share in report.shares:
        print(f"  {share.name:<20} {share.tokens:>8,}  ({share.items} items)")
```

`context()` returns `None` before the first reply. The sources, in order, are `System prompt`, `Environment notes`, `Tool schemas`, `User messages`, `Assistant messages`, `Tool output` and `Compaction summary`; only non-empty ones appear.

| `ContextReport` field | Meaning |
| --- | --- |
| `window` | Tokens the model can carry. |
| `used` | Tokens the next request carries: the provider's own count when it gave one, else the tokenizer's. |
| `from_provider` | Whether `used` is the provider's count. |
| `measured_by` | The counter behind `shares`. |
| `partial` | `True` if a part could not be measured yet, so `used` reads low. |
| `free`, `fraction` | Derived: tokens left, and how full it is. |

### Compact before the window fills

```python
report = await session.context()
if report and report.fraction > 0.7:
    done = await session.compact()
    if done is not None:
        print(f"folded {done.compressed} messages into a summary, kept {done.kept}")
```

`compact()` summarizes the older part of the conversation now, without adding a turn. It returns a `Compaction(summary, compressed, kept)`, or `None` when there was nothing worth folding, and raises `NothingToDoError` when the conversation is already compacted to its newest message. The agent also compacts by itself at the model's `compact_percent`; a manual call is for when you want it earlier.

See [Context & token usage](/guide/config/context-and-usage) for what each source means.

## Resuming an interrupted request

A request can be cut short: a timeout, a crash, a lost connection, a Ctrl-C in the terminal. The conversation keeps everything up to that point, and the SDK can pick up where it stopped.

```python
info = await session.resumable()
if info is not None:
    print(info.kind, "-", info.description)
    result = await session.resume()
```

`resumable()` reads without writing and without calling the model. It returns `None` when the conversation was not interrupted. `ResumeInfo.kind` is one of:

| Kind | Meaning |
| --- | --- |
| `call_model` | The history is ready for the next model call; nothing is added. |
| `recover_tools` | Tools were running when it stopped. Each missing result is added saying the tool was interrupted and may or may not have run. **A tool is never run again on its own**, because nothing says whether its effect already happened. |
| `retry_response` | A response was cut off by a failure; the model is asked to start it again. |
| `continue_response` | A response reached the output limit; the model is asked to continue where it stopped. |

`resume()` waits for the result; `resume_stream()` returns a run you can iterate, with the same `on_approval`, `on_question`, `on_event`, `timeout` and `keep_events` arguments as `prompt`. Both raise `NothingToDoError` if there is nothing to pick up, with the reason.

### Retry a timed-out run

```python
from zettcode.sdk.errors import RunTimeoutError

try:
    result = await session.prompt("migrate the schema", timeout=300)
except RunTimeoutError:
    result = await session.resume(timeout=300)
```

## Locks

A session is locked by the process that has it open. Another process may read it, but not change it.

```python
if session.locked:
    print("open in another process; reading only")
    messages = await session.history()  # fine
else:
    await session.prompt("...")
```

Running, renaming, compacting and resuming on a locked session raise `SessionLockedError`. If the terminal is open on a conversation, the SDK can read it and cannot add to it, and the other way round.

## Self-compaction

Self-compaction is the model deciding when to compact its own context: the tool is offered when a request starts, and the model asks when it judges the detail is no longer needed. It has a configuration default (`[compaction] self`) and a choice per session. The terminal's `/plugins` edits the default; from code the session's choice is a property and a method:

```python
async with zc.Client(".") as client:
    print(client.self_compaction)  # whether it is in force for this session
    print(client.self_compaction_choice)  # True, False, or None to follow the default
    client.use_self_compaction(True)  # this session may compact itself
    client.use_self_compaction(None)  # follow the configuration again
```

The choice is written into the session, so it survives a restart; it applies from the next request, because the tool is offered when one starts. `OSError` means the choice could not be written, and the one in force is unchanged.

## What a session holds

`await client.session_stats()` is the stored side of a conversation: how many entries its file holds, how many replies it was charged for, and the tokens and cached share those replies cost. It is what the terminal's `/resume` columns show, and it reads a file only when it has changed. See [Usage and health](./usage).

```python
async with zc.Client(".") as client:
    for stats in await client.session_stats([client.session.id]):
        print(stats.entries, stats.input_tokens, stats.cache_share)
```

## Summary of the `Session` API

| Member | Kind | Does |
| --- | --- | --- |
| `id`, `title`, `usage`, `path`, `current`, `locked` | properties | Identity and state. |
| `prompt`, `stream`, `run` | methods | [Run a prompt](./running). |
| `ask(question)` | async | A side question that adds nothing to the conversation. |
| `ask_stream(question)` | sync | The same side question, returned as a stream so the answer can be shown as it is written. |
| `side_stream(question)` | sync | Ask beside a running turn using saved history, without saving the exchange. |
| `steer(message)` | sync | Send a message to the request in progress. |
| `history(full=False)` | async | The messages the model works with; the whole conversation with `full=True`. |
| `rename(title)`, `name_it()` | async | Give it a name. |
| `fork()` | async | Copy the context into a new session. |
| `tree()` | async | All raw nodes and branches as `TreeNode` values; `[]` if unwritten. |
| `rewind(message_id)` | async | Select after a node, or the empty root with `None`, in this session. |
| `export(path)` | async | Write an HTML page. |
| `context()`, `compact()` | async | Measure, and summarize now. |
| `resumable()`, `resume()`, `resume_stream()` | async / sync | Pick up an interrupted request. |

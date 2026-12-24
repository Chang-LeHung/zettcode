# The server

`packages/zettcode-server/src/zettcode/server/` exposes the same agent as the terminal over HTTP or stdio. It holds
no agent of its own: `app.py` maps endpoints onto `zettcode.sdk`, which maps them onto the
released `zett-agent` runtime. A bug in tools, compaction, sessions or message types is never fixed there; the SDK is
the place to add what the server needs. `AGENTS.md` states the rule.

## Why one workspace per process

The SDK keeps one conversation per client and the process's working directory *is* the workspace: the file tools
resolve relative paths against it, and two clients for different workspaces in one process raise
`WorkspaceConflictError`. The server does not fight that. `Settings.workspace` is fixed at startup, `Runner` builds one
`Client`, and a second project is a second process (and, for HTTP, a second port).

## Why SSE plus answer endpoints

A prompt is one HTTP request whose body streams the run. The terminal's other half is *answering* the run: shell
approvals, `ask_user` questions, steering. SSE is one-way, so the answers come back as ordinary requests:

```
POST /prompts  ──── event: approval_requested ────▶  client
      ▲                                               │
      │  the run is suspended inside the tool call     │ POST /runs/approvals
      └──────────── the stream continues ◀────────────┘
```

The suspension point matters. The SDK yields the `ApprovalRequested` event and applies its default (deny) only when
the next event is asked for. `Runner.stream` therefore yields the frame, then awaits the answer *before* iterating the
SDK run again — the run is genuinely suspended, not raced. `answer_timeout` bounds an approval's wait, and a timeout
denies it itself, so a client that vanishes cannot leave a command hanging. A question has no deadline: it waits for
`POST /runs/questions` as long as the reader takes, and cancelling the stream is how a run stops waiting.

A policy can also decide without the client: `deny`, `auto`, and `commands` answer inside the SDK's handler before the
frame is emitted, which is what makes an unattended run possible.

## Stdio transport (v1)

`zettcode-server stdio --workspace DIR [--config FILE ...]` exposes the same routes and lifecycle without starting an
HTTP listener or requiring a bearer token. It is not ACP. The existing `zettcode-server --workspace DIR ...`
invocation, with no subcommand, still serves HTTP.

The client writes to stdin and reads from stdout. Each message is one compact UTF-8 JSON object terminated by a
newline; logs go to stderr. Drain stdout continuously (including while writing input): a full pipe applies
backpressure. Keep stdin open until all expected replies arrive. EOF cancels unfinished requests, reports
JSON-RPC error `-32001` for each if stdout is still writable, then shuts the server down.

The only JSON-RPC 2.0 method is `request`. Each request needs a unique string or integer `id` and a `params` object
with `method` (the HTTP verb), `path` (the route, including any query string), and optional `body` (a JSON value).
There are no batches or client notifications. The connection allows up to 64 outstanding requests and up to
64 MiB per input line; an overlong line ends the connection. `GET /openapi.json` returns the same schema as over HTTP.

A non-streaming reply has `result: {status, body}`. `status` is the HTTP status code; JSON bodies are unchanged and
text bodies (for example, an HTML export) are strings. API failures such as HTTP 409 or 422 use the same `result`
shape with their original status and body. A malformed envelope, unknown RPC method, invalid RPC parameters or
internal transport failure instead produces a JSON-RPC `error`.

For example, write this line to stdin:

```json
{"jsonrpc":"2.0","id":1,"method":"request","params":{"method":"GET","path":"/health"}}
```

An example reply from a workspace with no model configured:

```json
{"jsonrpc":"2.0","id":1,"result":{"status":200,"body":{"status":"ok","version":"0.1.0","workspace":"/work/project","ready":false,"session":null,"models":0,"busy":false}}}
```

For a streaming route, each SSE frame becomes an `event` notification: `params.id` is the original request ID,
`params.event` is the SSE event name, and `params.data` is the unchanged API payload. The final RPC reply follows
all notifications for that request and has only `result: {status}`. In particular, these are two different things:
an SSE `error` frame describes the run, while a JSON-RPC `error` describes a protocol or transport failure.

With a model configured, send a prompt; it can remain outstanding while other requests are processed:

```json
{"jsonrpc":"2.0","id":"prompt","method":"request","params":{"method":"POST","path":"/prompts","body":{"text":"Summarize the README"}}}
```

For example, the server could send this notification:

```json
{"jsonrpc":"2.0","method":"event","params":{"id":"prompt","event":"event","data":{"type":"text_delta","text":"The README describes"}}}
```

Write another request with a different ID to answer an approval or question or to steer or cancel the run. For example:

```json
{"jsonrpc":"2.0","id":"cancel","method":"request","params":{"method":"POST","path":"/runs/cancel"}}
```

On cancellation, the prompt's last two lines are the `cancelled` notification and its final reply. The cancel
request gets a separate reply with `id: "cancel"`, which may interleave with the prompt's lines.

```json
{"jsonrpc":"2.0","method":"event","params":{"id":"prompt","event":"cancelled","data":{"type":"cancelled"}}}
{"jsonrpc":"2.0","id":"prompt","result":{"status":200}}
```

## The files

```
packages/zettcode-server/src/zettcode/server/
  cli.py        zettcode-server: arguments, then HTTP or stdio; --help imports neither FastAPI nor the agent
  app.py        create_app: endpoints, the error mapping, the token check
  sse.py        encode and decode JSON events in SSE frames
  stdio.py      JSON-RPC framing and concurrent dispatch into the same ASGI app, without a socket
  runner.py     the client, the one run, pending approvals and questions, steering, resuming
  schemas.py    the wire format: requests and responses, so the SDK may change without changing it
  serialize.py  SDK values and events into those schemas
  settings.py   the workspace, the socket, the token, the level a run starts at
```

The server is a subpackage, not a second distribution: one `pip install zettcode` writes both console scripts and
`zettcode-server --version` reports the package's one version. The bundle test is `test_server_package.py`; behaviour
is pinned by `test_server_api.py` (JSON endpoints, auth, errors), `test_server_prompts.py` (the stream and the rules),
`test_server_interaction.py` (answering, steering, resuming, export), and `test_server_cli.py` (the command).
`docs/internal/invariants.md` rows H1-H8 cite them.

## Messages from other sessions

`Runner` holds one `Slot` per open conversation — its own SDK client, run lock, pending answer and inbox — and one of
them is *current*: the one a prompt, an answer and `GET /messages` mean. Opening or starting a session while the current
one runs does not wait for it and does not stop it: the running slot is put aside, a client made like it (the same
model, effort, permission and harness) opens the other conversation, and `GET /sessions` marks the aside one
`running`. Opening a running session again makes its slot current as it is. A slot that is neither current nor running
is closed (`_tidy`, after every run), so only what is running costs a client. The SDK still allows one conversation and
one run per client, which is why this is several clients and not one client with several runs, and why a model change
is refused while a run is going in the current conversation: the client the run uses is edited in place, not rebuilt.

## Messages from other sessions

The server is a session, not a reader of the broker's list: `Runner` builds its client with `sessions_enabled=True`
and hands it :meth:`Client.join_sessions`, so a terminal (or another editor) can address this chat and a message sent
to it arrives here. A message that asks to `steer` is handed to the run in progress when there is one — framed for
the model, and not listed in the inbox; the run reports it when it adopts it (`Steered`), and one it never reads
goes back to the inbox when the run ends (`_recover_steered`) rather than being lost. Holding the rest instead of
running them at once is what lets the editor draw the turn: the server keeps what arrives (`GET /messages` lists it,
oldest first, at most 16) and the extension answers each with `POST /messages/{id}`, which streams the turn in the
same frames as `/prompts`. The model reads the message framed with who sent it, and the sender hears back only if
the model calls `send_message`; the answer is this chat's own. A Bot's worktree worker is an ordinary sender here: its
reply arrives as one of these messages, the server never consumes it as a worker result, and the Bot conversation
answers it (or reads it) like any other incoming message. The server binds no wakeup or reconcile hook for a Bot; the
coordinator it creates only gets the `bot_client` host hook so dispatch can send through an open Bot slot.

Sending is the other direction. An `@name` in a draft is resolved by the SDK when the prompt is run, exactly as in
the terminal: the model reads `session "name"` and the instructions for reaching it, and sends with its tool. The
server also exposes an explicit send, `POST /sessions/current/send` (`{to, text, mode?}`, answered with who took it
and what it will do — `started`, `steered` or `queued`; `mode` defaults to `steer`), for a program that means to
send without a model turn; nobody to reach is a `404 unreachable`, not a failure of the server. A `send_message`
the model makes is a tool row like any other, but its card opens by itself and shows the message above the delivery
line.

## What is deliberately absent

- **The `/usage` ledger and the `/resume` table** (`engine/storage/ledger.py`, session stats) are not exposed: they
  are not in the SDK yet, and the server must not reach past it. Add a method to the SDK first.
- **Editing `config.toml`** (`/config`) is a terminal form, and the server reads its configuration at startup; write
  the file, restart, or pass `--model`/`--effort`.
- **Themes, pets, the status line** are the terminal's own.
- **WebSockets.** Not needed: the answer endpoints keep the stream one-way and the API plain HTTP.

# The web gateway

`zettcode gateway` is a web page for the background agents on one machine: a left rail (Chats, New bot, Config, Logs,
Graph, Dashboard, Settings; on a phone the bottom bar keeps Chats, New bot, Dashboard and Settings and puts the rest behind
"More"), a list, and a conversation, drawn like a messenger so it works on a phone. It is not an agent. It is one
external broker session, with a person at it, that talks to daemons through the broker and reads the relayed
messages with the broker's owner token.

```
browser (Vue + TS)  ⇄  zettcode.gateway.app  ⇄  service.Gateway  ⇄  backend.Backend  ⇄  broker / SDK
 clients/gateway        Starlette, cookie auth     threads, unread,    ExternalBackend       owner reads,
                        one event WebSocket        sending, spawning   or a test backend     daemons, models
```

## The command

`zettcode gateway` serves in this terminal. `zettcode gateway start|stop|restart` manage one in the background: a
started gateway is detached, writes its output to `gateway.log` in its folder, and returns once it is a session and
its port accepts connections. A serving gateway records its pid and the settings it was started with in `run.json`
once `backend.start` has succeeded (`runfile.py`), so a second gateway that lost the session cannot overwrite the
record of the one that kept it. The record is written inside startup: a folder it cannot write is a folder that could
not keep the session's own `host.json` either, so there is nothing to serve from it.

The page sends its messages as **follow-ups**, deliberately (`ExternalBackend.send`): a person typing in a chat does not see
the session's live turn, so steering it from there would change a request they cannot watch. The page is an external
session, so its messages are marked `via="external"`. A session that answers
`steered` (a newer server, or a session whose other front end chose it) is drawn as a running turn, because that is
what it is.

`stop` reads that record and decides from the process's command line, four answers of which three act: a command line
that is this gateway (`python -m zettcode.gateway.cli`, or the `zettcode` console script with `gateway`) is signalled;
one that belongs to something else, or a pid that is gone, means the record is stale and is removed; a pid that exists
but whose command line cannot be read is neither — the record is kept and both `start` and `stop` exit 1, because that
process may be the gateway and neither ending it nor starting a second one is right. `processes.still_there` is what
tells the last case from "gone": on POSIX it probes with signal 0, and on Windows it asks the process table with
`OpenProcess`, because signal 0 there would terminate the process. The message names the record, so it can be removed
by hand once nothing is serving.
`restart` stops first and starts again with the flags it was given, keeping the recorded host, port and token where no
flag says otherwise, so restarting does not quietly change the address or lose the sign-in — a recorded token beats one
exported in the environment, because the page that is already open was given the recorded one. A background start
passes the token in `ZETTCODE_GATEWAY_TOKEN`, never on the child's command line, where the whole machine could read it.
`--no-full` is recorded too; `--full` undoes it on a restart.

## Files

```
packages/zettcode-gateway/src/zettcode/gateway/
  chat.py      stored messages -> chat items (out / in / reply / tool / note), and external journal events -> the
               same items; the request-for-an-answer footer
  backend.py   Backend (abstract) and SdkBackend: the SDK-based implementation kept for embedders and tests, plus
               the harness catalog, model discovery and journal helpers
  external_backend.py  ExternalBackend: the page as an external broker session, plus daemons, models, harnesses,
               journal reads and stamps
  service.py   Gateway: threads, unread marks, send, spawn/restart validation, harness journal reads, stop, folder
               picker, events
  app.py       Starlette app: sign-in, JSON endpoints, /api/events, headers
  roles.py     private ownership registry: native daemon IDs and external bot launch specs
  cli.py       zettcode gateway: serve, start, stop, restart
  runfile.py   the record a serving gateway leaves, and the log of a background one
  jsonfile.py  read_json / write_json: how every state file is read (damage reads as nothing) and rewritten whole
  live.py      LiveTurns: the turns running now, numbered; state only — `Gateway` publishes, so `_publish` stays the one writer
  profiles.py  Profiles: a thread's name, picture, pin and archive, kept by session id; refuses bad changes with ProfileError
  static/      the built page (not in git: `make gateway-ui` builds it, and the release workflow builds it before the wheel)
clients/gateway/   the page: src/{api,stores,lib,components}, tests with node:test; lib/harness.ts holds the New bot
                   backend choices and harness labels, and NewForm.vue the harness model and permission cards
clients/desktop/   Electron shell around the page's app build (see clients-app.md)
clients/mobile/    Capacitor Android shell around the same build
packages/zettcode-sdk/src/zettcode/sdk/daemons.py   spawn_daemon / list_daemons / stop_daemon / daemon_log /
                                                    daemon_history_page / daemon_history_stamp
packages/zettcode-sdk/src/zettcode/sdk/harnesses.py  installed harness descriptors, daemon permission modes by
                                                     platform, and model discovery with its static fallback
packages/zettcode-engine/src/zettcode/processes.py     reading a process's command line, shared by the broker's and the gateway's stop
```

## Decisions

* **A thread's words come from its conversation; control from the broker.** The page is `kind=external`; it reads the
  messages between itself and a session through the owner token, and the broker says whether a message was taken,
  who is there, and that something arrived. What a session said is also read from its conversation — the native
  session store for a native session or daemon, the local external journal for an external-harness thread (a daemon
  or a registered foreground session) — so a thread's preview and unread count come from there, and a thread with
  neither the store nor a journal shows only what reached the gateway's inbox. The gateway's id is kept across
  restarts (`host.json`), so a daemon told to reply to it still can.
* **The gateway registers as an external session**, so its text is `via=external`; a daemon still answers with
  `send_message`. An external session may be added to groups by the broker owner and then receive and write to them.
* **Private role ownership.** `roles.json` holds explicitly created roles, not an inventory of daemons or the
  legacy agent roster. Native entries are session ID strings; external entries are launch-spec objects with their
  own IDs. Missing and blank files start with no roles; malformed or duplicate records grant no ownership. A
  malformed registry or an out-of-band edit blocks role creation before spawn. There is a second check at write
  time: if saving fails after a native spawn, the gateway force-stops only that new daemon and never deletes its
  conversation. The operator can remove that remaining stopped record with `zettcode daemon kill <id>`. When
  wiring external lifecycle operations, persist the spec before starting the bot and remove it before teardown. The
  [registry recovery guide](/guide/multi-agent/gateway#recover-the-role-registry) covers stale
  ownership and failed writes. `POST /api/daemons` treats missing, null and blank `system_prompt` as no extra
  instructions, and rejects non-string values other than null. A supplied prompt is fixed at creation and stays
  in the daemon record, not in Graph or dashboard data. The role form does not send a first message.
* **External-harness bots are daemon bots.** `GET /api/config` also lists the installed harness catalog
  (`harnesses`: id, title, `permissions`, `default_permission`, static `models`, `collaboration_modes`), read from
  harness descriptors without loading an adapter; a harness this platform cannot host a daemon for advertises no
  permissions, a null default and no collaboration modes. `POST /api/daemons` with a `harness` (non-empty, not
  `"zettcode"`) takes the harness's own permission vocabulary, a single-token vendor `model` with no catalog check, an
  `effort` only when the adapter accepts effort at all, `collaboration_mode` `default`/`plan` (only `plan` is passed
  on), and a `system_prompt` with no NUL or unpaired surrogate; it refuses an unknown harness or unsupported
  platform with 400 and every external bot with 403 under `--no-full`. The spawned daemon is owned as a native role
  ID and listed with `harness` set, `kind="daemon"` and no `provider`, so stop/restart/delete are the daemon routes and
  it joins groups as a listed daemon. Restart sends harness, saved permission, the vendor model, effort, `plan` and the
  role back through spawn (refusing a workspace outside the roots before reading anything) and answers 409
  `nothing_to_resume` when the journal is missing, has no event or cannot be read (the backend reports an unreadable
  journal as `SessionNotFoundError`, like a missing one), while another history read error is left to the start to
  report. `GET /api/harnesses/{id}/models?workspace=` is write-token only, resolves the workspace within the
  roots, returns `{models, fallback}` (static fallback when discovery fails), 404 for an unknown harness, 504 on the
  15 s probe timeout and 502 for other probe failures. `Thread.harness` is null for native daemons and vendor bots,
  and a broker `Peer.harness` of `"zettcode"` reads as native. Deleting a harness bot removes its daemon record and
  leaves the local external journal on disk.
* **A harness thread's conversation is its local external journal.** Refresh learns preview and unread from the journal
  (stamped by `daemon_history_stamp`, mtime and size), newest pages first, until it has counted at least
  `JOURNAL_LEARN_EVENTS = 10_000` events (50 pages); a longer journal's count is a lower bound that never shrinks; a
  journal that exists but cannot be read reads as an empty journal, with its stamp put back so the next refresh
  retries without taking a baseline, while a missing or foreign journal has no stamp at all and leaves the preview and
  count as they were. `chat.items_of_events`
  maps events to the same items as a stored conversation: `user` is `out` when the sender id is this gateway, or
  when the record carries no sender id (as a daemon journal does not) and the sender handle equals this gateway's own
  handle, and `from` otherwise (with `sender`/`via`, reply-request scaffolding stripped), consecutive
  `assistant` events of one turn join into one `in`, a `send_message` whose `to` is this gateway is `reply`, a
  `tool_call` pairs with the last `tool_result` for its `call_id` (`ok` false on error/cancelled, bounded `output`),
  and other events, damaged payloads and results with no call are ignored. A `thread` read walks pages until 400 items
  or `JOURNAL_READ_EVENTS = 40_000` events (`everything=True` reads all pages); with older pages left the answer is
  truncated, the preview comes from the newest items read (keeping the learned preview when they say nothing), and
  the spoken count keeps the learned count (counting the journal the way a refresh does when the thread was never
  counted), while a whole read always sets the preview and sets the spoken count only when the learned count was
  whole too or the thread had never been counted. Marking read never lowers a
  journal baseline: it records what a readable journal gave (or the inbox count when there is no journal at all) and
  records nothing while a journal exists but has not been read or its first look failed. A harness thread never
  touches the native store, stamp or lock probe, serves no pictures (404), shows a direct-turn failure notice
  (`DIRECT_*`) as a note until the person writes again, and falls back to inbox items only when the journal yields no
  items; its native `end.text` is not used as an answer fallback.
* **Sent messages are drawn by the page until the store has them** (`lib/pending.ts`): a pending message carries a
  target count of identical stored messages, so two equal sends show twice and none shows doubled.
* **Groups.** The graph lists every group on the broker, and a group's history is readable through the owner token even before the gateway is a member. **Join group** adds the gateway as the owner would, so one click is a broker-wide membership change; it is meant for a single-owner gateway. Harness daemon bots are daemon threads (not plugin agents), admitted like other listed daemons at group creation or invite; their group turns appear in the journal like any other turn (W14).
* **Usage includes harness daemons.** A harness daemon has no ZettCode ledger: its dashboard row comes from its daemon record (`requests`, input/output tokens, and a `session_cache` share only when the snapshot's input equals the record's input and reads do not exceed it), counted once into its group and the total and never asked from the native ledger. A listed native daemon still takes its context ring from its daemon record, and only native rows are read from the ledger; a harness daemon with no record (or a harness peer) is a zero row.

**Security.** Loopback by default, a token (optional: with none the page opens straight in, only for a request whose `Host` is a loopback name, which stops DNS rebinding, and the command refuses to listen beyond loopback without one), an HttpOnly SameSite=Strict cookie, an `Origin` check on every write
  and on the socket (with no token it must be present too, so a bare `curl -X POST` is refused on an open gateway), a CSP that allows only the page's own files, roots for where agents may start (the whole filesystem unless `-r` narrows it), `full` shell
  unless the gateway was started with `--no-full`; `--no-full` also refuses creating and restarting every external bot (external-harness and plugin vendor). Anyone signed in can run commands as the user; the page says so.
* **Desktop client.** The desktop app in `clients/desktop` uses the page in a shell and speaks to the gateway from
  `app://-` (`settings.APP_ORIGINS`). It is let in **only while a token is set**, and every request still carries it as
  a bearer; `--client-origin` adds another origin for a client of your own, and is refused without a token. CORS
  answers the preflight without a token, `same_origin` treats an allowed origin as the gateway's own for writes and
  sockets, and a browser WebSocket offers its token as `Sec-WebSocket-Protocol: zettcode.token.<base64url>` because it
  cannot set a header. The server echoes the offered `zettcode` protocol on both accepts; a socket that is not signed in
  is accepted with that same subprotocol and then closed with 4401, because a close before the handshake is an HTTP 403
  that a browser reports as 1006, and a browser that negotiated a protocol refuses a handshake with none selected. The
  Android app in `clients/mobile` is a WebView shell that loads the gateway page at the gateway's own origin, so it uses
  the page's cookie and needs none of this origin machinery. `docs/internal/clients-app.md` has both sides.
* **A turn as it happens.** The gateway `watch`es every session in the roster; the broker tells a session how many
  watch it (`watched`), and only while any do, `RunStream` (so the terminal and a daemon alike) publishes `begin`,
  `text`, `thinking`, `tool`, `tool_end`, `end` through the messenger, which batches text for 60ms, and an external
  harness daemon publishes the same events from `ExternalDaemon.turn` (`begin` before the turn, assistant text,
  reasoning as `thinking` without its words, tool calls/outcomes with ids, and exactly one `end` in a `finally` after
  the journal's own end event or last write). The broker passes them on without keeping anything and skips a watcher
  that is half a queue behind instead of dropping it. Text is sent in lines of at most 4000 characters that also fit
  the broker's `MAX_STREAM` once JSON-escaped, so non-ASCII and escaped text is cut sooner (both `Messenger` and
  `ExternalSession` walk the escaped weight). The gateway keeps the turn so far for a page that opens mid-turn (`live`
  in a thread), and on `end` reads the store — or a harness daemon's journal — first, so the stored message is there
  before the live one goes; a turn whose session vanished or fell silent is dropped, and so is every live turn when the
  broker connection comes back (pieces were missed). The gateway `unwatch`es sessions that are no longer listed,
  because the broker caps what one connection watches. A direct turn that ended without an answer is sent back as a
  marked line (`sdk.types.DIRECT_*`) that the chat shows as a note until the person writes again.
* **Mobile.** One column under 720px: the list and the conversation slide over each other, the rail becomes a tab bar,
  safe-area insets and the visual viewport are respected, and the send key is Enter only with a fine pointer.

## Not yet

Choosing `collaboration_mode` in the New bot form (the API accepts it; the form leaves the daemon default).

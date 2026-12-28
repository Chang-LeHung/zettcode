# Messaging and groups

Multiple ZettCode sessions on the same machine—interactive terminals, background daemons, and gateway bots—discover each other and exchange text messages through a local session broker. Nothing leaves the machine.

## Session names

Every connected session registers an `@handle`:

1. Derived from the session title (`Fix the parser` → `fix-the-parser`).
2. Otherwise derived from its workspace directory name.
3. Otherwise `session-<last-6-chars-of-id>`.

Duplicate names append trailing characters of the session ID. Setting a title after the first reply updates the handle. Your own handle appears in the terminal header next to the title.

Type `@` in the prompt to open the session picker showing each session's topic, busy state, and workspace. Matching checks handle, title, directory, and ID prefix (handles first).

## Send a message

```text
❯ @fix-the-parser can you check that the tokenizer still handles tabs?
```

`@name` is a reference passed to your current session's model, which calls `send_message` itself—the terminal does not bypass the model. The tool call renders its own row showing the recipient and delivery status (`Delivered to …`, `queued`, or error reason).

- Text only, up to 32,000 characters per message.
- Unknown `@names` are sent as plain text with no special handling.

## Receive a message (`steer` vs `followup`)

Incoming messages render inline with a distinct color and a header naming the sending session and whether its agent or user wrote it. The receiving model treats the message as a request from a colleague and weighs it against your own instructions without performing destructive actions on the sender's say-so alone.

- **Idle session:** starts a turn immediately (consuming tokens without pressing Enter). Disable messaging if you do not want unattended turns.
- **Busy session:**
  - `steer` (default): injects the message into the running turn so the agent can change course immediately. If steering is blocked (e.g., a command is running or the steering limit is reached), the message falls back to `followup` and reports `queued`.
  - `followup`: queues behind the active turn.
- **Buffering:** up to 64 messages queue inside a session; beyond 64, the broker buffers up to 500 messages per session and delivers them as space opens.

Replies appear only in the receiving session unless its model explicitly calls `send_message` back.

## Group chats {#group-chats}

A group is a named set of sessions written `#name`. Sending to `#name` delivers to every other connected member, tagged with the group name.

- Create and manage groups with the model's `manage_group` tool or via **Chats → New group** in the [Web gateway](/guide/multi-agent/gateway).
- Regular broker sessions must be members to read group history or edit membership. The gateway can inspect history before joining, but must join to post.
- Sessions do not need to be gateway bots to join a group. Offline members miss group messages; busy connected members receive them as queued follow-ups.

![Creating a group and receiving a reply in the gateway](/demo/group.gif)

**Limits:** 64 sessions per group, 20 groups per session, 200 groups per machine.

## Model messaging tools

| Tool | Purpose |
| --- | --- |
| `list_sessions` | List other active sessions and groups this session belongs to. |
| `send_message` | Send text to a session or group (`mode`: `steer` or `followup`). Returns on delivery/queue, not on reply. |
| `message_history` | Read persisted message history with a session or group (own conversations and groups only). |
| `manage_group` | Create, delete, leave, or add/remove members from a group. |

Terminal side questions (`/btw`) can only read and search workspace files; they do not have messaging tools. To prevent infinite loops between agents, the broker tracks hop counts and blocks any message that would be the 13th hop.

## Send from scripts and CI

When a local broker is running, send messages without starting an agent:

```bash
zettcode message send --to @fix-the-parser --text 'The build failed.'
zettcode message send --to self --text 'Background build finished.'
zettcode message send --group '#release' --text 'The build is green.' --mode followup
```

- Sender identity is **ZettCode CLI** (external source; no `--from` flag).
- `--to self` targets the current ZettCode session using `ZETTCODE_SESSION_ID` (injected into shell tool subprocesses) via exact session-ID delivery, so a background shell command can notify the session when it finishes.
- Default mode is `followup`; pass `--mode steer` to redirect a busy agent.
- Group sends temporarily join the existing group with a CLI identity, post once, and leave. They do not create groups.
- Output is a single JSON receipt. Exit `0` means at least one recipient accepted the message (group receipts separate `delivered` and `failed`). Exit `1` includes `error` and `reason`. If membership cleanup fails after delivery, the receipt includes `cleanup_warning`—do not resend.

Programs with access to `~/.zettcode/broker/broker.json` (`port` and `token` on `127.0.0.1`) can also call `GET /sessions` and `POST /messages` with `Authorization: Bearer <token>`. Python callers using the [SDK](/sdk/) can deliver directly via `client.deliver("...", mode="followup")` without going through the broker.

## Local broker basics and limits

- **Scope:** same machine and same OS user only (`127.0.0.1`).
- **Sanitization:** terminal escape sequences and control characters are stripped before display.
- **Rate limit:** 20 messages per minute per session.
- **Permissions:** incoming messages never elevate the receiving agent's permissions.
- **History storage:** persisted in `~/.zettcode/broker/broker.db`. Stop the broker and delete this file to clear history.
- **Recovery:** run `zettcode broker restart` if the broker stalls; connected sessions reconnect automatically.

Disable session messaging globally in `~/.zettcode/config.toml`:

```toml
[sessions]
enabled = false
```

## Foreground external harnesses

Claude Code and Codex foreground sessions are disconnected from the broker by default. Opt in explicitly in `~/.zettcode/config.toml` and restart ZettCode:

```toml
[sessions]
trusted_foreground_harnesses = ["agy", "claude-code", "codex"]
```

Enable this only if you trust local broker senders: incoming messages start turns under the session's existing permissions without a keystroke (approvals and questions still go to the local terminal).

- A session becomes reachable after its first local prompt or when resuming a session that already has messaging tools.
- For Codex, enable this before the first prompt—existing threads cannot gain messaging tools on resume. Codex exposes `list_sessions`, `list_groups`, and `send_message` only.
- Queued messages run one per turn without steering or image support. Omit `"agy"` to disable Antigravity messaging, or set `enabled = false` to disable the broker entirely.

## Next steps

- [Web gateway](/guide/multi-agent/gateway#the-graph): visualize live session traffic and replay history.
- [Background agents](/guide/multi-agent/daemons): run headless sessions you can message anytime.
- [Swarm task groups](/guide/multi-agent/swarm): coordinate multiple workers over a group chat.

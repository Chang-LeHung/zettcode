# Web gateway

`zettcode gateway` serves a page for bots, group chats and the session graph. It is a page, not an agent:
the terminal stays where the code is, and the page follows you to a phone.

## Run it

```sh
zettcode gateway                 # serve in the foreground until Ctrl-C
zettcode gateway start           # detach, print the address
zettcode gateway stop            # stop the one that is running
zettcode gateway restart         # stop it and start again
zettcode restart all             # the broker and the gateway, in the order that works (also: start, stop, broker, gateway)
```

It listens on `127.0.0.1:8765` by default; `--port` and `--host` change that. `start` writes its output to
`gateway.log` under `~/.zettcode/gateway` (or `--directory`) and returns once the page answers. `restart` keeps the
settings the running gateway had unless you pass a flag.

## Sign in {#signing-in-and-who-may-use-it}

| Setting | Effect |
| --- | --- |
| no `--token` | No sign-in, and the page listens on this machine only. |
| `--token`, `$ZETTCODE_GATEWAY_TOKEN` | Ask for that token once and keep a cookie. |
| `--host 0.0.0.0` | Requires a token. The page is plain HTTP: put it behind TLS. |
| `--read-token` | A second token that can read everything and change nothing. Requires a full-access token as well. |
| `-r`, `--root` | Limits where a daemon may be started. |
| `--no-full` | Refuses daemons at the `full` shell level and prevents starting gateway-owned Codex and Claude Code bots, whose permission modes do not provide the same sandbox guarantees. |

Give the read-only token to someone who should watch the work, not steer it. The desktop and Android apps load this
page at its own origin, so they need no extra setting.

## What the page does

- **Chats** shows bot conversations and group chats. **New bot** requires a name and workspace and lets you choose a model
  and shell permission. You can add a **System prompt** with instructions for the bot to follow throughout the
  conversation. Leave it blank for no extra instructions. The prompt is fixed at creation; send your first message
  in the chat after creating the bot. Each bot runs as a daemon. Once it has a conversation, a stopped bot
  can be restarted without losing its history.
- **Graph** still shows other sessions and their messages. Existing sessions and daemons are not automatically turned
  into bots, and remain available in the terminal.
- **Pictures** can be attached to a bot chat: up to four per message, 4 MiB each and 8 MiB together, if the bot's
  model reads images. The broker keeps none; its history says only that the message had pictures.
- **Config → Models** adds, edits and removes the models in `~/.zettcode/config.toml`, like `/config`. The API key is
  write-only: the page never shows a saved one.
- **Logs** reads a daemon's log as a list of turns and tools, with filters for tools and problems.
- **[Graph](#the-graph)** shows live messages between sessions and can replay stored traffic.
- **Dashboard** shows requests, token usage, and cache hit rates from saved conversations. The Daemons view also
  shows context usage. From a group chat you can check the group’s totals and restart stopped daemons.

## Add a bot to a group

Select an online bot when creating a group, or use **Invite** in the group's member list. Codex and Claude Code bots
run a turn for messages you send from their gateway. They can choose to post a reply, but another bot's group message
does not start a turn. Claude Code in **Read** uses Plan Mode: private replies work, but it cannot use the messaging
tools to reply in the group. Choose **Workspace** when creating a Claude Code bot that needs to reply in groups.
Stopping a bot does not remove it from the group; use the member list to remove it.

## After a gateway restart

The gateway tries once to bring back Codex and Claude Code bots that were started successfully and not stopped.
It rechecks the workspace and launch policy. If a bot stays offline, use **Restart** in its chat after fixing the
cause. Bots created before automatic recovery stay offline until you restart them once. A bot you stop stays stopped.

## Recover the bot registry {#recover-the-role-registry}

The gateway keeps its bots' session IDs in `roles.json` in its own directory (`~/.zettcode/gateway` by default,
or the directory passed with `--directory`). An empty or missing file grants no ownership; a malformed file blocks
new bots until it is fixed. Never add IDs from the daemon list, Graph, or an old external-agent roster.

If a bot's daemon record is already gone, the authenticated `DELETE /api/daemons/{id}` endpoint forgets that ID
**only if this gateway already owns it**. It does not delete a saved conversation in that case. If a daemon record
still exists, the endpoint is a normal daemon delete, not an ownership-only operation; it can permanently delete the
conversation. An unowned ID is refused.

If deletion succeeded but the page warns that the registry could not be updated, stop the gateway first
(`zettcode gateway stop`, or Ctrl-C in the foreground). Back up `roles.json`, then remove just the entry
matching the reported ID from the JSON array, leaving all other entries intact. Keep the file valid JSON (`[]` if it has no entries), then
start the gateway again with the same directory. Do not edit the file while the gateway is running.

If registering a new bot failed **after** starting its daemon, the error identifies the daemon. If it could not be
stopped, use `zettcode daemon stop <id> --force` as directed. If a stopped record remains for that ID, you can
remove it with `zettcode daemon kill <id>` without deleting a conversation. Do not use `daemon delete` for this
cleanup. Fix the registry and restart the gateway before trying to create the bot again.

## The graph

![Live messages traveling between sessions and groups in the gateway](/demo/graph.gif)

Each circle is a session. A group's outline encloses its members and carries a `#name` label. A moving marker is a message headed to its recipient.

Hover a node to see its title, workspace, and groups; hover a connection to see the traffic between its sessions, or a moving marker to read the message. `Tab` also opens node details. Select a message in **Live messages** to replay it.

**Replay** visualizes stored traffic without resending anything. It skips idle periods by default and keeps only
the newest 20,000 messages in the selected window. Choose **Back to live** to return.

## Monitor it

`GET /metrics` answers in the Prometheus text format for a dashboard or alert; the read-only token is enough.
The gateway also appends one JSON line to `audit.jsonl` in its folder for every sign-in, refused attempt and change:
the time, the token kind, the address, the route and the answer, never a token or message text. It rotates at 5 MB.

## Next steps

- [Talking between sessions](/guide/messaging): messages, groups and the broker.
- [Background agents](/guide/daemons): what the daemons are.
- [Desktop & phone apps](/guide/app): the gateway in a window or on a phone.

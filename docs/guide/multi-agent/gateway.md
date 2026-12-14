# Web gateway

`zettcode gateway` serves a browser interface for managing bots, group chats, logs, model configuration, usage metrics, and the live session graph. Keep your terminal where the code lives and monitor or steer work from any browser, desktop window, or phone.

## Start and stop

```bash
zettcode gateway                 # run in foreground until Ctrl-C
zettcode gateway start           # detach and print URL
zettcode gateway stop            # stop running gateway
zettcode gateway restart         # restart with existing flags unless overridden
zettcode restart all             # restart broker and gateway in order (also: start, stop, broker, gateway)
```

Default address: `127.0.0.1:8765` (override with `--host` and `--port`). `start` logs to `~/.zettcode/gateway/gateway.log` (or `--directory`) and returns once the server responds.

## Sign-in and access control {#signing-in-and-who-may-use-it}

| Flag / env | Behavior |
| --- | --- |
| *(no token)* | No authentication; binds to loopback only. |
| `--token`, `$ZETTCODE_GATEWAY_TOKEN` | Prompts for the token once and sets a 30-day session cookie. |
| `--host 0.0.0.0` | Requires `--token`. Serves plain HTTP—place behind TLS for untrusted networks. |
| `--read-token` | Secondary read-only token (can view everything, change nothing). Requires a full-access `--token`. |
| `-r`, `--root DIR` | Restricts directories where bots/daemons can be started. |
| `--no-full` | Disallows `full` shell permission and blocks gateway-owned vendor bots (Codex, Claude Code, Gemini). |

The desktop and Android apps load the gateway page at its own origin and need no extra CORS or token configuration.

## Web interface

- **Chats & New bot:** view bot conversations and group chats. Click **New bot**, choose a backend (ZettCode, or Codex, Claude Code, and Gemini with `zettcode[code-agents]` installed), name, and model. Local-file backends require a workspace and shell permission level. Optionally set a **System prompt** (fixed at creation). Send the first message in the chat after creation; stopping a bot preserves its history.
  - For ZettCode bots, **Shell access → Ask first** routes approvals to a terminal's [`/inbox`](/guide/multi-agent/daemons#daemon-choices) on the same broker (you cannot approve in the browser). Approved commands run once unsandboxed; without a listener, they are denied. Default is **Sandboxed**; **Restart** preserves the saved level.
  - ZettCode bots with vision-capable models accept up to 4 image attachments per message (4 MiB each, 8 MiB total). Vendor bots accept text only. The broker does not store image payloads.
- **Config → Models:** add, edit, and remove `~/.zettcode/config.toml` models. API keys are write-only and never displayed.
- **Logs:** inspect daemon logs as structured turns and tool calls with filters for tools and errors.
- **Dashboard:** view request counts, token usage, cache hit rates, daemon context usage, and group totals. Restart stopped daemons directly from group chats.
- **[Graph](#the-graph):** monitor live traffic and replay stored message history.

Existing terminal sessions and daemons still appear in **Graph** and remain accessible from the terminal; they are not converted into gateway bots.

### Vendor bots (Codex, Claude Code, Gemini)

Install `zettcode[code-agents]` on the gateway host to enable vendor backends under **New bot → Backend**.

- **Models:** Codex and Claude Code query the local runtime's model list (**Default** uses local vendor config); Gemini queries the Google API using the gateway's key.
- **Claude Code settings:** gateway Claude Code bots load user-level settings only, not workspace `CLAUDE.md` or project settings. Put bot-specific instructions in **System prompt**.
- **Gemini setup:** set `GEMINI_API_KEY` or `GOOGLE_API_KEY` in the gateway environment and restart the gateway. **Default** selects `gemini-3.5-flash-lite`. Gemini runs via Google's Python SDK (text-only, no files/tools/shell, no workspace required). Chat history remains visible after restart, but model context resets when the bot stops.
- **Groups:** add online bots during group creation or via **Invite** in the member list. Vendor bots respond to messages you send from their owning gateway, not to other bots' group messages. For Claude Code to reply in groups, select **Workspace** permission (**Read** uses Plan Mode and cannot call messaging tools in groups). Stopping a bot does not remove it from groups.
- **Restart recovery:** after a gateway restart, the gateway attempts once to restart vendor bots that were running (rechecking launch policy and workspace). Stopped bots stay stopped.

### Recover the bot registry {#recover-the-role-registry}

The gateway tracks owned bot IDs in `roles.json` inside `~/.zettcode/gateway` (or `--directory`). Never manually insert IDs from `daemon list` or Graph. Back up `roles.json` and remove Gemini entries before downgrading to an older gateway version.

- **Missing daemon record:** an authenticated `DELETE /api/daemons/{id}` removes an owned ID from `roles.json` without deleting history. If the daemon record still exists, the endpoint performs a normal daemon delete (which can delete the conversation).
- **Failed registry update after delete:** stop the gateway (`zettcode gateway stop`), back up `roles.json`, remove only the reported ID from the JSON array (keep valid JSON, e.g. `[]`), and restart the gateway. Never edit `roles.json` while the gateway is running.
- **Failed registration after spawn:** stop the reported daemon (`zettcode daemon stop <id> --force` if needed), remove its record with `zettcode daemon kill <id>` (not `daemon delete`), fix `roles.json`, and restart.

## Graph and Replay {#the-graph}

![Live messages traveling between sessions and groups in the gateway](/demo/graph.gif)

- **Nodes:** circles represent sessions; labeled outlines (`#name`) enclose group members; moving markers represent in-flight messages.
- **Inspect:** hover a node for title, workspace, and groups; hover an edge for traffic counts; hover a moving marker to read the message; press `Tab` to cycle node details. Click any entry in **Live messages** to replay it.
- **Replay:** switch to **Replay** to animate stored message history without resending anything. Idle periods are skipped by default; windows cap at the newest 20,000 messages. Click **Back to live** to resume live monitoring.

## Metrics and audit log

- **Prometheus metrics:** `GET /metrics` returns Prometheus text format for dashboards and alerts. A `--read-token` is sufficient.
- **Audit log:** every sign-in, rejected request, and mutation appends one JSON line to `audit.jsonl` in the gateway directory (timestamp, token kind, client address, route, status—never tokens or message bodies). Rotates automatically at 5 MB.

## Next steps

- [Desktop, mobile & editor clients](/guide/multi-agent/clients): open the gateway in Electron or Android, or use Zed ACP.
- [Messaging & groups](/guide/multi-agent/messaging): session handles, groups, and broker CLI.
- [Background agents](/guide/multi-agent/daemons): manage daemons directly from the terminal.

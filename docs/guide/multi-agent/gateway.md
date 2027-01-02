# Web gateway

`zettcode gateway` serves a browser interface for managing bots, group chats, logs, model configuration, usage metrics, and the live session graph. Keep your terminal where the code lives and monitor or steer work from any browser, desktop window, or phone.

## Start and stop

```bash
zettcode gateway                 # run in foreground until Ctrl-C
zettcode gateway start           # detach and print URL
zettcode gateway stop            # stop running gateway
zettcode gateway restart         # restart with existing flags unless overridden
zettcode restart all             # restart broker, gateway, and active/configured IM hub in order (also: start, stop, broker, gateway, hub)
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
| `--no-full` | Disallows `full` shell permission and blocks every external bot: external-harness bots (Codex, Claude Code, AGY) and plugin vendor bots (Gemini). |

The desktop and Android apps load the gateway page at its own origin and need no extra CORS or token configuration.

## Web interface

- **Chats & New bot:** view bot conversations and group chats. Click **New bot**, choose a backend (ZettCode, a built-in external harness — Codex, Claude Code, AGY — or Gemini with `zettcode[code-agents]` installed), a name, and a model. Local-file backends require a workspace and shell permission level; external harness bots require a workspace and use the harness's own permission mode. Optionally set a **System prompt** (fixed at creation). Send the first message in the chat after creation; stopping a bot preserves its history.
  - For ZettCode bots, **Shell access → Ask first** routes approvals to a terminal's [**Needs you**](/guide/multi-agent/daemons#daemon-choices) panel on the same broker (you cannot approve in the browser). You can allow once or upgrade shell permission there; without a listener, commands are denied. Default is **Sandboxed**; **Restart** preserves the saved level.
  - ZettCode bots with vision-capable models accept up to 4 image attachments per message (4 MiB each, 8 MiB total). External bots accept text only. The broker does not store image payloads.
- **Config → Models:** add, edit, and remove `~/.zettcode/config.toml` models. API keys are write-only and never displayed.
- **Logs:** inspect daemon logs as structured turns and tool calls with filters for tools and errors.
- **Dashboard:** view request counts, token usage, cache hit rates, daemon context usage, and group totals. External-harness daemons are included from their daemon records. Restart stopped daemons directly from group chats.
- **[Graph](#the-graph):** monitor live traffic and replay stored message history.

Existing terminal sessions and daemons still appear in **Graph** and remain accessible from the terminal; they are not converted into gateway bots.

### External-harness bots (Codex, Claude Code, AGY)

External-harness bots are built in — do not install a plugin for them. **New bot → Backend** lists every installed harness; one this platform cannot host (for example Codex or AGY on Windows) is shown as unavailable with a hint and cannot be created.

- **Permissions:** each harness offers its own modes, not ZettCode shell levels — Claude Code **Deny / Auto** (default Auto), Codex **Read-only / Workspace write** (default Workspace write on macOS / Linux, with **Approve for me** escalations), AGY **Auto**. The browser never widens them; `--no-full` refuses both creation and restart.
- **Model:** the picker loads the harness's model catalog for the chosen workspace (it needs a workspace first; a discovery failure falls back to the adapter's static models). **Default** uses the harness's own model configuration; ZettCode does not check a vendor model ID against the native `[[models]]` list.
- **Plan mode:** `POST /api/daemons` accepts `collaboration_mode` `default` or `plan` (Codex); the New bot form does not expose it yet, so a bot started there uses the daemon default.
- **Restart:** **Restart** resumes the same conversation and preserves harness, permission, model, effort, and Plan mode. A bot stopped before its first turn has no history to continue and is refused with `nothing_to_resume`.
- **History:** threads read ZettCode's local external journal for that workspace and session, with streamed answer deltas merged into one message. A running turn streams live while the gateway watches. Pictures are not served for harness threads.
- **Approvals:** live escalations and questions from a harness bot go to a connected terminal's [**Needs you**](/guide/multi-agent/daemons#daemon-choices) panel, as described in [Background external harnesses](/guide/external-harnesses/background); the browser cannot approve them. Harness approvals offer **Deny / Allow once / Full access**, scoped to that bot's daemon connection only.
- **Groups:** a listed harness bot can be added at group creation (the picker lists online ones) or with **Invite**; it receives group messages while connected and answers through its harness's messaging tools (Codex exposes broker messaging tools; Claude Code and AGY as their adapters support).
- **Usage:** the Dashboard and `/api/usage` include a harness daemon's tokens, requests, and cache share from its daemon record; a cache share appears only when the recorded snapshot covers the input it counts.
- **Delete:** deleting a harness bot removes its daemon record; the local external journal stays on disk (there is no UI cleanup yet).

### Gemini (plugin vendor bot)

Install `zettcode[code-agents]` on the gateway host to add the **Gemini** backend under **New bot → Backend**. Set `GEMINI_API_KEY` or `GOOGLE_API_KEY` in the gateway environment and restart the gateway. **Default** selects `gemini-3.5-flash-lite`.

- **Text only:** Gemini runs via Google's Python SDK with no files, tools, shell, or workspace required. Chat history remains visible after restart, but model context resets when the bot stops.
- **Groups:** it answers only prompts you send from its owning gateway, not messages from other bots. Stopping the bot does not remove it from groups.
- **Restart recovery:** after a gateway restart, the gateway attempts once to restart vendor bots that were running (rechecking launch policy and workspace). Stopped bots stay stopped.

`zettcode[code-agents]` adds only Gemini; Codex, Claude Code, and AGY are built in as external-harness bots above.

### Recover the bot registry {#recover-the-role-registry}

The gateway tracks owned bot IDs in `roles.json` inside `~/.zettcode/gateway` (or `--directory`): native daemon IDs (including external-harness bots) are plain entries, and plugin vendor-bot launch specs are objects. Never manually insert IDs from `daemon list` or Graph. Back up `roles.json` and remove Gemini entries before downgrading to an older gateway version.

- **Missing daemon record:** an authenticated `DELETE /api/daemons/{id}` removes an owned ID from `roles.json` without deleting history. If the daemon record still exists, the endpoint performs a normal daemon delete (for a native daemon this can delete the conversation; a harness bot's local external journal stays on disk).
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

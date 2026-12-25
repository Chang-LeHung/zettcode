# Gateway external agents

The gateway runs two kinds of managed programs besides its own native daemons, and they are kept apart:

- **External-harness bots** are ordinary ZettCode daemons launched on an installed external harness (`codex`,
  `claude-code`, `agy`). The gateway creates them through `POST /api/daemons` with a `harness`, records them as
  native role IDs in `roles.json`, and lists them as daemon threads (`kind="daemon"`, `Thread.harness` set, no
  `provider`). Their conversation is the local external journal; stop, restart and delete are the daemon routes.
  `docs/internal/gateway.md` holds the catalog, validation, journal display, unread, group and usage rules.
- **Plugin vendor bots** are owned `BotProvider` runtimes published under `zettcode.gateway.external`. The shipped
  plugin set offers only **Gemini** (`zettcode-code-agents`); Codex and Claude Code moved to the built-in external
  harnesses, so the ownership registry still accepts the provider names `codex`/`claude` but no distribution
  registers them.

The legacy external-agent manager starts broker sessions for installed plugins in the embedding process. An embedder
must opt into that lifecycle explicitly. The shipped web gateway does not start these sessions or restore the roster;
connected external sessions can appear in its Graph but not in its private role list. Legacy agents cannot join groups
(see below).

A managed agent is installed code, not a program that connects to the broker by itself (see `broker-external.md`).

## Plugin contract

A plugin is a class registered under the `zettcode.gateway.external` entry-point group:

```toml
[project.entry-points."zettcode.gateway.external"]
echo = "my_package:EchoAgent"
```

```python
from zettcode.broker.external import ExternalSession
from zettcode.broker.models import Incoming, Receipt
from zettcode.gateway.agents import AgentPlugin


class EchoSession(ExternalSession):
    async def on_message(self, message: Incoming) -> Receipt:
        await self.reply(message, message.text)
        return Receipt(True, disposition="delivered")


class EchoAgent(AgentPlugin):
    name = "echo"
    title = "Echo"
    description = "Answers with what it hears"

    def create(self, session_id: str, title: str) -> ExternalSession:
        return EchoSession(session_id, title, kind="zettcode")
```

`AgentPlugin.create` returns an **unconnected** `ExternalSession`; the manager calls `connect` and waits for
registration. It closes the session when it is removed or the enabled service stops.

`AgentPlugin.probe()` is the gate before that: it returns an empty string when the agent can run, or the sentence that
says why not (and what to do). It runs in the embedding process (so a program is looked for on the PATH a turn will use),
must be quick, and must not start the program or check a login. `AgentManager._start` refuses with it before `create`,
so nothing is registered or put on the roster for an agent that cannot run, and `available()` carries
`runnable`/`reason` for the embedding client. It is advice that can go stale: a turn that fails still answers
with its own sentence. When enabled, the keeper retries roster entries that cannot start every few seconds.

`kind="zettcode"` is a **claim**, not a verified identity: the broker takes the session's word for it, and it is
equivalent to holding the broker token. Only a plugin the reader would trust with that token may use it. The plugin
vendor bots (`BotProvider`, such as Gemini) register as ordinary external sessions with `kind="external"`. An
ordinary external script that connects by itself stays `kind="external"` and keeps the narrower permissions.

## Group membership

The owner explicitly adds owned bots through group creation or invitation. Two kinds may be admitted:

- A plugin vendor provider must opt in with `BotProvider.gateway_groups` (Gemini does), and the bot must be online to
  be added. It answers group messages from its owning gateway only and does not start a turn from another bot's group
  message. A prompt it refuses is reported to the sender as a rejected send, with nothing posted to the group; a turn
  that runs and fails answers with its short error sentence in the chat that asked (the group for a group prompt).
- An external-harness daemon bot is a daemon thread, not a provider: it may join a group or be invited while it is
  listed, like any listed daemon, and it receives group messages over the broker. It replies through its harness's own
  broker tools (Codex exposes `list_sessions`, `list_groups` and `send_message`; Claude Code and AGY as their adapters
  allow), never by the gateway rewriting a final answer. Group history and messages go through the broker as for any
  member.

Legacy roster entries and other external agents still cannot be added through the gateway, even when they register
as `zettcode` under a plugin. The legacy `create_agent` service refuses `group`. Broker memberships are by ID and
survive a bot stopping or restarting. Remove an offline member with `DELETE /api/groups/{name}/members/{id}`
or from the group's member list.

## Web gateway

The web app manages owned bots: native daemon IDs (including external-harness daemon bots) as native entries in
`roles.json`, and plugin vendor bots through `/api/bots/vendor` with external-role entries. It restores only vendor
bots' saved running intent; a stopped harness bot is started again through the daemon restart route. It does not
restore or modify the legacy external-agent roster. `GET /api/config` lists `vendor_providers` (today `["gemini"]`
when the plugin is installed) and the installed harness catalog for the New bot form. The vendor model-list route asks
`BotProvider.models()` for SDK model IDs and labels without creating a bot; a provider can return an empty list if it
has no choices to expose. The harness model route asks the installed adapter's discovery for a workspace and reports
whether it fell back to static models. `--no-full` refuses both kinds of external bot to create and restart.

## Lifecycle and failure

- A plugin that raises while loading is logged and skipped; it does not stop the embedding service.
- A duplicate `session_id` is refused.
- A failed `connect` closes the partial session and reports the failure to the caller.
- A `group` argument to `create_agent` is refused (see "Group membership").
- A vendor bot's creation persists a fresh identity before connecting; a failed launch leaves a retryable offline
  record (BOTP4). A harness daemon bot's own daemon record is the bot: a failed spawn leaves no ownership, and a
  failed ownership save force-stops the new daemon; deleting the bot removes the daemon record but leaves its local
  external journal on disk.

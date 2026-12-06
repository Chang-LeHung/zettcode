# Gateway external agents

The legacy external-agent manager starts broker sessions for installed plugins in the embedding process. An embedder
must opt into that lifecycle explicitly. The shipped web gateway does not start these sessions or restore the roster;
connected external sessions can appear in its Graph but not in its private role list. The gateway keeps external agents
out of groups (see below).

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
equivalent to holding the broker token. Only a plugin the reader would trust with that token may use it. The code-agent
plugins stay `kind="external"`. An ordinary external script that connects by itself stays `kind="external"`
and keeps the narrower permissions.

## Group membership

The owner explicitly adds online, gateway-owned bots through group creation or invitation. A provider must opt in
with `BotProvider.gateway_groups`; its runtime receives the gateway's broker session ID at launch (not from the
registry or HTTP). Codex and Claude Code accept group prompts only from that ID. They can post
through `send_message`, but do not broadcast final text. This is a loop guard, not authentication against the
broker owner: ordinary external sends reset hops, and cannot trigger another owned vendor group turn.

Legacy roster entries and other external agents still cannot be added through the gateway, even when they register
as `zettcode` under a plugin. The legacy `create_agent` service refuses `group`. Broker memberships are by ID and
survive a bot stopping or restarting. Remove an offline member with `DELETE /api/groups/{name}/members/{id}`
or from the group's member list.

## Web gateway

The web app manages owned bots through `/api/bots/vendor` and restores only their saved running intent. It does not
restore or modify the legacy external-agent roster. The model-list route asks `BotProvider.models()` for SDK model
IDs and labels without creating a bot; a provider can return an empty list if it has no choices to expose.

## Lifecycle and failure

- A plugin that raises while loading is logged and skipped; it does not stop the embedding service.
- A duplicate `session_id` is refused.
- A failed `connect` closes the partial session and reports the failure to the caller.
- A `group` argument to `create_agent` is refused (see "No external agent in a group").

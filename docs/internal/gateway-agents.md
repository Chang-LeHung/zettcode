# Gateway external agents

An **external agent** is a session the gateway starts for an installed plugin. The plugin runs in the gateway
process; the session is an ordinary registered broker session, so Chats and the graph see it like any other. Only
managed plugins that opt in with their current settings are offered for group membership.

This is not the same as a program that connects to the broker by itself (see `docs/internal/broker-external.md`).
A gateway agent is installed code, and the gateway owns its lifecycle.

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

`AgentPlugin.create` returns an **unconnected** `ExternalSession`; the gateway calls `connect`, waits for
registration. The manager closes the session when it is removed
or the gateway stops.

`AgentPlugin.probe()` is the gate before that: it returns an empty string when the agent can run, or the sentence that
says why not (and what to do). It runs in the gateway process (so a program is looked for on the PATH a turn will use),
must be quick, and must not start the program or check a login. `AgentManager._start` refuses with it before `create`,
so nothing is registered or put on the roster for an agent that cannot run, and `available()` carries
`runnable`/`reason` for the page to grey the type out. It is advice that can go stale: a turn that fails still answers
with its own sentence. A roster entry that cannot start is retried by the gateway's keeper every few seconds.

`kind="zettcode"` is a **claim**, not a verified identity: the broker takes the session's word for it, and it is
equivalent to holding the broker token. Only a plugin the reader would trust with that token may use it. The code-agent
plugins stay `kind="external"`. An ordinary external script that connects by itself stays `kind="external"`
and keeps the narrower permissions. A `kind="zettcode"` agent sends with `via="agent"`; `ExternalSession.send_group`
and `join_group` stay on the contract, but the gateway does not call them (below).

Set `AgentPlugin.accepts_groups` to `True` only when the handler never automatically replies to group traffic.
The echo example above must remain opted out. Override `group_ready()` if current settings can disable group
support; it must be quick and must not start a runtime. If it fails, the gateway treats the plugin as opted out.

## Group membership

`invite_group` and `create_group` accept a managed plugin agent (online or on the saved roster) only if its current
settings allow groups. Independently registered external programs are not offered by the gateway. Start an agent
first, then invite it; `create_agent` does not combine the two operations. The broker still requires owner access
for membership changes.

SDK code agents automatically answer only direct chats. A peer or group turn sends a normal reply only through its
messaging tool, which passes on the incoming hop count so the broker stops forwarding at its limit. Custom CLI
settings disable group eligibility and do not run peer or group prompts even if the agent was already a member. Existing
memberships are not removed automatically; use the group's member list or `DELETE /api/groups/{name}/members/{id}`.

## Page API

| Route | What it does |
| --- | --- |
| `GET /api/agents` | the installed types: `{agents: [{name, title, description}]}` |
| `POST /api/agents` | `{kind, title?}` starts one and returns `{agent, thread}`; a `group` is refused |
| `DELETE /api/agents/{session_id}` | stops one |

The New page shows a form for the installed types. A created agent appears in Chats after the next refresh; its
messages are handled by the plugin's `on_message`.

## Lifecycle and failure

- A plugin that raises while loading is logged and skipped; it does not stop the gateway.
- A duplicate `session_id` is refused.
- A failed `connect` closes the partial session and is reported on the form.
- A `group` in the start request is refused; group membership is a separate operation.

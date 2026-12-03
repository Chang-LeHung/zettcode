# What it can do

## JIT harness

Use `/harness gen` to ask the model for a reusable Python tool, for example to find `TODO` comments and group them by
file. The model can call the tool in the same turn; use `/harness` to browse tools and notes later.
[The JIT harness →](/guide/harness)

## Code review

Run `/code-review` before committing, or add a focus such as `/code-review error handling in src/api.py`. A separate
agent reviews your uncommitted changes and reports back. [Code review →](/guide/code-review)

## Background agents

Use `/bgagent <task>` to hand off a long task. The background session can keep working after you close the terminal.
For CLI setup and permission levels, see [Background agents](/guide/daemons).

## Messaging between sessions

Type `@` in the composer to mention another session on the same machine. The agent can send it a task or question.
[Messaging →](/guide/messaging)

## Groups

Use `#name` to refer to a group. A group message reaches every connected member. Create one from **New group** in
the gateway’s Chats page or ask a session to create it. [Group chats →](/guide/messaging#group-chats)

## The Graph page

Open **Graph** in the gateway to see agent traffic. **Replay** visualizes past messages without resending them.
[Graph →](/guide/gateway#the-graph)

## The web gateway

Run `zettcode gateway start` to manage sessions and daemons from a browser. It defaults to `127.0.0.1:8765`; read
[Web gateway](/guide/gateway) before exposing it to other machines. See also [Desktop & phone apps](/guide/app).

## Codex and Claude Code

With `zettcode[code-agents]` (or `[all]`) and the corresponding CLI installed, open **New → External agent** in the
gateway. Check the [permission settings](/guide/code-agents) before starting an external agent; it defaults to `full`.

# What it can do

Once [a model is connected](/guide/getting-started#connect-a-model), try two workflows that go beyond one agent in one terminal: turn repeated steps into a tool with the **JIT harness**, or split independent work across **agent teams**. The examples below use plain `zettcode`; connecting Codex or Claude Code additionally needs the `code-agents` plugin and the corresponding CLI.

## JIT harness

Suppose you want to check which `TODO` comments are left after each round of changes. Instead of having the model search and sort the same files every time, ask it to build a reusable tool. In ZettCode, run:

```text
/harness gen Find the TODO comments in this repository and group them by file
```

The model can write, load, and run the tool in the same turn. Later, ask it to check the TODOs again using that tool. The model gets the grouped result without having to read each intermediate result back into the conversation.

![The harness browser with tabs for repositories, tools, and files](/screens/harness.svg)

Open `/harness` to inspect what was saved. Press **Tab** to see the tools and files in a repository. `/harness reset` turns the harness off for this run without deleting its tools. See the [JIT harness guide](/guide/harness) for reuse across sessions and what permissions generated tools have.

## Code review

When the diff is ready, run `/code-review` before committing. You can narrow the review to a concern:

```text
/code-review error handling in src/api.py
```

The separate reviewer reads the uncommitted changes without editing them. The current agent handles any fixes and can ask the reviewer to check again. A review does not commit changes for you. See [Code review](/guide/code-review) for the review loop and permission rules.

## Background agents

An agent team can start with just two sessions: your interactive session and a background agent (daemon). For example, keep editing a feature while a daemon maps the test coverage:

```text
/bgagent List the tests that cover this feature and report gaps. Do not edit files.
```

The current agent hands off the task and reports the daemon's name and session ID. It does not wait for the result. Open `/hub` and press **Tab** until you reach **Daemons** to see whether it's working. The daemon can keep running if you close the terminal; its results return as session messages.

![The Daemons tab in /hub, showing each agent's state, current turn duration, and workspace](/screens/hub.svg)

The handoff uses the same workspace, not a new Git worktree. Use different worktrees if both sessions will edit in parallel. A daemon cannot ask for shell approval: `/bgagent` converts `ask` to `safe`. See [Background agents](/guide/daemons) to start, stop, or assign a role to one yourself.

## Messaging between sessions

To follow up, type `@` in the ZettCode input box and pick the daemon's session from the list. Then write a request, for example, “Check whether the pagination tests cover an empty result.” Selecting a session identifies the recipient; the current agent sends the message and the tool row shows whether it was delivered or queued. This also works between interactive sessions on the same machine. See [Messaging](/guide/messaging).

## Groups

Use a group when several agents need the same update. For example, put a reviewer and a tester in `#release-check` so one message with the changed files and acceptance criteria reaches both. In the gateway, go to **Chats → New group**, choose the sessions to include, then open the new chat and send the update.

![Creating a group chat and receiving a reply from a background agent](/demo/group.gif)

A group message reaches every other connected member. If only the tester needs to act, address that session rather than sending a new task to the whole group. See [Group chats](/guide/messaging#group-chats).

## The Graph page

Open **Graph** in the gateway to see who is talking to whom. Each node is a session, an outline groups its members, and moving markers show messages traveling to recipients.

![Gateway Graph showing messages traveling between sessions and groups](/demo/graph.gif)

Hover a node or message for details. To see how an earlier handoff unfolded, use **Replay**; it redraws stored traffic without sending any messages. Choose **Back to live** to return to current traffic. See [The graph](/guide/gateway#the-graph).

## The web gateway

From your shell, start the gateway and open the address it prints (normally `http://127.0.0.1:8765`):

```bash
zettcode gateway start
```

Use **Chats** to read a daemon's conversation or send it a follow-up, and **Logs** to inspect its turns and tools. Run `zettcode gateway stop` when you're done with the web interface. It listens locally by default; read the [sign-in and access settings](/guide/gateway#signing-in-and-who-may-use-it) before connecting from another device.

## Codex and Claude Code

With `zettcode[code-agents]` (or `[all]`) and the corresponding CLI installed and signed in, open **New → External agent** in the gateway. Select the provider and workspace and check the [permission settings](/guide/code-agents) before starting: external agents default to `full`. Once connected, open their individual chat to send a task. The gateway does not let you add external agents to groups.

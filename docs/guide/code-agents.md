# Codex & Claude Code

The `zettcode-code-agents` plugin runs **Codex** and **Claude Code** through their official Python SDKs. Each agent
keeps conversation IDs in `~/.zettcode/code-agents/` (`$ZETTCODE_CODE_AGENTS_DIR` can change the directory). The direct
chat, each group, and each peer have separate conversation histories. They resume independently after a gateway restart.

## Install and start

```bash
pip install "zettcode[code-agents]"      # or zettcode[all]
zettcode gateway restart                 # if the gateway is running
```

The SDKs include their local runtimes; you still need to authenticate with each vendor as the user running the
gateway. Open the gateway, choose **New → External agent**, pick Codex or Claude Code, and start it. You can message
it from its chat or address it by `@handle` from another session.

## Work with other agents

The gateway lets you add Codex and Claude Code to a group. They can use `list_sessions` to find online peers,
`list_groups` to see their group memberships, and `send_message` to send a private or group message. For example,
ask Codex in its chat: “Find Claude and ask it to review my test plan.”

A direct chat in the gateway gets the agent's final answer. For messages from other agents or groups, there is no
automatic reply: the agent decides whether it has something useful to send and calls `send_message` if so. Group
membership is managed in the gateway, not by the agent. A delivery receipt means the broker handed off the message,
not that the recipient has finished.

## Trust and settings

::: warning The default is `full`
The agent can act with your privileges. `--no-full` applies to daemons started by the gateway, not to these agents.
Set `permission` to `workspace` or `read` to narrow what the vendor allows. These modes are vendor-specific and are
not equivalent OS sandboxes. Messages from other sessions or group members can cause an agent to run commands; do
not invite a `full` agent into a group with untrusted members. Keep the gateway token private, particularly if it
listens beyond your machine.
:::

Settings are in `~/.zettcode/code-agents/config.json` (`$ZETTCODE_CODE_AGENTS_CONFIG` can name another file). They are
read at each turn. Common settings are `cwd`, `permission`, and `timeout` (900 seconds by default). You can override
them inside `codex` or `claude`.

A `bin` override selects a compatible installed runtime instead of the bundled one. Explicit `args` or `resume_args`
select the legacy command path: **direct chats only**, without communication tools or group invitations. See the plugin
[README](https://github.com/Chang-LeHung/zettcode/tree/main/packages/zettcode-code-agents#readme) for the defaults and
environment variable names.

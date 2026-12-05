# zettcode-code-agents

Gateway plugins for **Codex** and **Claude Code**. The default backend uses their official Python SDKs and bundled
runtimes. Install this package alongside the gateway and restart it. The **New** page offers both agents. Authenticate
with each vendor as the user running the gateway; installing the plugin does not provide model credentials.

Each agent is a persistent external broker session. Its vendor conversation IDs are kept in `~/.zettcode/code-agents/`
(or `$ZETTCODE_CODE_AGENTS_DIR`). Direct chat, each group, and each peer resume separate conversations. The old shared
ID is retained only for direct chat; groups and peers start fresh when first used after upgrading. A direct gateway chat gets the
final answer automatically. Peer and group messages get no automatic reply: the agent decides whether to send a useful
reply or update with `send_message`. An agent can also start a conversation with a peer from a direct chat. Images are
not supported.

## Communication tools

| Tool | Use |
| --- | --- |
| `list_sessions` | Find connected sessions, their handles and IDs. |
| `list_groups` | Show the groups this agent belongs to. |
| `send_message` | Send `message` to exactly one `to` (handle or ID) or `group`. The delivery receipt is not the recipient's answer. |

Add the agent to a group from the gateway before asking it to send there. These tools use the agent's existing
broker identity; they cannot manage groups or read group history. Code agents are instructed not to reply to FYIs,
acknowledgements, or unrelated group traffic unless they have something useful to add.

## Settings

Edit `~/.zettcode/code-agents/config.json` (or `$ZETTCODE_CODE_AGENTS_CONFIG`). The plugin rereads it at the start of
every turn. Per-agent `codex` or `claude` settings override shared settings:

```json
{
  "permission": "workspace",
  "timeout": 900,
  "codex": { "cwd": "~/work/api" }
}
```

`cwd` defaults to the gateway's working directory (or `$ZETTCODE_CODE_AGENTS_CWD`). `timeout` defaults to 900 seconds
(or `$ZETTCODE_CODE_AGENTS_TIMEOUT`). The queue defaults to four waiting turns (`$ZETTCODE_CODE_AGENTS_QUEUE`).
`permission` defaults to `full`, independent of the gateway's `--no-full` daemon setting.

| Permission | Codex sandbox (new and resumed) | Claude Code permission mode |
| --- | --- | --- |
| `full` | Full access | `bypassPermissions` |
| `workspace` | Workspace write | `acceptEdits` |
| `read` | Read only | `plan` |

If the SDK explicitly reports that a saved conversation no longer exists before starting the turn, the plugin
starts a fresh conversation for that scope. It does not replay turns after other errors.

These are vendor-specific settings, not identical OS sandbox guarantees. In particular, Claude Code's permission mode
is not an OS-level sandbox. Broker messaging has its own access rules and is not a filesystem permission.

### Runtime override and legacy commands

Set `bin` inside `codex` or `claude` (or `ZETTCODE_CODEX_BIN` / `ZETTCODE_CLAUDE_BIN`) to use a compatible local
runtime with the SDK instead of the bundled one. If you set either `args` or `resume_args` explicitly, or set the
corresponding `ZETTCODE_CODEX_ARGS`, `ZETTCODE_CODEX_RESUME_ARGS`, `ZETTCODE_CLAUDE_ARGS` or
`ZETTCODE_CLAUDE_RESUME_ARGS`, that agent uses the legacy command path: **direct chats only**, without messaging
tools or group invitations.
Remove the custom templates to switch back to the SDK. A legacy command requires a separately installed CLI.

Templates are split with `shlex`, not run by a shell. They can use `{prompt}`, `{session}` and `{cwd}`.
`{permission}` on its own expands to the trust flags; a template without it runs with no trust flags added.

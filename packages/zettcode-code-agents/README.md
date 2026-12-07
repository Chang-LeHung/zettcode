# zettcode-code-agents

Gateway plugins for **Codex**, **Claude Code** and **Gemini**. By default Codex and Claude Code use their SDKs to
run local vendor runtimes. The vendor owns the conversation; the plugin stores its ID under `~/.zettcode/code-agents/`
(or `$ZETTCODE_CODE_AGENTS_DIR`). The bot's existing `<bot-id>.json` is used for direct chat; it has a separate state
file for each peer and each group.

The web gateway runs these providers as owned bots, not as entries on the legacy external-agent roster. Pictures are
not supported.

## Gemini

Set `GEMINI_API_KEY` or `GOOGLE_API_KEY` in the gateway server's environment. If both are set, `GOOGLE_API_KEY`
wins. Gemini uses Google's `google-genai` Python SDK and defaults to `gemini-3.5-flash-lite`; the bot's model and
system prompt settings can override the defaults. Gemini does not use the workspace, permission, or CLI settings
below and has no access to shell commands, local files, MCP, or other tools.

Gemini replies in the private chat or group where the gateway user sent the prompt. It does not answer messages from
other bots. Prompts, system instructions, and recent context for that chat are sent to the Gemini Developer API.
Each running bot remembers up to eight successful turns per chat and 16 recently used chats, with at most 4,096
characters of each prompt and reply kept for future context. Private and group history are separate. This model
context is in memory only and is lost when the bot stops; it is not restored from the broker's chat transcript.

## Codex and Claude Code settings

These settings are read again when each turn starts.

`~/.zettcode/code-agents/config.json` (or the file `$ZETTCODE_CODE_AGENTS_CONFIG` names). Every key is optional:

```json
{
  "cwd": "~/work",
  "permission": "full",
  "timeout": 900,
  "codex": { "cwd": "~/work/api", "permission": "workspace" },
  "claude": { "bin": "/opt/bin/claude" }
}
```

A key inside `"codex"` or `"claude"` wins over the same key at the top, which wins over the environment variable of the
same setting, which wins over the default. `bin`, `args` and `resume_args` belong to one tool and are set only inside its
section.

| Key | Default | Meaning |
| --- | --- | --- |
| `cwd` | the gateway process's directory | The folder the CLI runs in. It must exist. A relative path is taken from the gateway process's folder, not from this file's. |
| `permission` | `full` | How far the agent is trusted: `full`, `workspace` or `read`. |
| `timeout` | `900` | Seconds one turn may take before it is stopped. |
| `bin`, `args`, `resume_args` | see below | The command, per tool. |

### SDK and legacy CLI

- With neither `args` nor `resume_args` explicitly set (in the file or the environment), the plugin uses the SDK. By
  default the SDK finds its own local runtime; `bin` or `ZETTCODE_*_BIN` alone overrides that runtime without changing
  mode. An explicit executable is checked when probing the plugin. Authentication and default runtime availability
  are checked by the SDK at turn time. For a custom Codex binary, use a current runtime that supports per-tool MCP
  `approval_mode` (verified with Codex CLI 0.172.0). Older runtimes may reject the configuration or leave the tools
  blocked by the SDK's non-interactive approval policy. Omit the override to use the SDK-managed runtime.
- The SDK path supports optional model and system prompt overrides from the embedder. Role instructions are added to
  the vendor's base instructions; Claude uses its Claude Code preset. The SDK path also exposes `list_sessions`,
  `list_groups` and `send_message` over turn-scoped loopback MCP. Direct chat returns the final answer normally; peers
  and groups only get messages sent explicitly through MCP. Peer and group turn failures are logged by the gateway.
- Either explicit command template selects the legacy CLI path, including for resumed turns. It does not inject MCP
  or support SDK overrides. It sends the final output back to the sender, or to the incoming group, as before.

The MCP bearer lets its holder send as that bot for the duration of the turn. It stays out of command arguments:
Codex gets it in its runtime environment and Claude gets it in a temporary config inside a private directory. The
listener and temporary config are cleaned up on normal completion and handled failures; an abrupt gateway exit can
leave the Claude file behind, but not a live listener. This is not a security boundary against same-user processes or
the vendor runtime itself. Do not give untrusted users access to a bot that can run commands or send messages on your
behalf.

If an SDK turn using a saved conversation fails, the plugin does not clear the ID or replay the prompt. Timeouts and
known local startup failures report the failure without suggesting that you move the state file. For other vendor
errors, the direct reply or gateway log includes the exact state path. If the vendor conversation is gone, move that
one state file aside before sending a **new** message; this starts fresh only in that chat. Check for side effects
before resending: a failed or timed-out turn may already have performed work.

### Permission

For legacy roster agents, the plugin defaults to `full`: the agent runs on its own, without anyone to answer a
prompt. The gateway's `--no-full` flag does not change those legacy settings; set `"permission"` to `workspace` or
`read` to narrow them. New gateway-owned vendor bots use their saved permission instead (default `workspace`) and
cannot start or restart with `--no-full`, because their permission modes do not provide the same sandbox guarantees
as ZettCode daemons.

| `permission` | Codex SDK sandbox | Claude SDK permission mode |
| --- | --- | --- |
| `full` | `full_access` | `bypassPermissions` |
| `workspace` | `workspace_write` | `acceptEdits` |
| `read` | `read_only` | `plan` |

Codex denies interactive approval requests. Claude permission modes are not OS sandbox guarantees. For legacy CLI
commands, `{permission}` expands to the corresponding `--permission-mode` for Claude and `--sandbox` (or
`--dangerously-bypass-approvals-and-sandbox` for `full`) for new Codex conversations.

`codex exec resume` takes no `--sandbox` (checked against `codex-cli 0.160.1`: it answers "unexpected argument"), so a
resumed Codex turn is given the same choice as a configuration override, `-c sandbox_mode="workspace-write"` (or
`"read-only"`). That flag is **accepted** by the CLI; that it **limits** a resumed run the way `--sandbox` limits the
first one has not been verified. If you rely on `workspace` or `read` for Codex, send a second message that tries to
write outside the folder and see that it is refused, before you trust it.

A setting that cannot be used (invalid JSON, a folder that does not exist, an unknown level, a command that names
a word it is not given, or `{permission}` written inside another word such as `--sandbox={permission}`) fails that
message with a sentence naming the file and the key, in the agent's reply. Mend the file and send again.

## Commands

The commands are also configurable from the environment, which the `args` and `resume_args` keys override:

| Variable | Default |
| --- | --- |
| `ZETTCODE_CODEX_BIN` | `codex` |
| `ZETTCODE_CODEX_ARGS` | `exec --json --skip-git-repo-check {permission} {prompt}` |
| `ZETTCODE_CODEX_RESUME_ARGS` | `exec resume {session} --json {permission} {prompt}` |
| `ZETTCODE_CLAUDE_BIN` | `claude` |
| `ZETTCODE_CLAUDE_ARGS` | `{permission} -p {prompt} --output-format json --session-id {session}` |
| `ZETTCODE_CLAUDE_RESUME_ARGS` | `{permission} -p {prompt} --output-format json --resume {session}` |
| `ZETTCODE_CODE_AGENTS_CWD` | the gateway process's directory |
| `ZETTCODE_CODE_AGENTS_DIR` | `~/.zettcode/code-agents` |
| `ZETTCODE_CODE_AGENTS_CONFIG` | `config.json` in that directory |
| `ZETTCODE_CODE_AGENTS_QUEUE` | `4` turns waiting (read when the agent starts) |
| `ZETTCODE_CODE_AGENTS_TIMEOUT` | `900` seconds |

Arguments are split with `shlex`, never run by a shell, and receive `{prompt}`, `{session}` and `{cwd}`. The word
`{permission}` on its own stands for the arguments of the chosen level; a command you write without it is run exactly
as written, with no trust arguments added.

The CLIs must be installed and signed in for the user running the gateway.

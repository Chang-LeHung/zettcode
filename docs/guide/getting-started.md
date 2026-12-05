# Getting started

## What you need

- Python 3.10+ on macOS, Linux, or Windows (use Windows Terminal).
- An OpenAI-compatible endpoint, or Anthropic's Messages API, and a token for it.

## Install

::: code-group

```bash [uv]
uv tool install "zettcode[all]"
```

```bash [pip]
pip install "zettcode[all]"
```

:::

Keep the quotes: `fish` and `zsh` read an unquoted `[all]` as a pattern. Plain `zettcode` is the terminal, gateway,
server and SDK. `[all]` adds five [plugins](/guide/plugins), including `/monitor`, `/recap`, vendor models, and
`/ssh` for remote workspaces. It also installs `code-agents` for embedders; the web gateway does not start or restore
[Codex or Claude Code sessions](/guide/code-agents).

## Connect a model

Run `zettcode`, then add a model from inside the window:

```text
/config add --model deepseek-v4-pro --token sk-... --url https://api.deepseek.com --context 1m --name "DeepSeek Pro"
```

This writes one `[[models]]` entry to `~/.zettcode/config.toml` and makes it the active model. Use your provider's
model id and API root; the token is a secret.

To fill in the same fields in the terminal UI, enter `/config` and open the add-model form:

![The model form, with fields for the API model ID, display name, URL, and API key](/screens/config-form.svg)

Prefer a file? The same entry in `~/.zettcode/config.toml`:

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
```

The [configuration reference](/guide/config#models) covers every key, multiple models, and environment variables.

## Start a task

Open ZettCode in the directory you want to work on:

```bash
cd ~/projects/api
zettcode
```

Type what you want and press **Enter**:

> add a limit/offset window to GET /users, and cover it with a test

Be specific about scope and how to verify the result. For a first look at an unfamiliar repository, ask first:

> Explain this project's entry point and how to run its tests. Do not edit files.

When the model wants to run a command, a panel asks before it does. `y` runs it once, `p` remembers that command,
`s` stops asking for read-only commands, `a` stops asking, `Esc` refuses. The agent can edit files without asking, so
review the diff before you keep the work.

Press **Ctrl-D** on an empty prompt to exit. The shell prints the command that reopens the session.

## Use ZettCode in Zed (ACP preview)

After configuring a model, add ZettCode as a [custom agent](https://zed.dev/docs/ai/external-agents) in Zed's settings:

```json
{
  "agent_servers": {
    "ZettCode": {
      "type": "custom",
      "command": "zettcode",
      "args": ["acp"]
    }
  }
}
```

Use the absolute path to `zettcode` if Zed cannot find it. Open a local project and select **ZettCode** in the Agent
Panel. Shell commands that require confirmation show an approval request in the editor. ZettCode's tools use files
on disk, so save unsaved buffers before asking it to work on them.

This preview accepts text and resource links, with one workspace and one active turn per connection. Resource links
are passed to the model as references, not fetched automatically. Threads are stored as local ZettCode sessions,
but Zed cannot reopen threads from earlier connections. A thread runs in one workspace and nothing else: when the
editor sends MCP servers, additional root directories, a system prompt or configuration options for a new thread,
the preview refuses the request and no thread is created. Remove them from the agent's entry in the editor —
ZettCode's own MCP configuration still applies. SSH projects are not covered by this preview.

## Next steps

- [What it can do](/guide/capabilities): the JIT harness, `/code-review`, background agents, groups and the gateway.
- [The interface](/guide/interface): what every row on the screen means.
- [Commands](/guide/commands): every slash command, and the `zettcode` command line.

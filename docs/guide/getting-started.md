# Getting started

Install ZettCode, connect a model, and run your first task in three steps.

## Prerequisites

- **Python 3.10+** on macOS, Linux, or Windows (use Windows Terminal).
- An **OpenAI-compatible** or **Anthropic** API endpoint and key — or an existing local setup for [Claude Code, Codex, or Antigravity CLI](/guide/external-harnesses/).

## 1. Install

::: code-group

```bash [uv (recommended)]
uv tool install "zettcode[all]"
```

```bash [pip]
pip install "zettcode[all]"
```

:::

Keep the quotes around `"zettcode[all]"` so `zsh` and `fish` do not expand `[all]` as a glob.

- `zettcode[all]` installs the core CLI, TUI, Web Gateway, HTTP server, SDK, and six built-in [plugins](/guide/extend/plugins) (`/monitor`, `/recap`, vendor models, `/ssh`, `code-agents`, and git status).
- Plain `zettcode` installs the core runtime without the optional plugins.

## 2. Connect a model {#connect-a-model}

Launch `zettcode` and register a model directly inside the terminal:

```text
/config add --model deepseek-v4-pro --token sk-... --url https://api.deepseek.com --context 1m --name "DeepSeek Pro"
```

This writes a `[[models]]` entry to `~/.zettcode/config.toml` and activates it immediately. Alternatively, run `/config` to fill in the interactive form:

![The model form, with fields for the API model ID, display name, URL, and API key](/screens/config-form.svg)

Or edit `~/.zettcode/config.toml` directly:

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
```

See [Models & providers](/guide/config/models) for multiple models, Anthropic endpoints, and environment-variable secrets.

::: tip Already using Claude Code, Codex, or Antigravity CLI?
You do not need a ZettCode model token to use external harnesses. Run `/model` in ZettCode and select a Claude Code, Codex, or AGY model directly — see [External harnesses](/guide/external-harnesses/).
:::

## 3. Run your first task

Start ZettCode in your project directory:

```bash
cd ~/projects/api
zettcode
```

Describe a concrete task with clear scope and verification:

```text
Add a limit/offset window to GET /users and cover it with a pytest test.
```

Or explore an unfamiliar repository safely before editing:

```text
Explain this project's entry point and how to run its tests. Do not edit files.
```

### Handling approvals & exiting

- **Shell approvals**: When the agent wants to run a shell command, an approval panel asks before executing (`y` allow once, `p` allow this command permanently, `s` auto-allow read-only commands in `safe` mode, `a` allow all, `Esc` deny). See [Approvals & sandbox](/guide/terminal/approvals).
- **File edits**: The native agent writes workspace files directly — review `git diff` or run `/code-review` before committing.
- **Exit**: Press <kbd>Ctrl-D</kbd> from the sidebar, conversation, or right panel (or run `/quit`); a text field in an open page keeps <kbd>Ctrl-D</kbd> for delete-forward. ZettCode prints the exact `zettcode -r <id>` command to resume later.

## Next steps

- [Key workflows](/guide/workflows) — try the JIT harness, `/code-review`, `/bgagent`, `/swarm`, and the Web Gateway.
- [Commands & `@` mentions](/guide/terminal/commands) — full slash-command and CLI reference.
- [External harnesses](/guide/external-harnesses/) — drive Claude Code, Codex, and Antigravity CLI in the same terminal.
- [Desktop, mobile & editors](/guide/multi-agent/clients) — use ZettCode from VS Code, Zed (ACP), desktop, or phone.

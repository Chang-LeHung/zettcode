<p align="center">
  <img src="clients/vscode/media/logo.svg" width="120" alt="ZettCode mascot" />
</p>
<h1 align="center">ZettCode</h1>
<p align="center"><strong>Finish tasks faster with a token-saving JIT harness and agent teams that work in parallel.</strong></p>
<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a><br />
  <a href="https://chang-lehung.github.io/zettcode/guide/getting-started">Get started</a> ·
  <a href="https://chang-lehung.github.io/zettcode/">Documentation</a> ·
  <a href="https://marketplace.visualstudio.com/items?itemName=zettcode.zettcode">VS Code</a> ·
  <a href="https://github.com/Chang-LeHung/zettcode/releases">Releases</a>
</p>

ZettCode is a terminal coding agent that writes its own tools and works with other agents. Its **JIT harness** turns
repeated steps into reusable tools, cutting round trips to the model and keeping intermediate output out of its
context. **Agent teams** combine your interactive session with [background agents](https://chang-lehung.github.io/zettcode/guide/multi-agent/daemons)
(daemons) that can keep running when you close your terminal. Delegate a task to one agent or use a
[group chat](https://chang-lehung.github.io/zettcode/guide/multi-agent/messaging) to coordinate several.

<p align="center">
  <img src="docs/public/terminal.svg" width="1100" alt="A ZettCode session with the Needs you inbox, Bots, and multi-harness workspaces sidebar on the left, the Bot Tasks panel with linked IM channels on the right, and the ultra effort animation in the header" />
</p>
<p align="center"><sub>Example conversation rendered with ZettCode’s terminal widgets, showing Needs you, Bots &amp; multi-harness workspaces (Codex, Claude Code, AGY) on the left, the Bot Tasks panel with connected IM channels on the right, the ultra effort animation looping in the header, and the penguin animating.</sub></p>

## Quick start

### 1. Install and open a project

You need **Python 3.10+** and an API key for an **OpenAI-compatible endpoint** or **Anthropic Messages**.

```bash
uv tool install "zettcode[all]"  # or: pip install "zettcode[all]"
cd ~/projects/api               # replace this with your project directory
zettcode
```

Keep the quotes around `zettcode[all]` so your shell does not treat `[all]` as a pattern. Plain `zettcode` includes the
terminal, gateway, server, and SDK. `[all]` also installs `/monitor`, `/recap`, vendor model presets, the Gemini Gateway
bot, and `/ssh`.

### 2. Connect a model

Type `/config` **inside ZettCode**, not at your shell prompt. Use the model form, or add DeepSeek Pro directly:

```text
/config add --model deepseek-v4-pro --token sk-... --url https://api.deepseek.com --context 1m --name "DeepSeek Pro"
```

Replace `sk-...` with your API key. For a different provider, use its API model ID, base URL, and context limit;
`--name` is just the label shown in ZettCode. The command saves the entry to `~/.zettcode/config.toml` and selects it
immediately.

**Prefer to edit the file?** Create or edit `~/.zettcode/config.toml` (`~` is your home directory) and add one
`[[models]]` block per connection. This example shows an OpenAI-compatible Chat Completions entry and an Anthropic
Messages entry:

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
base_url = "https://api.deepseek.com"
context_window = 1000000
compact_percent = 80

[[models]]
model = "claude-sonnet-4-5"
display_model = "Claude Sonnet 4.5"
anthropic = true
context_window = 200000
```

- With `token` omitted, set the key in the terminal that launches ZettCode. For DeepSeek, use
  `export OPENAI_API_KEY="your-key"` (Bash/Zsh), `set -gx OPENAI_API_KEY "your-key"` (Fish), or
  `$env:OPENAI_API_KEY = "your-key"` (PowerShell). To use the Anthropic entry as well, set `ANTHROPIC_API_KEY` the
  same way. For distinct credentials on endpoints using the same API format, set `token` in each entry. Don't
  commit keys or config files that contain them.
- `context_window` is the model's capacity in tokens. `compact_percent = 80` starts summarizing the conversation at
  about 80% of that capacity; it does not change the provider's limit.
- Restart ZettCode after editing the file. The first entry is selected on startup; run `/model` to switch without
  starting a new conversation.

<p align="center">
  <img src="docs/public/screens/models.svg" width="1000" alt="The ZettCode model picker showing configured native models alongside built-in external harnesses (Claude Code, Codex, AGY)" />
</p>

### 3. Run a task and review the result

Type a task and press **Enter**. For a first pass, try: “Explain where this app starts and how to run its tests. Do not
edit files.” By default, shell commands ask for approval: press `y` to allow once, `p` to remember that command, or
`Esc` to refuse. File edits can happen without a shell approval, so check the diff before keeping the changes. Use
`/resume` to reopen a saved session.

## Customize your setup

**Per-model system prompt.** Here is a complete example entry. If the model is already configured, add only
`system_prompt` inside its existing `[[models]]` block rather than adding the model again:

```toml
[[models]]
model = "gpt-5-mini"
system_prompt = """
Work in {workspace}. Make focused edits and run the relevant tests.
Today is {day}; the selected model is {model}.
"""
```

This replaces the built-in base prompt for that model, not your project's `AGENTS.md` or tool permissions. Leave it
blank or omit it to keep the default. ZettCode expands the placeholders before sending the prompt to the provider;
use `{{day}}` for a literal `{day}` and don't put secrets in the template.

**Separate work and personal models.** Put the work entries in `~/.zettcode/work.toml`, then launch with that file:

```bash
env ZETTCODE_CONFIG="$HOME/.zettcode/work.toml" zettcode  # Bash / Zsh / Fish
```

In PowerShell, set `$env:ZETTCODE_CONFIG = "$HOME/.zettcode/work.toml"` before running `zettcode`. The selected file
replaces `config.toml`; the files are not merged. In PowerShell, run `Remove-Item Env:ZETTCODE_CONFIG` when done.

See the [configuration reference](https://chang-lehung.github.io/zettcode/guide/config/reference) for all model fields,
prompt placeholders, and platform-specific environment commands.

## Build and reuse tools with the JIT harness

Instead of asking the model to search, read, and group the same results on every pass, give it a tool to call again.
The JIT harness is on by default. Inside ZettCode, try:

```text
/harness gen list the TODO comments in this repository, grouped by file
```

The model can write a Python tool, load it, and call it in the same turn. It can call that tool again later without
reading all the intermediate output into the conversation. Open `/harness` to inspect what it built; use **Tab** to
switch between harnesses, tools, and files.

<p align="center">
  <img src="docs/public/screens/harness.svg" width="1000" alt="The harness browser showing saved tool repositories" />
</p>

To start with the harness off, set this in `~/.zettcode/config.toml` and restart:

```toml
[harness]
jit = false
```

`/harness gen` enables it for the current run; `/harness reset` turns it off again without deleting any tools.
At `full` permission, generated tools can run with your access, outside the sandbox. See the
[JIT harness guide](https://chang-lehung.github.io/zettcode/guide/terminal/harness) for how to reuse another session's tools.

## See where the tokens go

Run `/usage` inside ZettCode to review provider-reported token totals for every saved session in the workspace.
**Models** breaks the totals down by model with a share chart, cache hit rate, and decode speed; **Sessions** compares
each conversation; **Calendar** shades a heatmap of active days. Press **Tab** to switch views, `t` to change the time
range, and `Esc` to close.

<p align="center">
  <img src="docs/public/screens/usage.svg" width="1000" alt="ZettCode's /usage page on the Models tab: 5h and weekly account quotas, 4.71B tokens across 7 models, a share chart, and a per-model table" />
</p>
<p align="center"><sub>The <code>/usage</code> page on the Models tab, showing 5h/weekly account quotas alongside a 30-day snapshot of this repository’s own usage ledger (captured 2026-12-20).</sub></p>

See the [context and usage guide](https://chang-lehung.github.io/zettcode/guide/config/context-and-usage#token-usage) for every figure and how it is counted.

## What to try

| Try | What it does |
| --- | --- |
| [`/usage`](https://chang-lehung.github.io/zettcode/guide/config/context-and-usage) | Check project token usage by model, session, or day. |
| [`/code-review`](https://chang-lehung.github.io/zettcode/guide/terminal/code-review) | Ask a separate agent to review uncommitted changes. |
| [`@name`](https://chang-lehung.github.io/zettcode/guide/multi-agent/messaging) | Address another local session, including [Codex, Claude Code, or AGY](https://chang-lehung.github.io/zettcode/guide/external-harnesses/). |

## Delegate to a background agent

A background agent (daemon) is a separate, saved ZettCode session. You can hand it a task while you continue in your
own session. For example, while editing a feature, ask it to map the test coverage without touching the files:

```text
/bgagent Find the tests for the current feature and report any gaps. Do not edit files.
```

1. Run this in ZettCode. Your current agent starts a daemon in the same workspace, hands it the task, and reports
   its name and session ID without waiting for the result.
2. Open `/hub` and switch to **Daemons** with **Tab** to see its status. To follow up, type `@` in the prompt and
   select the daemon's session. The daemon sends its result or blocker back to your session.
3. If you want to start a daemon yourself, run these commands from the project directory in a shell:

   ```bash
   zettcode daemon spawn --name reviewer --title "Test coverage review" --permission safe
   zettcode daemon list
   ```

   `spawn` prints the session ID. Select the daemon from the `@` list in ZettCode, or send it a one-off task from the
   shell with `zettcode daemon prompt <id> "Find gaps in the test coverage"`. Use `zettcode daemon log <id>` to
   inspect its log and `zettcode daemon stop <id>` to stop it without discarding the session.

A daemon has nobody to approve shell commands. `/bgagent` maps `ask` to `safe`, keeps `safe` or `full`, and refuses
under `deny`. A handoff does **not** create a separate Git worktree; use separate worktrees if both agents will edit
in parallel. See the [background-agent guide](https://chang-lehung.github.io/zettcode/guide/multi-agent/daemons) for details.

### Follow the work in the web gateway

To see sessions and groups in the browser, run this from a shell:

```bash
zettcode gateway start
```

Open the address it prints (by default `http://127.0.0.1:8765`). In **Chats**, open a session or create a group to
message several agents. Use **Graph** to see messages travel between sessions and groups or replay earlier traffic.
The gateway is local-only by default; see the [gateway guide](https://chang-lehung.github.io/zettcode/guide/multi-agent/gateway#signing-in-and-who-may-use-it)
before opening it to another machine. Run `zettcode gateway stop` to shut it down.

<p align="center">
  <img src="docs/public/demo/group.gif" width="800" alt="A ZettCode group chat with a reply from a background agent" />
</p>

**From a group chat to the full picture.** In **Chats**, you can follow the task and read the agent’s reply in one thread. Switch to **Graph** to see how messages move across the whole team.

<p align="center">
  <img src="docs/public/demo/graph.gif" width="720" alt="The gateway Graph showing messages traveling between sessions and groups" />
</p>
<p align="center"><sub>Gateway Graph: each node is a session, each outline encloses a group, and moving markers show who is sending messages to whom.</sub></p>

## Integrate or contribute

- [Python SDK](https://chang-lehung.github.io/zettcode/sdk/), [HTTP API](https://chang-lehung.github.io/zettcode/server/), and [TypeScript client](https://chang-lehung.github.io/zettcode/typescript/)
- [Desktop, mobile & editors](https://chang-lehung.github.io/zettcode/guide/multi-agent/clients)
- For contributors: [`AGENTS.md`](AGENTS.md) and [architecture notes](docs/internal/). Run `uv sync` to set up the workspace, `make check` for checks relevant to your changes, or `make docs` to preview the guide.

MIT · [License](LICENSE)

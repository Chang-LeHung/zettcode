<p align="center">
  <img src="clients/vscode/media/logo.svg" width="120" alt="ZettCode mascot" />
</p>
<h1 align="center">ZettCode</h1>
<p align="center"><strong>Finish tasks faster. Use fewer tokens.</strong></p>
<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a><br />
  <a href="https://chang-lehung.github.io/zettcode/guide/getting-started">Get started</a> ·
  <a href="https://chang-lehung.github.io/zettcode/">Documentation</a> ·
  <a href="https://marketplace.visualstudio.com/items?itemName=zettcode.zettcode">VS Code</a> ·
  <a href="https://github.com/Chang-LeHung/zettcode/releases">Releases</a>
</p>

ZettCode is a terminal coding agent that can write and reuse its own tools. Its **JIT harness** bundles repeated steps
into one tool call and returns just the result the model needs, so intermediate output stays out of the conversation.
At `full` permission, generated tools run with your access, outside the sandbox.

<p align="center">
  <img src="docs/public/terminal.svg" width="1000" alt="A ZettCode session showing file reads, an edit, and a passing test" />
</p>
<p align="center"><sub>Example conversation rendered with ZettCode’s terminal widgets.</sub></p>

## Quick start

You need **Python 3.10+** and an **OpenAI-compatible** or **Anthropic Messages** API token.

```bash
uv tool install "zettcode[all]"  # or pip install "zettcode[all]"
cd ~/projects/api
zettcode
```

Use `/config` to connect a model. For example, with DeepSeek:

```text
/config add --model deepseek-v4-pro --token sk-... --url https://api.deepseek.com --context 1m --name "DeepSeek Pro"
```

Then type a task and press **Enter**. By default, shell commands prompt for approval. Use `/resume` to pick up a
saved session. See [Getting started](https://chang-lehung.github.io/zettcode/guide/getting-started) for setup and
[Configuration](https://chang-lehung.github.io/zettcode/guide/config) for `config.toml` and model options.

## What to try

| Try | What it does |
| --- | --- |
| [`/harness`](https://chang-lehung.github.io/zettcode/guide/harness) | Browse the tools and notes your sessions have built. Use `/harness gen` to ask for a new tool. |
| [`/usage`](https://chang-lehung.github.io/zettcode/guide/usage) | Check project token usage by model, session, or day. |
| [`/code-review`](https://chang-lehung.github.io/zettcode/guide/code-review) | Ask a separate agent to review uncommitted changes. |
| [`/bgagent`](https://chang-lehung.github.io/zettcode/guide/daemons) | Hand off a task to a background agent. |
| [`@name`](https://chang-lehung.github.io/zettcode/guide/messaging) | Address another local session, including [Codex or Claude Code](https://chang-lehung.github.io/zettcode/guide/code-agents). |
| [`zettcode gateway start`](https://chang-lehung.github.io/zettcode/guide/gateway) | Open a web interface for sessions, daemons, and group chats. |

<p align="center">
  <img src="docs/public/demo/group.gif" width="800" alt="A ZettCode group chat with a reply from a background agent" />
</p>

## Integrate or contribute

- [Python SDK](https://chang-lehung.github.io/zettcode/sdk/), [HTTP API](https://chang-lehung.github.io/zettcode/server/), and [TypeScript client](https://chang-lehung.github.io/zettcode/typescript/)
- [Desktop and mobile apps](https://chang-lehung.github.io/zettcode/guide/app)
- For contributors: [`AGENTS.md`](AGENTS.md) and [architecture notes](docs/internal/). Run `uv sync` to set up the workspace, `make check` for checks relevant to your changes, or `make docs` to preview the guide.

MIT · [License](LICENSE)

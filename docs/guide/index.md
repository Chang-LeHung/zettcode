<script setup>
const startCards = [
  {
    title: "Getting started",
    description: "Install ZettCode, connect a model, and run your first coding task in under five minutes.",
    link: "/guide/getting-started",
    badge: "Start",
  },
  {
    title: "Key workflows",
    description: "Hands-on recipes for the JIT harness, /code-review loops, /bgagent, /swarm, and the Web Gateway.",
    link: "/guide/workflows",
  },
];

const topicCards = [
  {
    title: "Terminal & workflows",
    description: "Slash commands, @ mentions, session rewind & export, shell approvals, sandbox rules, and JIT tools.",
    link: "/guide/terminal/commands",
  },
  {
    title: "External harnesses",
    description: "Run Claude Code, Codex, and Antigravity CLI from one terminal or as managed background daemons.",
    link: "/guide/external-harnesses/",
    badge: "Claude · Codex · AGY",
  },
  {
    title: "Multi-agent & remote",
    description: "Delegate with /bgagent, coordinate /swarm groups, inspect live traffic in Graph, and use desktop/mobile apps.",
    link: "/guide/multi-agent/daemons",
  },
  {
    title: "Configuration & models",
    description: "Multi-provider setup, reasoning effort, context compaction, AGENTS.md rules, themes, and config.toml reference.",
    link: "/guide/config/",
  },
  {
    title: "Extend & plugins",
    description: "Connect Skills & MCP servers, install built-in plugins, or build your own plugin with the Python API.",
    link: "/guide/extend/plugins",
  },
  {
    title: "SDK, Server & clients",
    description: "Embed ZettCode via the Python SDK, HTTP server, TypeScript client, VS Code extension, or Zed ACP.",
    link: "/sdk/",
  },
];
</script>

# User guide

ZettCode is a terminal coding agent and multi-agent workbench. Use this guide to install it, drive native or external harnesses, coordinate background agents, and customize every layer.

<DocCards :items="startCards" :columns="2" />

## Browse by topic

<DocCards :items="topicCards" :columns="2" />

## Quick lookup

| If you want to… | Go to |
| --- | --- |
| Look up a slash command or CLI flag | [Commands & `@` mentions](/guide/terminal/commands) |
| Control shell permissions and `safe` sandbox | [Approvals & sandbox](/guide/terminal/approvals) |
| Switch to Claude Code, Codex, or Antigravity CLI | [Foreground sessions](/guide/external-harnesses/foreground) |
| Run a read-only diff review before committing | [Code review](/guide/terminal/code-review) |
| Manage context size or inspect token spend | [Context & token usage](/guide/config/context-and-usage) |
| Embed ZettCode in Python or HTTP services | [Python SDK](/sdk/) · [HTTP server](/server/) |
| Troubleshoot an install, model, or terminal issue | [FAQ & troubleshooting](/guide/faq) |

When [reporting a bug](https://github.com/Chang-LeHung/zettcode/issues), include your OS, terminal, `zettcode --version`, and reproduction steps.

# Skills and MCP

Extend ZettCode without writing Python in two ways: a **skill** supplies reusable instructions, and an **MCP server** supplies external tools. Both are enabled by default and load nothing until you add files.

## Skills

A skill is a directory containing a `SKILL.md` file with `name` and `description` in YAML front matter and instructions in the body:

```md
---
name: code-review
description: Review a diff with the team checklist
---

Read the diff twice. Check error handling first, then naming, then tests.
Report findings as a list, most serious first.
```

Only `name` and `description` enter the prompt initially. The model loads the body only when a task matches, keeping large skill collections out of the context window.

### Using a skill

Reference a skill explicitly in a prompt with `@`:

> Review @code-review the change I just made

The stored message keeps `@code-review` rather than expanding the full instructions into history. Without `@`, the model sees every skill's name and description and loads the body automatically when relevant.

Place project skills at `<workspace>/.zettcode/skills/<name>/SKILL.md` — no extra configuration is required. A skill provides instructions only; it can direct the model to use existing tools, but adds no tools of its own.

If a skill does not appear in the `@` menu, verify the directory path, the `name` field in front matter, and that `[skills] enabled` is not `false`.

## Discovery and scope {#where-they-live}

| Location | Contents |
| --- | --- |
| `[skills] roots` | Extra directories, searched first (`roots = ["~/team-skills"]`) |
| `<workspace>/.zettcode/skills/`, `<workspace>/.agents/skills/` | Project skills, checked in with the repository |
| `~/.zettcode/skills/`, `~/.agents/skills/` | Personal skills, active in every project |
| `mcp.json` in `~/.zettcode/`, `~/.agents/`, `<workspace>/.zettcode/`, `<workspace>/.agents/` | MCP server definitions |

Earlier locations win name collisions, so project definitions override personal ones inside that workspace. Control which side is read with `scope`:

| `scope` | Skills | MCP servers |
| --- | --- | --- |
| `"both"` (default) | Project first, then personal | Merged; project wins collisions |
| `"workspace"` | Project only | `<workspace>/.zettcode/mcp.json` only |
| `"global"` | Personal only | `~/.zettcode/mcp.json`, plus `~/.agents/mcp.json` unless `[mcp] config` names a file |

```toml
[skills]
scope = "global"      # ignore project skills

[mcp]
scope = "global"      # never start project MCP servers
```

::: warning Repository files load by default
Skills are instructions the model follows, and MCP entries are commands ZettCode executes. Opening a repository with `.zettcode/mcp.json` starts the servers it defines. Review these files before trusting a repository, and set `scope = "global"` for untrusted repositories.
:::

## MCP servers

ZettCode reads server definitions from `~/.zettcode/mcp.json` (or the file named by `[mcp] config`) and registers each tool as `<server>__<tool>` alongside built-in tools.

### Local server (stdio)

```json
{
  "servers": {
    "browser": {
      "command": "npx",
      "args": ["-y", "chrome-devtools-mcp@latest"]
    }
  }
}
```

### Remote server (Streamable HTTP)

```json
{
  "servers": {
    "docs": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:9000/mcp"
    }
  }
}
```

| Key | Meaning |
| --- | --- |
| `command` | Executable for a local server; must be on `PATH`. |
| `args`, `env`, `cwd` | Arguments, environment variables, and working directory for a local server. |
| `url`, `headers` | Endpoint and HTTP headers for a remote server (`"type": "streamable-http"`). |

`mcpServers` is accepted as an alias for `servers`. MCP servers are external programs, not bundled with ZettCode, and their first launch may download packages. Set `[mcp] enabled = false` to disable MCP entirely.

::: warning MCP servers run outside shell approvals
An MCP server runs as its own process, and its tools are not gated by shell approval prompts. Keep secrets out of version control by referencing `${env:VAR}` in `env` or `headers` (escape a literal with `$${env:VAR}`), and pin package versions instead of using `@latest`.
:::

## Verifying tools

Restart ZettCode after editing `mcp.json`, then ask the model to use the new tools by capability — for example:

> Use the browser tools to open `http://localhost:3000` and check for console errors.

## Troubleshooting

| Symptom | Behavior |
| --- | --- |
| Server is down or slow to start | Skipped for that request; one line notes the skip and the model is informed its tools are unavailable. |
| Tool fails or server crashes mid-call | Returned as a failed tool result with the server's message; unresponsive calls time out after five minutes. |
| Malformed entry in `mcp.json` | That entry is ignored and named; remaining servers load normally. |
| Invalid JSON in `mcp.json` | MCP is disabled for the run with an explanation. Fix the file and restart. |

While ZettCode owns the terminal, stdio server banners are written to `~/.zettcode/log/tui.log`. Check that log if a local server appears unresponsive.

## Next steps

- [Plugins](/guide/extend/plugins): install and configure Python plugins.
- [Configuration reference](/guide/config/reference): all `[skills]` and `[mcp]` keys.
- [Approvals](/guide/terminal/approvals): how shell permissions work alongside external tools.

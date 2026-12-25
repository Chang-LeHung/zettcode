# Plugins

A plugin is a Python package (or single `.py` file) that extends ZettCode with commands, tools, screen rows, model providers, themes, pets, or background triggers. Installing a plugin enables it automatically — no registry edits required.

## Installing plugins

```sh
zettcode plugin install owner/repo                 # GitHub repository (optional tag, branch, or commit)
zettcode plugin install /path/to/greeter           # local project, wheel, or sdist
zettcode plugin install ./greeter.py               # single Python file
```

- **Packages** install into the Python environment running `zettcode`; their commands appear after a restart. Equivalent manual installs are `uv tool install --force --with /path/to/greeter zettcode` or `pip install /path/to/greeter` in ZettCode's environment.
- **Single `.py` files** are copied into `~/.zettcode/plugins`, where every startup loads all `Plugin` subclasses they define. Keep a single-file plugin to one module with no relative imports; pass `--force` to overwrite an existing file whose contents differ.

Inspect or remove installed plugins from the CLI:

```sh
zettcode plugin list            # show origin, location, and switch state
zettcode plugin list --json     # machine-readable output
zettcode plugin uninstall <name>
```

`uninstall` refuses packages that `zettcode` itself depends on; use `disable` to turn off one of their plugins instead.

::: warning Install only trusted plugins
Plugins execute arbitrary Python inside the ZettCode process with full access to model requests and your files. They are not sandboxed — read the source before installing.
:::

## First-party plugins

Install all six official plugins with `zettcode[all]`, or install individual extras:

| Package | Adds | Extra |
| --- | --- | --- |
| `zettcode-models` | Current official model for each vendor key in the environment (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `ZAI_API_KEY`) | `zettcode[models]` |
| `zettcode-recap` | `/recap`: brief summary of the current session when you return | `zettcode[recap]` |
| `zettcode-monitor` | `/monitor`: record every model call and answer, export as unredacted HTML | `zettcode[monitor]` |
| `zettcode-code-agents` | Gemini backend for [Gateway](/guide/multi-agent/gateway) bots (text only; Codex, Claude Code, and AGY are built-in [external harnesses](/guide/external-harnesses/)) | `zettcode[code-agents]` |
| `zettcode-ssh` | Terminal `/ssh` panel: connect to an SSH host by key/agent or password and edit remote files over one persistent connection | `zettcode[ssh]` |
| `zettcode-git-status` | Header or status line: the current git branch and uncommitted added/removed line counts | `zettcode[git-status]` |

### `/monitor`

`/monitor` opens a panel with two session switches — record model calls, and include image data — plus an **Export** row that writes recorded calls to an unredacted HTML file in the workspace.

![The /monitor panel: a switch for recording, a switch for keeping images, and the row that writes the report](/screens/monitor.svg)

Use `←` / `→` to toggle switches, `Enter` to apply and close (on **Export**, writes the file first), and `Esc` to discard changes. Exporting with no recorded calls keeps the panel open and explains why.

### `/ssh`

The `/ssh` panel lists literal host aliases from `~/.ssh/config`, accepts manual host entry, and requires full permission. Passwords are prompted in the panel and held in memory only — never saved to disk or inherited by spawned daemons. The remote host requires Python 3.10+ and needs no remote ZettCode installation.

### Git branch and changes

`zettcode-git-status` draws the current branch and the workspace's uncommitted added/removed line counts — tracked
changes against `HEAD`, plus lines of untracked non-ignored text files (stopping after 2000 files or 4 MiB read;
binaries are skipped) — styled with the theme's addition and deletion colours. It sits in the header's left side by
default; set its placement in `config.toml`:

```toml
[plugins.git-status]
position = "header"      # "header" or "status"
side = "left"            # "left" or "right"
branch_width = 20        # columns before a long branch is shortened with an ellipsis
icon = ""               # Nerd Font git-branch mark; "⑂" works without one, "" hides it
refresh_seconds = 2.0    # how long one git reading is reused
timeout_seconds = 1.5    # one shared deadline for the reading, also bounding a paint's stall
show_diff = true         # false shows the branch alone
```

The reading refreshes when a turn ends or the terminal regains focus. It runs synchronously on paint under its single
`timeout_seconds` deadline, so a slow repository can delay a frame by at most that long; set `timeout_seconds` lower
if that matters. Outside a git repository the segment is left out; on a detached `HEAD` the short commit hash stands
in for the branch.

## Enabling and disabling plugins

Open the `/plugins` panel in the terminal to inspect and toggle plugins:

- `←` / `→` (or clicking a switch) toggles a plugin.
- `Enter` saves changes; `Esc` cancels.
- Typing filters the list by plugin name, distribution name, or description (for example `search` or `html`). Row numbers stay fixed while filtering; `Backspace` deletes a character and `Esc` clears the filter before closing the panel.

![The /plugins page: each plugin numbered, the ones a reader can switch first and the fixed ones after them, each row with its switch, the key or distribution the switch writes, and what the plugin adds](/screens/plugins.svg)

Switchable plugins appear first. Required plugins and plugins controlled by other configuration appear below with `fixed` (or `failed` if loading failed) and a reason line beneath the list. Each row shows where its switch is stored: a config key such as `rows.enabled` for built-in plugins, or `[plugins] disable` for installed ones.

You can also toggle plugins by origin from the CLI or composer:

```sh
zettcode plugin enable <name>
zettcode plugin disable <name>
```

Or in the composer: `/plugins disable <name>`. All switch changes take effect on the **next start**.

### Configuration switches

```toml
[plugins]
enabled = true          # false disables every plugin except required core plugins
disable = ["recap"]     # origins omitted on next start
enable = ["quiet"]      # origins that default to off
```

`disable` and `enable` match the plugin's **origin** (its entry-point name, which may differ from the distribution name and from `Plugin.name`).

- Plugins that own a dedicated config key (`[mcp] enabled`, `[skills] enabled`) are toggled via that key in `/plugins`; `[plugins] disable` or `enabled = false` still overrides them, and re-enabling clears the override.
- About twenty core plugins (coding tools, shell permissions, session log, usage, context, compaction, and terminal shell rows, turn line, presenters, and commands) are required and cannot be disabled via `[plugins]` (two of them, `subagents` and `self-compaction`, still expose their own settings).
- Terminal-only plugins publish under the `zettcode.tui` entry-point group, which headless scripts and the server skip. Use `zettcode.tui` only if your plugin imports terminal modules.

## Plugin settings in `config.toml`

Configure a plugin under `[plugins.<name>]`, where `<name>` is `Plugin.name` (not its origin):

```toml
[plugins.recap]
after_seconds = 240
```

Plugins declare their keys and defaults during activation. Wrong types fail activation with a message naming the table and key. You do not need a `[plugins]` header for `[plugins.<name>]` tables to work; `/plugins` appends `[plugins]` below your tables without modifying them.

## What plugins can add

- **Model providers**: surface models from a custom host in `/model` using an environment token, without editing `config.toml`. See [Offering models at a provider](/guide/extend/plugin-guides#providers).
- **Official environment models**: `zettcode[models]` registers one official model per vendor key found in your environment and selects it automatically when no model is configured. See [Official models from your environment](/guide/extend/plugin-guides#official-models).
- **Themes and pets**: register palettes for `/theme` and pixel pets for `/pet`. See [Themes](/guide/extend/plugin-guides#themes) and [Pets](/guide/extend/plugin-guides#pets).
- **Commands, rows, tools, and triggers**: add portable `/commands`, terminal panels, transcript presenters, request tools, and background triggers. Start with [Writing a command](/guide/extend/plugin-guides#writing-a-command).

## Troubleshooting {#when-something-goes-wrong}

When a plugin fails to import or activate, ZettCode reports `plugin: …` and continues running. Name collisions are the most common cause: a command owned by the shell is silently ignored, while a command owned by another plugin fails the later plugin. Check `/plugins` and `zettcode plugin list` for status, and see [Troubleshooting](/guide/extend/plugin-quickstart#when-something-goes-wrong) for the complete failure table.

## Next steps

- [Plugin quickstart](/guide/extend/plugin-quickstart): write, test, and install your first plugin in 10 minutes.
- [Plugin guides](/guide/extend/plugin-guides): feature-by-feature examples for commands, providers, tools, triggers, and harnesses.
- [Plugin API reference](/guide/extend/plugin-reference): classes, hook groups, context methods, and contracts.
- [Skills and MCP](/guide/extend/skills-and-mcp): add instructions and tools without writing Python.
- [Commands](/guide/terminal/commands): built-in commands that plugins cannot shadow.

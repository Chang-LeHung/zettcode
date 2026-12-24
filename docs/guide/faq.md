# FAQ & troubleshooting

Quick answers to common installation, connection, and terminal issues.

## Installation fails or `zettcode` is not found

- **Shell glob error**: Quote the extras — `uv tool install "zettcode[all]"` — because `zsh` and `fish` expand an unquoted `[all]`.
- **`command not found: zettcode`**: Add the tool bin directory printed by `uv tool install` to your `PATH`.
- **`ModuleNotFoundError` after upgrading from 0.3**: Reinstall once cleanly with `pip install --force-reinstall "zettcode[all]"`.

See [Getting started](/guide/getting-started).

## Starts with `no model` or the first request fails

- `No models configured` means `~/.zettcode/config.toml` has no `[[models]]` entry. Run `/config` in the terminal to add one.
- Connection failures are usually a wrong `base_url`: use the API root (for example `https://api.deepseek.com`, or an endpoint ending in `/v1`), not the web chat URL.

Run `zettcode doctor` to test connectivity — see [Setup & diagnostics](/guide/config/).

## Context usage (`ctx`) is high

Open `/context` to see which source dominates the request (usually `Tool output`). Read line ranges instead of whole files, disable unused MCP servers/skills, or run `/compact` to summarize earlier turns immediately without clearing the screen. See [Context & token usage](/guide/config/context-and-usage).

## Stopped a request by mistake

<kbd>Esc</kbd> or <kbd>Ctrl-C</kbd> stops an active turn while keeping completed work. Run `/continue` to pick up from where it stopped (this also works after an error or output-token limit). See [Commands & `@` mentions](/guide/terminal/commands).

## Lost a session

Every session appends live to `~/.zettcode/sessions/<workspace-key>/<session-id>/data.jsonl`. Run `/resume` inside the workspace to browse newest-first, or pass `-w <dir>` with `zettcode -r <id>` from another directory. See [Sessions & rewind](/guide/terminal/sessions).

## Windows caveats

- Use **Windows Terminal** rather than the legacy console so key events decode properly.
- `safe` mode does not OS-sandbox on Windows (it only auto-allows recognized read-only commands); keep `ask` mode for explicit review.
- Image paste from clipboard is unavailable on Windows; pass a file path instead.

See [Approvals & sandbox](/guide/terminal/approvals).

## Auto-update prompt

On startup, ZettCode checks PyPI in the background and offers **Upgrade now**, **Skip this version**, or **Not now**. Restart after upgrading to load the new code. Disable the check with `[update] enabled = false`, or run `zettcode update` manually.

## Quick fixes

| Symptom | Fix |
| --- | --- |
| Wrong colors | Run `/theme dark` or `/theme light`; persist via `[ui] theme` in `config.toml`. See [Themes, status line & pets](/guide/config/themes-and-ui). |
| Garbled terminal screen | Press <kbd>Ctrl-L</kbd> to force a full repaint. |
| Mouse copy not working | ZettCode copies on drag release; hold <kbd>Shift</kbd> or <kbd>Option</kbd> for native terminal selection. Over SSH, see [Shortcuts & power tips](/guide/terminal/shortcuts). |
| Skill, MCP server, or plugin silent | Failures are reported without crashing the session. Check `~/.zettcode/log/tui.log` or import the plugin in a plain Python shell. |
| Still shows old version after upgrade | Check `which zettcode` and `zettcode --version` for an editable checkout or `PYTHONPATH` shadow. |
| How to exit | Run `/quit` or press <kbd>Ctrl-D</kbd> from the sidebar, conversation, or right panel; a page's focused text field keeps <kbd>Ctrl-D</kbd> for delete-forward (`Ctrl-C` interrupts a turn, not the app). |
| Collecting logs for a bug report | Attach `~/.zettcode/log/tui.log` and `~/.zettcode/log/terminal.jsonl` (set `ZETTCODE_LOG_LEVEL=debug` for detailed traces; review before sharing). |

# The JIT Harness

With the JIT harness enabled (on by default), the model can write task-specific Python tools into a per-session repository, load them with `repo_load`, and call them in the same turn — turning repeated multi-step work into single tool calls.

![The /harness page: one repository per session — loader-tools, pager-tools, parser-tools — with the current session marked, and Tools and Files tabs beside it](/screens/harness.svg)

## How it works

1. The model writes tools into a workspace-scoped directory: `~/.zettcode/harness/<project>-<hash>/<session-id>/`. The hash derives from the project's full path, so two checkouts named `app` stay isolated and reserved Windows names (such as `CON`) remain valid.
2. It calls `repo_load`, which imports the package in a child process so crashes or hangs cannot take down your session.
3. It invokes the loaded tools like any built-in tool.

Each session reuses a single repository. Because harness directories live outside `~/.zettcode/sessions/`, clearing sessions does not delete harnesses. Tools from another workspace are never loaded automatically unless you explicitly borrow them.

## Enabling and generating tools

| Method | Effect |
| --- | --- |
| `[harness] jit = false` in `config.toml` | Disable the harness by default on startup. |
| `/plugins` | Toggle the harness for the next start. |
| `/harness gen [description]` | Enable the harness for this run and ask the model to build tools for this workspace. |
| `/harness reset` | Disable the harness for this run without deleting files. |

```text
/harness gen list the TODO comments in this repository, grouped by file
```

`/harness gen` passes your description verbatim as the requirement and instructs the model to write only inside the harness directory (an instruction, not a sandbox). It is refused while a request is running.

## Browsing and borrowing harnesses {#the-page}

`/harness` opens a read-only browser of every non-empty harness repository on the machine:

- Press `Tab` to switch between **Harnesses**, **Tools**, and **Files**.
- Press `Enter` on another session's harness to **borrow** it into the current conversation (marked `in use`). Press `Enter` on your own session's row to return it.
- You can browse while a reply is running, but borrowing and returning require the shell to be idle.

While borrowed, `/harness gen` writes into the borrowed folder. The borrow persists across `/resume` via a marker file under `~/.zettcode/harness/.borrowed/` (delete it to forget the borrow). `/harness reset` disables the harness without ending the borrow. Switching or disabling an active harness changes the tool list, which may miss the provider's prompt cache on the next turn.

## Execution and sandboxing

| Shell level | Where harness code runs |
| --- | --- |
| `full` | With your account's full access. |
| `safe`, `ask` | Inside the [`safe` sandbox](/guide/terminal/approvals#the-safe-sandbox). |
| `deny` | Inside the `safe` sandbox (harness tools are not shell commands). |

Sandboxing applies only on systems with a working OS sandbox (`sandbox-exec` on macOS, `bwrap` on Linux). Without one, generated tools run with your account's access even at `deny` (ZettCode warns once per session). Disable the harness rather than relying on `/permission` to prevent tool execution.

## Writing custom harnesses

A harness repository contains `__init__.py` and a `MANIFEST` file at its root. `profile_tools` reports per-tool call counts, success rates, latency, payload sizes, and recent errors from session history (`calls=0` defaults to since last compaction, `calls>0` counts the last N calls, `calls=-1` scans full history).

To write your own harness:

1. In a session with its own harness, ask ZettCode to call `repo_create` with the name `project_tools` and note the returned path.
2. Edit `MANIFEST` in that directory:

```toml
name = "project_tools"
version = "0.1.0"
description = "Helpers for working in this project."
tools = ["project_checklist"]
```

3. Keep `__init__.py` and add `checks.py`:

```python
from zett_agent.tools.base import tool


@tool
def project_checklist() -> list[str]:
    """Return the checks to run before handing off a change.

    Guidelines:
        - Use before reporting a project change as complete.
    """
    return ["Review the diff", "Run the relevant tests", "Report any checks that did not run"]
```

4. Ask ZettCode to call `repo_load`, verify `project_checklist` is listed, and invoke it. Re-run `repo_load` after any edits.

### Disabling tools with `BAN_TOOLS`

Create a `BAN_TOOLS` file beside `MANIFEST` with one exact tool name per line:

```text
bash
browser__click
```

ZettCode reads `BAN_TOOLS` at the start of each turn and strips matching tools — built-in tools, MCP tools (`<server>__<tool>`), and JIT management tools — from the model's tool list. This is a tool filter, not a sandbox, and does not alter past messages. If `BAN_TOOLS` is unreadable or invalid, ZettCode warns and falls back to the last valid in-memory list (or none).

The loader rejects repositories that declare or define a banned name. To replace a built-in tool, ban it and name your replacement differently (built-in and management names stay reserved).

### Setting a custom default

Save your working harness to the library and activate it as the default harness repository (built-in tools remain unaffected):

```text
/harness save project-tools
/harness use project-tools
```

Switch back to per-session harnesses with `/harness use --none`.

## Harness library

The library stores named harnesses globally across all workspaces.

**CLI (`zettcode harness`)** — manages library repositories without starting a session:

```bash
zettcode harness add acme/todos                 # fetch from GitHub, preview, confirm
zettcode harness add acme/todos@v2 --as todos-v2
zettcode harness list                           # name, version, tools, source, commit, state
zettcode harness show todos
zettcode harness update todos                   # fetch upstream, preview diff, confirm
zettcode harness fork todos my-todos            # detached local copy for editing
zettcode harness remove my-todos
```

**In-session (`/harness`)** — binds a library harness to your sessions:

```text
/harness use todos          # use this library harness for all sessions until changed
/harness use --none         # return to per-session harnesses
/harness save notes         # save the current session's harness into the library
/harness fork todos mine    # copy a library harness for local editing
```

- `add` requires `git` and accepts `owner/repo`, `owner/repo@ref`, or `https://github.com/owner/repo`. The repo root must contain `__init__.py` and `MANIFEST`. Nothing is imported during validation; installs pin to the previewed commit and never auto-update.
- `update` refuses to overwrite local edits (`changed`), incomplete installs (`repository missing`), or modified `SOURCE.json` (`record damaged`) unless you `fork` or pass `--force`. Already-running sessions keep their loaded modules until the next session.
- `remove` refuses to delete the harness currently in use — run `/harness use --none` first.
- `save` cannot run while already using a library harness — use `fork` instead.

## Limits

- At `/permission full`, harness code runs with full account access (no sandbox).
- `/harness reset` stops subsequent turns from loading tools; it does not delete files.
- A session locked by another ZettCode process ignores `/harness gen`.

See [Configuration reference](/guide/config/reference) for `harness.jit` and [Commands](/guide/terminal/commands) for `/harness` limits.

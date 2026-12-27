# Sessions

Every ZettCode conversation is persisted as an append-only event tree as events arrive. Normal exit preserves the session on disk.

## Resuming sessions

When you exit ZettCode, it prints a ready-to-paste resume command:

```text
resume this session: zettcode resume 01a10b75 --workspace ~/projects/api
```

| Context | Command |
| --- | --- |
| Interactive picker inside ZettCode | `/resume` |
| Direct resume inside ZettCode | `/resume 01a10b75` |
| From a shell | `zettcode -r 01a10b75 -w ~/projects/api` |

Running `zettcode` with no flags always starts a new session. Sessions are scoped per workspace path, so two checkouts of the same repository maintain separate session lists.

![The /resume panel: a search box over five sessions, each row showing how long ago it was updated, its entries, input and output tokens, the share served from cache, and its short id](/screens/sessions.svg)

In `/resume`, sessions are ordered newest first with token totals and `Cached` share (missing totals render as dashes rather than zeros). Type to filter by title or id, press `Enter` to open the highlighted session, or press `Esc` once to clear the filter and again to close the panel.

Resuming restores the session's last model and reasoning effort. See [Models](/guide/config/models) for fallback behavior when a saved model or effort is unavailable.

- `/new` starts a fresh session and leaves the current one on disk.
- `/clear` clears the visible transcript while continuing the same session and context.

## Naming sessions

After the first reply, ZettCode generates a short title automatically. Use `/title <name>` to set your own title (automatic naming never overwrites a manual title), or `/title` with no arguments to display the current title. Untitled sessions appear as `New session`.

In a Bot conversation, you can also ask the Bot naturally to name or rename its own conversation (for example, *"call this conversation 'Payment retry investigation'"*). The Bot uses `bot_set_title`, which updates the Bot's own conversation title with the same manual-title precedence as `/title` — separate from worktree task titles shown in the Bot Tasks panel.

## Forking and rewinding

- **`/fork`** creates a new session carrying the active context (the latest compaction summary and subsequent messages) and switches to it. The original session is untouched. The fork inherits the title with `(fork)` appended, and the transcript prints both session IDs and resume commands.
- **`/rewind`** moves back to an earlier user prompt within the **same** session ID and loads its text into the composer for editing, while keeping all previous branches and compacted history on disk. See [Rewinding a conversation](/guide/terminal/commands#rewind).

## Exporting to HTML {#exporting}

Write the full session — turns, tool calls, timings, compaction summaries, and active context — to a self-contained HTML file with inlined styles and scripts:

```text
/export report.html
```

Without a path, the file is written to `<workspace>/zettcode-<session-id>.html`. Relative paths resolve against the workspace.

The exported page shows a turn sidebar on the left, per-turn events on the right, and the current context as the final entry. `/btw` side questions are omitted. HTML exports are read-only snapshots and cannot be re-imported; to back up resumable sessions, copy the workspace directory under `~/.zettcode/sessions/`.

::: warning
Exports may contain source code, prompts, file paths, and sensitive tool output. Review the file before sharing it.
:::

## Session locking

Only one ZettCode process can write to a session at a time. Opening a session acquires an OS file lock on `session.lock`, which is released automatically when the process exits (no stale locks to clean up).

If you open a session held by another process, it opens in **read-only** mode with a padlock replacing the composer:

- Slash commands work, but mutating actions (messages, `/btw`, `/title`, `/compact`) are refused and the session is hidden from [`@` messaging](/guide/multi-agent/messaging).
- Use `/new` to start a fresh session or `/fork` to branch off into a writable copy.
- ZettCode retries the lock every few seconds and reloads automatically once released; press `Enter` on the padlock to retry immediately.

## Storage layout

Sessions live under `~/.zettcode/sessions/`, grouped by workspace key:

| Path | Contents |
| --- | --- |
| `<workspace key>/` | Resolved workspace path with `/` replaced by `-` (for example, `-Users-me-projects-api`). |
| `<id>/data.jsonl` | Append-only conversation tree. Each record references its parent; compaction appends a summary without deleting history. |
| `<id>/metadata.json` | Title, timestamps, and model. Updated on start, rename, and model switch so session listing never parses `data.jsonl`. |
| `<id>/session.lock` | OS lock file held by the active process. |
| `<id>/tool-output/` | Truncated output from long shell commands, MCP tools, subagents, and plugins. |

Empty sessions that never received a message are removed on exit (and swept on next startup if a terminal was killed), unless named with `/title`.

Oversized tool outputs are shown to the model as head-and-tail excerpts with a pointer to the full file in `tool-output/`. Storing them inside the session directory keeps them out of `git status` and workspace searches; legacy `.zett-tool-output` directories from older versions can be deleted safely.

### External harness sessions {#external-harness-sessions}

Foreground and daemon sessions of Claude Code, Codex, and AGY keep their local transcript in a separate journal under `~/.zettcode/daemon/external-history/<workspace key>/<session id>/` (`events.jsonl` and `events.jsonl.meta.json`; `$ZETTCODE_DAEMON_DIR` replaces `~/.zettcode/daemon` when set). `/resume` lists only foreground journals; `/hub` and the Web Gateway browse daemon journals. Deleting a Gateway harness bot removes its daemon record but leaves this journal on disk.

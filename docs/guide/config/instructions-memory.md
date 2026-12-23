# Instructions and memory

Use `AGENTS.md` to give ZettCode explicit, version-controlled project rules. Enable the `memory` plugin when you also want the agent to retain personal and project facts across sessions outside your repository.

## Project instructions (`AGENTS.md`) {#project-instructions}

ZettCode automatically discovers and injects `AGENTS.md` files for your workspace—you do not need to paste them into chat.

### Discovery and precedence {#precedence}

Discovery starts at the workspace directory and walks up to the filesystem root. Files load outermost first and innermost last, so closer files override broader ones:

```text
~/AGENTS.md
~/projects/AGENTS.md
~/projects/api/AGENTS.md
~/projects/api/service/AGENTS.md    # loaded last; wins conflicts
```

- Every request re-reads the files, so edits take effect on the next turn without restarting.
- Only the workspace directory and its ancestors are loaded. Starting in `~/projects/api` does not load `AGENTS.md` files in child directories. Launch with `zettcode -w /path/to/subdir` when working inside a nested package.

### Writing effective instructions {#writing-rules}

Write concrete commands, layout boundaries, and invariants—as you would brief a new teammate:

```md
## Tooling
- Python 3.12+ and `uv`; Ruff with `line-length = 120`.
- Run `make check` before handing work over.

## Scope
- `src/app/` holds the service; `tools/` holds one-off scripts.
- Keep the public API in `src/app/api.py` stable.
```

Actionable commands (`Run make check`) outperform vague advice (`Write good code`). Name off-limits files explicitly. Remember that `AGENTS.md` is sent to your model endpoint on every request—never put secrets in it, and always verify diffs and test runs yourself.

### Limits and disabling {#instructions-limits}

- **Content, not authority:** `AGENTS.md` cannot grant shell permissions or override ZettCode's own system rules. A cloned repository cannot use `AGENTS.md` to widen agent permissions.
- **Size limit:** Files over 32,000 characters are truncated with a marker rather than dropped. Unreadable files are skipped silently.
- **Disable globally:** Add the following to `~/.zettcode/config.toml`:

```toml
[agents_md]
enabled = false
```

## Workspace memory {#workspace-memory}

Workspace memory is **off by default**. Enable the `memory` plugin in `~/.zettcode/config.toml` and restart:

```toml
[plugins]
enable = ["memory"]
```

Once enabled, ZettCode maintains two durable memory stores outside your project tree:

| Scope | Directory | Contents |
| --- | --- | --- |
| Personal | `~/.zettcode/memory/personal/` | Your role, workflow preferences, and general corrections. Shared across all workspaces. |
| Project | `~/.zettcode/memory/<repo>-<digest>/` | Repository-specific decisions, off-repo context, and project feedback. Shared across worktrees of the same repo. |

If you used an earlier version of ZettCode, your personal notes are still in `~/memory/personal/`. Move them once:

```bash
mkdir -p ~/.zettcode/memory
mv ~/memory/personal ~/.zettcode/memory/personal
```

If `~/.zettcode/memory/personal` already exists — the agent has written to it since the upgrade — `mv` would put the old folder inside it. Copy the files over instead, keeping the newer one wherever both have a file of the same name, then delete `~/memory/personal`.

Each directory contains a `MEMORY.md` index plus topic files it links to:

- The `MEMORY.md` index loads on every request (one pointer per line, up to 150 characters per line, capped at 200 lines or 25,000 bytes; hitting either limit is reported in the request).
- The agent reads individual topic files on demand using its normal file tools when the index indicates relevance.
- Memory persists across sessions and restarts.

### How facts are stored and recalled {#memory-lifecycle}

The agent writes or updates topic files when it learns durable facts: user corrections, confirmed preferences, external decisions, or recurring references. It is instructed to:

- Correct or delete outdated entries, merge duplicates, and write full ISO dates (`2026-03-05`, not `Thursday`).
- Avoid storing facts already captured in code, Git history, or `AGENTS.md`, as well as ephemeral task state or one-off debugging steps.

### Inspecting, clearing, and privacy {#memory-management}

Memory directories are created only when the agent has something to save. Inspect the indexes from your shell at any time:

```bash
cat ~/.zettcode/memory/*/MEMORY.md
```

- **Clear memory:** Delete the directory (`~/.zettcode/memory/personal/` or `~/.zettcode/memory/<repo>-<digest>/`). The next session starts clean.
- **Ignore temporarily:** Tell the agent in chat to ignore memory, and it treats the index as empty.
- **Privacy:** Nothing is written inside your repository or committed to Git. Both `MEMORY.md` indexes are sent to your model endpoint on every request, so keep secrets out of memory.

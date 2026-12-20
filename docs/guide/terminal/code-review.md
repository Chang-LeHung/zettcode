# Code Review

`/code-review` delegates a review of uncommitted workspace changes to a background reviewer agent while you stay in the main conversation. If a reviewer is already running for the current change, subsequent rounds reuse it so it retains context from earlier rounds.

```text
/code-review
/code-review the error handling in src/api.py
```

Text after `/code-review` sets the review focus; without it, the reviewer checks for bugs, regressions, and maintainability issues. The transcript displays your command rather than the internal brief sent to the reviewer.

## Review loop {#what-happens}

1. The main agent confirms the resolved absolute workspace path first — its working directory may be a linked worktree or another checkout, not the process's current directory, and `pwd -P`/`git rev-parse --show-toplevel` resolves symlinks to the path recorded by `daemon list --json` — then collects the change there via `git status --short`, `git diff HEAD`, and any relevant untracked files.
2. It looks for a live reviewer whose `parent_session_id` matches `ZETTCODE_SESSION_ID` and whose `workspace` matches that resolved absolute path. If none exists, it spawns a daemon with a short `--name` (such as `review-parser`), `--workspace <resolved absolute path>` (quoted as needed), and `--parent-session-id self`, reusing that name across rounds.
3. It sends the diff, workspace path, and focus via `send_message` and yields the turn instead of polling. The reviewer checks its own working directory before collecting, then replies in a new turn with concrete `file:line` findings or `clean`.
4. The main agent applies fixes and sends the updated state back to the same reviewer until the reviewer responds `clean`.

## Reviewer permissions

The reviewer is instructed to remain read-only (no edits, writes, or commits). This is an instruction, not a sandbox constraint.

Because a background daemon has no interactive user to prompt, its shell level maps from your current `/permission` level as follows:

| Your level | Reviewer level |
| --- | --- |
| `full` | `full` |
| `safe` | `safe` |
| `ask` | `safe` (no interactive user to prompt) |
| `deny` | Not spawned; the main agent reads the files itself and lists them |

Spawning a linked reviewer requires access to the local session broker. If a `safe` sandbox blocks network access to the broker, the main agent performs the review directly.

## Managing and troubleshooting

Skip `/code-review` when:

- The workspace is not a Git repository or has no uncommitted changes.
- You want to review a committed branch or commit rather than the working tree.
- You do not want a second agent session consuming tokens.

A handoff message does not mean the review is complete. If no reply arrives:

1. Open `/hub`, press `Tab` to switch to **Daemons**, and locate the reviewer by the name shown in the handoff.
2. Inspect its output from a shell:

```bash
zettcode daemon log <id>
```

3. Stop the reviewer once you are done (preserves its record and saved transcript):

```bash
zettcode daemon stop <id>
```

See [Background daemons](/guide/multi-agent/daemons) for full daemon management.

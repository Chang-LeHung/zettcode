# Code review

`/code-review` has a second agent read the uncommitted changes in the workspace, while you keep the conversation. It
reuses a reviewer that is already running for this change, so a later round knows what the earlier one found.

```text
/code-review
/code-review the error handling in src/api.py
```

Text after the command is the focus. With none, it looks for anything that would make the change wrong or hard to keep.
The transcript shows what you typed, not the brief the model writes.

## What the command asks the agent to do {#what-happens}

1. The model collects the change with `git status --short`, `git diff HEAD`, and reads any untracked file that belongs
   to it.
2. It looks for a live reviewer for this change whose `parent_session_id` matches its own session ID from the
   system prompt. If there is none, it starts a daemon with `--name` and `--parent-session-id`, giving it a short
   name such as `review-parser` and passing its own full session ID as the parent. It keeps that name for every round.
3. It sends the request with `send_message` and yields the turn instead of polling. The reviewer replies in a new turn
   with concrete `file:line` findings or `clean`. Until the reply arrives, the round is still open.
4. The model makes the fixes and sends the new state to the same reviewer. The review ends when the reviewer replies
   `clean`.

The reviewer is told to read, not change: no edits, no writes, no commits. That is an instruction, not a sandbox.

## Which shell level the reviewer gets

The reviewer runs at your shell level, or at `safe` when yours is `ask`, because a background process has nobody to ask.
In the editor, `ask` means "ask me", but the reviewer is still a background session with nobody to answer for it: it
runs in the `safe` sandbox, and it is read-only by instruction rather than by the sandbox.

| Your level | The reviewer |
| --- | --- |
| `full` | `full` |
| `safe` | `safe` |
| `ask` | `safe` (it has nobody to ask, even when you do) |
| `deny` | Not started; the model reads the files and says which ones |

Starting a linked reviewer requires reaching the local session broker. In a `safe` shell with network access
blocked, the agent reviews the change itself if it cannot reach the broker.

## When not to use it

- The workspace is not a Git checkout, or has nothing uncommitted: there is no change to collect.
- You want a review of a branch or a commit, not the working tree.
- You do not want a second session spending tokens. A review uses a daemon until you stop it.

A handoff is not a review result. If no reply arrives, open `/hub` and press **Tab** to reach **Daemons**, then look for the reviewer named in the handoff. From a shell, use `zettcode daemon log <id>` to inspect it. When the review is done, `zettcode daemon stop <id>` stops the process but keeps its record and saved conversation. See [Background agents](/guide/daemons).

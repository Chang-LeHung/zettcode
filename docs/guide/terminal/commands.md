# Commands

Reference for slash commands, `@` resource references, and the `zettcode` CLI.

Type `/` in the composer to open the command menu. It filters as you type; press `Enter` or `Tab` to insert the highlighted command. Only registered names are commands — paths like `/var/log/syslog` or text like `/tmp is full` are sent to the model as ordinary messages.

Commands with a fixed first argument list their options after a trailing space (`/config `, `/theme `, `/model `). Press `Enter` to run the highlighted option directly without opening a picker.

## Slash commands

| Command | Description | Example |
| --- | --- | --- |
| `/help` | List commands and shortcuts. | `/help` |
| `/inbox` | Read local notes and handle live daemon questions and tool approvals in the [operator inbox](/guide/terminal/approvals#operator-inbox). | `/inbox` |
| `/new` | Start a new session; the current session stays on disk. | `/new` |
| `/clear` | Clear the visible transcript without starting a new session. | `/clear` |
| `/resume` | Open the session picker, or resume a session by id. | `/resume 01a10b75` |
| `/continue` | Resume a cut-short request in the current session. See [below](#continue). | `/continue` |
| `/fork` | Copy the active conversation into a new session and switch to it. | `/fork` |
| `/rewind` | Pick an earlier user prompt to edit while preserving all branches. See [below](#rewind). | `/rewind` |
| `/model` | Switch the model for subsequent requests (includes plugin models). | `/model DeepSeek Pro` |
| `/config` | Add, edit, list, or remove models without editing `config.toml`. | `/config add --model gpt-4o --token sk-… --url …` |
| `/effort` | Set reasoning effort for subsequent requests. | `/effort high` |
| `/permission` | Set shell approval level (`deny`, `ask`, `safe`, `full`). | `/permission safe` |
| `/plugins` | Enable or disable a plugin (takes effect on next start). | `/plugins disable recap` |
| `/harness` | The terminal's panel browses harnesses, tools and files; the chat gets the same command's state and its `gen` / `reset` / `use` / `save` / `fork` words. `gen` takes up to 4000 characters (120 shown in the row). | `/harness gen a tool that lists TODOs` |
| `/btw` | Ask a side question that never enters the model's conversation context. | `/btw what is idempotent here?` |
| `/code-review` | Review uncommitted changes with a background reviewer. | `/code-review check error handling` |
| `/daemon` (`/bgagent`) | Delegate a task to a [background daemon](/guide/multi-agent/daemons). | `/daemon implement a cache and test it` |
| `/swarm` | Dispatch a [task group](/guide/multi-agent/swarm) to up to four background agents and collect results. | `/swarm review the gateway changes for regressions` |
| `/bash` | Open a full-screen local shell over the workspace. See [below](#bash). | `/bash git status` |
| `/theme` | Switch color palettes with live menu preview. | `/theme nord` |
| `/pet` | Choose the companion pet displayed above the transcript. | `/pet whale` |
| `/context` | Show context window usage, breakdown, session directory, and data file. | `/context` |
| `/usage` | Show token and cost usage across this project's sessions. | `/usage` |
| `/hub` | Show active sessions, daemons, and message links (rendered as a document in chat). | `/hub` |
| `/compact` | Compact the conversation immediately instead of waiting for the threshold. | `/compact` |
| `/statusline` | Toggle named segments of the header and status line. | `/statusline hide ctx` |
| `/title` | Set the session title, or print the current title when called with no arguments. | `/title users endpoint` |
| `/export` | Write the session to a standalone HTML file. | `/export review.html` |
| `/quit`, `/exit` | Exit ZettCode and print the `zettcode resume` command for the session. | `/quit` |

Commands are listed in registration order: shell, agent, then [plugins](/guide/extend/plugins). Plugins cannot override built-in command names.

### Behavior while a request is running

| Behavior | Commands |
| --- | --- |
| Run immediately | `/help`, `/plugins`, `/context`, `/usage`, `/theme`, `/bash`, `/title`, `/permission`, `/effort`, `/model`, `/quit`, `/config list`, `/btw` (one side question at a time) |
| Queue until the current turn ends | `/daemon` (`/bgagent`), `/swarm`, `/compact`, `/export`, `/recap` |
| Prompt for **Follow up** or **Steer** | `/code-review` (falls back to follow-up if the active turn cannot be steered) |
| Refused (`busy`) | `/new`, `/clear`, `/resume`, `/fork`, `/rewind`, `/continue`, mutating `/config` subcommands |

## Rewinding a conversation {#rewind}

`/rewind` opens a picker of **user prompts** in chronological file order (older above newer, newest marked `latest`), selecting the newest loaded prompt. It takes no arguments.

- **Lazy loading**: Reads at most three pages before opening, then backfills in background batches until one screen of prompts is ready or history ends. Navigating stops automatic filling; pressing `↑` at the oldest loaded prompt loads earlier pages on demand (even across pages containing only assistant or tool entries).
- **Display**: Rows show prompt age (`5m ago · preview`, or `—` when missing) plus local date/time when width permits. System instructions, agent setup, assistant/tool messages, and side messages (`/btw`, recap) are excluded. Active-branch membership is not marked; prompts from old branches and before compaction remain selectable.
- **Confirming**: Press `Enter` to rewind to **before** the selected prompt and place its original text into the composer. Existing drafts and queued follow-ups are preserved; images are not restored. Unsafe tool-batch boundaries are refused. Press `Esc` to cancel without changes.
- **Persistence**: Keeps the same session id and preserves all branches on disk. The rewind point survives restarts even before sending another prompt. Compaction summaries apply only when their boundary belongs to the selected branch.

`/rewind` changes conversation context only — it never reverts file edits or shell commands. Stop any running request first; sessions locked by another process cannot be rewound. For exact node IDs or rewinding to the empty root, use the [SDK](/sdk/).

## Continuing a cut-short request {#continue}

`/continue` resumes an unfinished request in the current session using the next turn's model and effort, showing its planned action before running:

| How the request ended | Action taken by `/continue` |
| --- | --- |
| Stopped or failed before a reply, or after tools finished | Re-sends the request to the model unchanged. |
| Stopped while tools were running | Reports which tools were interrupted and lets the model decide; tools are never auto-re-executed. |
| Provider truncated reply or hit output token limit | Asks the model to continue the reply. |
| Provider paused the turn | Hands the turn back to the provider. |
| Finished, declined, or context window full | Does nothing and reports why (a full window requires `/compact` or `/new`). |

## Self-compaction {#self-compaction}

With self-compaction enabled, the model compacts its own context when earlier detail is no longer needed. It is enabled by default (`[compaction] self` in `config.toml`), toggled via the `self-compaction` switch in `/plugins`, and indicated by `self-compact` on the status line. See [Context and usage](/guide/config/context-and-usage).

## The shell panel {#bash}

`/bash` opens a full-screen shell in the workspace; `/bash <command>` opens it and runs `<command>` immediately. Commands run directly under your account with no approval prompts, are invisible to the model, and discard their output when the panel closes. You can open `/bash` while a model request is running.

| Key | Action |
| --- | --- |
| <kbd>Enter</kbd> | Run the command. |
| <kbd>Tab</kbd>, <kbd>Shift</kbd>+<kbd>Tab</kbd> | Complete the word under the cursor; press again for the next candidate. |
| <kbd>↑</kbd> <kbd>↓</kbd>, <kbd>Ctrl</kbd>+<kbd>R</kbd> | Walk or search command history. |
| <kbd>Ctrl</kbd>+<kbd>C</kbd>, <kbd>Esc</kbd> | Stop the running command; close the panel if idle. |

Each command runs in its own process in your default shell with stdin closed (interactive prompts receive EOF). A bare `cd` persists for the next command; `fish` starts without loading its configuration. History merges bash, zsh, fish, and PowerShell history, and commands entered here are saved to `~/.zettcode/command_history`.

## Token usage {#usage}

`/usage` opens a full-screen breakdown of this project's session spend across three views: by model, by session, and a daily calendar. See [Context and usage](/guide/config/context-and-usage) for field definitions and how totals differ from the status line.

## `@` references

Type `@` to insert a reference to a workspace file, a [skill](/guide/extend/skills-and-mcp), or another running [session](/guide/multi-agent/messaging):

```text
what does @packages/zettcode/src/zettcode/cli.py do?
```

The menu lists matching items (files include their size). A file reference sends only the path so the model reads it with its own tools, avoiding eager context bloat; a directory reference points the model to search it. The raw `@path` draft is stored in history, and pressing `Backspace` removes an entire chip at once.

## The `zettcode` CLI

Run `zettcode --help` for the full list of flags and subcommands.

### Top-level flags

| Flag | Description |
| --- | --- |
| `-v`, `-V`, `--version` | Print ZettCode, `zett-agent`, and Python versions and exit. |
| `-w`, `--workspace DIR` | Working directory (defaults to the current directory). |
| `-r`, `--resume SESSION` | Resume a stored session instead of starting a new one. |
| `--full`, `--auto`, `--yolo` | Start with `/permission full` (unrestricted, no-prompt shell access). |
| `--dry-run` | Run startup, render one frame, and exit (useful for startup profiling). |

### Subcommands

| Subcommand | Description |
| --- | --- |
| `resume SESSION` | Equivalent to `--resume`; accepts `-w DIR` before or after `SESSION`. |
| `update`, `upgrade` | Install the latest release and exit. See the [FAQ](/guide/faq). |
| `doctor` | Send a short probe to every configured model and report latency or errors. Exits `1` if any model fails. |
| `prompt` | Send one prompt non-interactively, print the answer, and exit. See [below](#zettcode-prompt). |
| `daemon` | Start, list, inspect logs, stop, or kill [background agents](/guide/multi-agent/daemons). |
| `broker` | Run the local [session broker](/guide/multi-agent/messaging). |
| `gateway` | Serve the [web gateway](/guide/multi-agent/gateway). |
| `plugin` | Install, remove, enable, or disable [plugins](/guide/extend/plugins). |

## `zettcode prompt` {#zettcode-prompt}

Send a single prompt from a script or pipeline, print the answer to stdout, and exit. Without `-m` or `-s`, it uses the first configured model and a new session.

```bash
zettcode prompt "explain what this repository does"
git diff | zettcode prompt "review this change"
zettcode prompt -m "Claude Sonnet" -s 01a10b75 "and the tests?"
zettcode prompt --continue -s 01a10b75
```

| Option | Description |
| --- | --- |
| `PROMPT` | Prompt text. Omit or pass `-` to read from stdin. |
| `-m`, `--model NAME` | Model name as listed by `/model`. |
| `-s`, `--session ID` | Continue an existing session. |
| `-c`, `--continue` | Resume a cut-short request (as [`/continue`](#continue)). Requires `-s`; takes no prompt. |
| `-e`, `--effort LEVEL` | Reasoning effort level. |
| `-w`, `--workspace DIR` | Working directory. |

Standard output contains only the model's answer; tool calls and `session: <id>` are written to standard error. Because `zettcode prompt` is non-interactive, shell permission is always `auto` (commands execute without prompting) — run it only in trusted workspaces.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success. |
| `1` | Run failed or stopped early (or a model failed in `doctor`). |
| `2` | Invalid CLI arguments. |
| `3` | `--continue` found nothing to resume. |

# Context and usage

Every model limits how many tokens it can read in a single request. Use `/context` to inspect what fills the context window, `/compact` to summarize older turns, and `/usage` to review token totals across saved sessions in the current workspace.

## Context window (`/context`) {#context-window}

Run `/context` at any time (including mid-request) to inspect the **last request sent to the model**. Unsent drafts and unreturned tool outputs are not included. Press `Esc` to close.

![The /context page: a gauge of the window, three numbers, and the sources of the request](/screens/context.svg)

Under the title, `Workspace` shows the working directory for file tools and the shell, and `Session` shows the conversation file path.

### Window gauge and thresholds {#window-gauge}

```text
Window   103,241 / 200,000 tokens   51.6% full
                      compacts at 160,000 tokens (80.0%) ▲
```

- **Gauge colour** reflects proximity to compaction: green well below the threshold, amber from 75% of the threshold (60% of the window when `compact_percent = 80`), and red at the threshold.
- **`▲`** marks `compact_percent` of `context_window` (`160,000` of `200,000` at 80%). Reaching this point triggers automatic compaction before the next request.

![The same page near the trigger: an amber gauge and a compaction summary](/screens/context-near.svg)

| Line | Meaning |
| --- | --- |
| `Used` | Tokens in the last request (matches the first number on `Window`). |
| `Until compaction` | Remaining headroom before automatic summarization triggers. |
| `Free in window` | Remaining tokens before the model rejects the request outright. |

### Token breakdown {#token-breakdown}

The stacked bar and rows below it split the request by source:

| Source | Contents |
| --- | --- |
| `System prompt` | ZettCode base instructions (tools, workspace, date). Kept stable for prefix caching. |
| `Environment notes` | Project instructions (`AGENTS.md`) and session-start notes. |
| `Tool schemas` | Name, description, and argument schema for every offered tool, whether called or not. |
| `User messages` | Your conversation prompts, excluding `/btw`. Images count as a fixed token cost, not file size. |
| `Assistant messages` | Model replies, returned reasoning, and tool calls. |
| `Tool output` | File contents, command outputs, and search results. Usually the largest row. |
| `Compaction summary` | Summary replacing earlier turns from a prior compaction. |

- **`Items`** counts discrete messages, tool definitions, or summaries—not conversation turns.
- **`Share`** is each source's percentage of the **request** (rows sum to 100%), not of the window. For example, `Tool output 60.1%` (`62,069` tokens) is 60.1% of the `103,241`-token request, while the window occupancy is `51.6%`.

### Provider total vs. local split {#provider-total}

The **total** comes from the provider's billed token count; the per-source **split** is estimated locally because providers do not report category breakdowns. Each row therefore shows that source's estimated proportion of the provider's total.

![A session just reopened: two rows still pending](/screens/context-resumed.svg)

After resuming a session, before sending a new request in the current process, `Tool schemas` and `Environment notes` show `pending` and the total is a local lower bound (`Counted here; the provider has not reported this request yet`). Send one message and re-run `/context` for full figures.

## Compaction {#compaction}

### Adjusting the threshold

In `/context`, use `←` / `→` (in 5% steps) or click on the `Compress at` rail to preview how moving `compact_percent` shifts `▲` and `Until compaction`. Press `Enter` to save `compact_percent` to that model's entry in `config.toml`; press `Esc` to cancel.

For `context_window = 1000000`:
- `compact_percent = 80` triggers around **800,000 tokens**.
- `compact_percent = 60` triggers around **600,000 tokens**, leaving more headroom for large tool outputs at the cost of earlier summarization.
- Avoid `100`, which leaves no safety margin for provider counting differences or large tool results.

### Automatic, manual, and self-compaction

When the next request would cross the threshold, ZettCode summarizes older turns into a checkpoint while keeping the newest quarter of the threshold verbatim. Run `/compact` to trigger compaction immediately without waiting.

- Summaries are appended as `Conversation checkpoint` records rather than deleting history, so resumed sessions remain intact.
- Compaction requires one model call (shown as `Compacting`). If the generated summary is not smaller than the replaced text, ZettCode keeps the original.
- A summary can lose exact details; ask the model to re-read a file when exact wording matters.
- To let the model invoke compaction itself, configure **self-compaction** via `/compact` or `[compaction] self = true` in `config.toml` (see [Commands](/guide/terminal/commands)):

![The /compact panel: this session's own choice on the top rail, the default for every other session below it](/screens/compact.svg)

Use `↑` / `↓` to choose a rail (this session vs. default for new sessions), `←` / `→` to slide, and `Enter` to apply (`Esc` cancels).

### Keeping requests small

- **Read targeted line ranges** instead of whole files; tool output is resent on every turn until compacted.
- **Disable unused MCP servers and skills** to shrink `Tool schemas` (see [Skills and MCP](/guide/extend/skills-and-mcp)).
- **Keep the prefix stable** so providers serve the system prompt, instructions, and tool list from cache.

## Status line metrics {#status-line-metrics}

The status line displays live session metrics such as `↑18.4k ↓900 · 71.2% cached · 74 tok/s · ctx 12.3%`:

| Field | Meaning |
| --- | --- |
| `↑` / `↓` | Cumulative input and output tokens reported by the provider for this session. Repeated history counts as input on every call. |
| `cached` | Cumulative cache-hit input tokens ÷ cumulative input tokens. Omitted when the provider reports no cache reads. |
| `tok/s` | Output tokens divided by elapsed time from first token to end of reply (excludes time-to-first-token and tool execution). For external harnesses, the vendor-measured generation window described in [External harness usage](#external-harnesses). |
| `ctx` | Latest request occupancy as a percentage of the active model's `context_window`. |

Providers cache an identical request *prefix*. Model switches, compaction, tool schema changes, and cache TTL expiration all reduce the hit rate. These figures are estimates, not a bill—check your provider's dashboard for charges.

## External harness usage {#external-harnesses}

External harnesses report their own telemetry. ZettCode stores what the vendor reported: a counter the vendor does not report stays `—` in `/hub` row details, and the status line and turn footer omit a speed or call count that was not measured. The status line shows measured speed and the turn footer shows tokens, cache, speed, and model calls; for a harness daemon, `/hub` row details and the Gateway Dashboard show the recorded totals.

| Metric | Claude Code | Codex | Antigravity CLI (AGY) |
| --- | --- | --- | --- |
| Input / output tokens and cache | Yes — input includes cache reads and writes | Yes — thread totals | No |
| Context occupancy | Yes | Yes | Yes (ACP `usage_update`) |
| Speed (`tok/s`) | Measured: increase of the vendor's cumulative API-call time paired with the turn's output tokens | Measured: union of streamed output-delta spans paired with the thread's output-token increase | No |
| Model calls | `num_turns` for the turn | No (`—`) | No (`—`) |

- **Claude Code:** the vendor's cumulative API-call time includes request latency and time-to-first-token, retries, and subagent API calls, so the derived `tok/s` is conservative when subagents or retries run. The first turn of a resumed legacy conversation has no baseline and reports no speed. Model calls are that turn's `num_turns` main-loop round-trips, reported only for an exact non-injected, non-interrupted usage block.
- **Codex:** the measured window excludes tool execution, time-to-first-token, and gaps between streamed items; a turn whose output arrived in a single delta or was never streamed as deltas has no measured window. Vendor-counted output that was never streamed as deltas has no span, so the rate can read high.
- **AGY:** ACP carries context occupancy only — no token totals, cache, timing, or call count. Occupancy is dropped when the model changes.
- A turn the vendor did not report contributes nothing to speed or calls, and a gap in measurement re-bases the baseline instead of pairing earlier and later turns.

## Token usage (`/usage`) {#token-usage}

Run `/usage` to summarize provider-reported usage across all saved sessions in the current workspace. Press `Tab` or `1`–`3` to switch between **Models**, **Sessions**, and **Calendar**; press `Esc` or `q` to close.

![Calendar view of /usage](/screens/usage-calendar.svg)

- **Calendar:** Heatmap shaded relative to your active days in this workspace (not a fixed token scale). Navigate with `←` / `→` (weeks) and `↑` / `↓` (days).
- **Models:** Input and output bars use separate scales—compare numbers directly.
- **Sessions:** Token bars use a square-root scale so smaller sessions remain visible.

::: details Models and Sessions screenshots
![Models view of /usage](/screens/usage-models.svg)

![Sessions view of /usage](/screens/usage-sessions.svg)
:::

### What `/usage` counts

- **`in` + `out`:** Total tokens; input includes resent history on every request.
- **`cached`:** Share of input served from provider cache (`-` if no input or incomplete reporting).
- **`reasoning`:** Provider-reported reasoning tokens (already included in `out`).
- **Requests:** Model calls recorded with usage, including compaction calls.
- **Sessions:** Saved conversations in this workspace, excluding subagent sessions and their usage. Forked history is not double-counted. `/usage` reads the native session store, so external-harness sessions are not included; their vendor-reported totals appear in the foreground status line and turn footer, and a harness daemon's in `/hub` row details and the Gateway Dashboard.
- **Dates:** Grouped in your local time zone.

On first run, `/usage` scans saved sessions and caches an index in `usage.json` (with one cache file per session under the hidden `.usage` folder) alongside them under `~/.zettcode/sessions`. Delete `usage.json` to force a rebuild on the next `/usage`.

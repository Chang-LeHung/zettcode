# TUI Multi-Workspace & Multi-Session Design

Status: **Agreed design spec (post-interview)**

This document defines the architecture for upgrading ZettCode's terminal UI (`zettcode-app` + `zettcode-tui`) into a
Codex-style multi-workspace, multi-session workbench:

- A collapsible left sidebar listing **workspace directories** (current `cwd`, `workspaces.json`, and recent
  directories with disk history) with **sessions nested underneath**, mixing native ZettCode sessions and external
  harness sessions (`codex`, `claude-code`, `agy`).
- Concurrent execution across multiple workspaces and multiple sessions inside each workspace, with instant switching,
  per-session draft/scroll preservation, independent Broker registration, and non-intrusive background approval alerts.
- Activity- and attention-driven ordering of both workspaces and sessions (`!` > `⚡` > `●` > `★` > `○`), combined
  with anti-jitter rules so rows never jump out from under the cursor.

## 1. Why the current TUI is single-session

Two structural constraints prevent the current `ZettCodeApp` from running concurrent cross-workspace sessions:

1. **Process-global `cwd` in `zettcode.sdk.client.Client`**: coding tools (`zettcode-tools`) resolve relative paths
   against the process working directory, and `Client` raises `WorkspaceConflictError` if two clients in the same
   process target different directories (`docs/internal/server.md`).
2. **Single-session controller in `zettcode-app`**: `ZettCodeApp` (`packages/zettcode-app/src/zettcode/app/ui/app.py`)
   and `ShellState` (`shell.py`) own one `Transcript`, one `TranscriptView`, one `Composer`, one `_task`, one `_busy`
   flag, and one `_foreground_session`. Switching sessions via `/resume` (`sessions.py`) clears and replaces the single
   transcript.

## 2. Design goals and non-goals

### Goals

- **Multi-workspace concurrency**: run sessions concurrently across different directories without triggering
  `WorkspaceConflictError`.
- **Mixed runtime support**: allow ZettCode native sessions and external harness sessions (`ForegroundSession`:
  Codex, Claude Code, Antigravity) to live side-by-side under the same workspace directory.
- **Zero-flicker switching**: switching sessions preserves each session's `Transcript`, scroll offset, draft text,
  attachments, steering/follow-up queues, and live streaming progress.
- **Stable activity ordering**: keep pinned items above their peers and use recency to sort the sidebar. Surface
  approvals, running sessions, and unread replies through status indicators without moving rows just for a status change.
- **Zero startup latency regression**: running `zettcode` must preserve today's `time-to-first-frame`, import
  budget, and background warm-up curve (`packages/zettcode/perf/startup.py` and `app/ui/boot.py`).
- **Layering discipline**: preserve `test_structure.py` invariants (`zettcode.tui` imports nothing of `zettcode.app`;
  `zettcode.app.ui` imports nothing of `zettcode.engine`; new cross-part interfaces are `abc.ABC`, not
  `typing.Protocol`).

### Startup performance budget (non-negotiable)

To guarantee that adding multi-session and sidebar support adds **0 ms** to normal `zettcode` startup:

1. **Unchanged `boot_tree` fast path**: because `sidebar_visible` defaults to `False` on launch, `boot.py`'s
   `boot_tree()` draws the exact same single-column frame before `ZettCodeApp` is imported, and `set_root` swaps it
   without shifting any cell (apart from the static `^B sidebar` text inside `WELCOME` / status hints).
2. **Primary session stays in-process (`LocalClientDriver`)**: the initial session in `cwd` continues to use
   `TerminalAgent.preview(config)` + background `agent.runtime.start()`, avoiding any `zettcode-server` subprocess
   spawn or `fastapi`/`uvicorn` import on startup.
3. **100% lazy multi-session & sidebar loading**:
   - `WorkspaceSidebar` widget, `workspaces.json` I/O, `SessionTree` disk scanning (`indexed_sessions` /
     `ExternalHistory`), and `WorkspaceWorkerPool` (`zettcode-server stdio` subprocesses) are **neither imported nor
     instantiated during `ZettCodeApp.__init__` or `start_background`**.
   - They load lazily only on first user trigger: pressing `Ctrl+B` (open sidebar), `Ctrl+K` (quick switcher),
     `Ctrl+N` / `[+]` (create a 2nd session), or `/resume` into a concurrent slot.
   - Disk discovery (`SessionTree`) runs off the event loop via `asyncio.to_thread` after the sidebar opens, showing a
     lightweight loading row until ready so the UI never freezes.
4. **Regression gate**: every implementation phase must keep `uv run python -m perf.startup` (including `--pty`
   time-to-first-frame and `perf.imports`) at parity with `main`.

### Non-goals (v1)

- **Detached background persistence after TUI exit**: v1 uses a TUI-owned subprocess pool (`zettcode-server stdio` +
  foreground harness adapters), so active runs stop when the TUI closes. (Background daemons that outlive the terminal
  remain the `zettcode daemon` + `zettcode-gateway` workflow.)

## 3. Execution layer: `WorkspaceWorkerPool` & `SessionDriver`

### 3.1 Process isolation via `zettcode-server stdio`

For native ZettCode sessions, the TUI acts as a **control plane** managing one `zettcode-server stdio --workspace DIR`
subprocess per active workspace (`WorkspaceWorkerPool`), rather than instantiating `Client` objects in-process:

```text
ZettCode TUI (main process: rendering, input, state pool, sidebar)
  ├── WorkspaceWorker ("/work/repo-a") ──JSON-RPC stdio──▶ zettcode-server stdio (Slot 1, Slot 2, ...)
  ├── WorkspaceWorker ("/work/repo-b") ──JSON-RPC stdio──▶ zettcode-server stdio (Slot 1, ...)
  └── ExternalHarnessDriver            ──adapter──────▶ ForegroundSession (codex / claude-code / agy)
```

- **1 workspace = at most 1 server process**: multiple concurrent native sessions in the same workspace share that
  workspace's `zettcode-server` process via `Runner`'s `Slot` pool (`packages/zettcode-server/src/zettcode/server/runner.py`).
- **Lazy startup & shutdown**: a workspace worker starts only when the user opens or creates a native session in that
  directory, and terminates cleanly when the TUI exits (or after an optional idle-timeout when no slots are busy).
- **Historical sessions stay cheap**: closed/historical sessions discovered on disk are represented as lightweight stubs
  (`unloaded`) and do not allocate a `Slot` or subprocess until opened.

### 3.2 Required `zettcode-server` and `ForegroundSession` enhancements

1. **Per-slot targeting in `zettcode-server`**: today, `/prompts` streams per JSON-RPC request ID, while
   `/runs/approvals`, `/runs/questions`, `/runs/steer`, and `/runs/cancel` target `runner.slot` (the `current` slot).
   When multiple slots run concurrently inside one server process, the TUI must be able to answer, steer, or cancel a
   background slot without racing `POST /sessions/{id}/open`:
   - Add optional `session_id` targeting (or `/sessions/{session_id}/runs/{approvals,questions,steer,cancel}` routes)
     backed by `Runner` slot lookup (`self._current` + `self._aside`).
   - Add `GET /sessions/{session_id}/pending` (or include `pending` in `GET /sessions` / `GET /runs/state?session_id=...`)
     so re-attaching or inspecting a background slot reflects suspended approvals/questions accurately.
   - Keep `POST /prompts` accepting an explicit `session_id` (or `session_id` path variant) so firing a prompt never
     depends on mutable server-side `current` pointer state.
2. **Background approval & question waiting policy**:
   - In `zettcode-server`, `/runs/approvals` defaults to `answer_timeout=300.0` (while `/runs/questions` already waits
     without a deadline). Multi-session TUI prompts should allow disabling or extending the approval deadline (e.g.,
     wait until answered or cancelled) so background approvals do not silently auto-deny while the user works in
     another session.
   - In `ForegroundSession` (`packages/zettcode-sdk/src/zettcode/sdk/external_session.py`), `_APPROVAL_TIMEOUT` and
     `_QUESTION_TIMEOUT` are currently hardcoded to `60.0` seconds. Parameterize them per-session/turn so TUI
     background harness turns also wait until answered or explicitly cancelled.
3. **Independent Broker registration & incoming message routing**:
   - Every live native `Slot` (`Runner` already builds slots with `sessions_enabled=True` and `join_sessions`) and
     every live `ExternalHarnessDriver` session remains independently registered on the Broker so concurrent sessions
     can `@` and `send_message` each other.
   - For `ExternalHarnessDriver`, `messaging_tools(..., current=...)` checks whether the session is live in the TUI
     pool rather than whether it is currently focused in the viewport.
   - Incoming broker messages for an idle session in the TUI pool trigger a run on that session (auto-accepting queued
     `Slot` inbox deliveries in `NativeServerDriver` / `ExternalHarnessDriver`) and mark `unread` / update sorting if
     the session is in the background.

### 3.3 Unified `SessionDriver` ABC (mixing native and external harnesses)

Define an abstract base class `SessionDriver` in `zettcode-app` (e.g., `app/agent/session_driver.py`, free of UI
imports) so the TUI manages native and external sessions uniformly:

- **`LocalClientDriver` (primary `cwd` session)**: wraps the existing in-process `TerminalAgent` / `Client` for
  Session #1 in the launch `cwd`, preserving today's instant warm-up and zero subprocess overhead when only one session
  is used.
- **`NativeServerDriver` (additional native sessions / other workspaces)**: speaks to `WorkspaceWorkerPool` over
  `zettcode-server stdio` JSON-RPC; emits normalized stream/turn/approval/question callbacks and updates the session's
  `Transcript`. (When a second native session is opened in `cwd` alongside `LocalClientDriver`, `WorkspaceWorkerPool`
  spawns a `zettcode-server stdio` worker for `cwd`—different `session_id`s hold independent session locks and do not
  conflict across processes.)
- **`ExternalHarnessDriver` (external harnesses)**: wraps `ForegroundSession` (`zettcode.sdk.external_session`) and
  projects `VisibleEvent`, `_TurnApprovals`, and `_TurnQuestions` into the exact same per-session `Transcript` and
  pending-action hooks. Each `ForegroundSession` already runs its own subprocess/runtime per session and is not bound by
  the native `WorkspaceConflictError`.

Both drivers share one lifecycle contract:

- `open(workspace, session_id | None, config)` / `close()`
- `send_prompt(parts, ...)` -> runs in an independent `asyncio.Task`
- `steer(text)` / `cancel()`
- `resolve_approval(call_id, decision)` / `resolve_question(call_id, answers)`
- `set_model(...)` / `set_effort(...)`

## 4. State model: `TuiSessionState` & `WorkbenchState`

Instead of storing one active conversation directly on `ZettCodeApp`, `ZettCodeApp` holds a `WorkbenchState`:

- `workspaces: dict[Path, WorkspaceEntry]` (normalized absolute paths)
- `sessions: dict[str, TuiSessionState]` (keyed by canonical session key, e.g. `native:<id>` or `ext:<harness>:<id>`)
- `active_session_id: str | None`
- `sidebar_visible: bool`, `sidebar_focus: bool`, `sort_frozen: bool` (whether an anchored `SortAnchor` is in force; false while startup discovery is pending)

### 4.1 Per-session state (`TuiSessionState`)

Each open or tracked session owns:

| Field | Purpose |
|---|---|
| `key`, `session_id`, `workspace` | Identity and owning workspace path |
| `runtime_kind`, `harness_id`, `model`, `effort` | `"native"` or `"external"` (`codex` / `claude-code` / `agy`) |
| `title` | User/auto-generated title (`UNTITLED_SESSION` fallback) |
| `transcript: Transcript` | Isolated conversation model and render cache |
| `scroll_top: int`, `follow_tail: bool` | Preserved viewport position when switching away |
| `draft: str`, `draft_images`, `steering`, `follow_ups` | Preserved composer input and queues |
| `status` | `"unloaded" \| "idle" \| "starting" \| "working" \| "waiting_approval" \| "waiting_question" \| "error"` |
| `unread: bool` | Set when a background turn finishes while another session is active |
| `attention_since: float \| None` | Timestamp when `waiting_approval` / `waiting_question` began |
| `turn_started_at: float \| None` | Timestamp when the current active turn started |
| `last_activity_at: float` | Discrete timestamp for sorting (see Section 5) |
| `pending_approval`, `pending_question` | Held per-session instead of hijacking global modal focus |
| `driver: SessionDriver \| None`, `run_task` | Active backend handle and streaming task |

### 4.2 Background execution & focus isolation

1. **Non-blocking background projection**: when a session is not `active_session_id`, its `run_task` continues writing
   entries into its own `Transcript`. Switching to it rebinds `TranscriptView` to that `Transcript` and restores
   `scroll_top` / `follow_tail` with zero replay delay.
2. **Non-intrusive approvals, questions & alerts**:
   - If the **active** session requests approval or `ask_user`, open the approval/question panel immediately as today.
   - If a **background** session requests approval or `ask_user`, park the request on `session.pending_approval` /
     `session.pending_question`, set `status = "waiting_approval"` (or `"waiting_question"`), mark the sidebar row (`!`)
     and header summary badge (`[!1]`), optionally trigger a terminal bell / desktop notification (respecting config),
     and **do not interrupt what the user is typing in the active session**. Wait until the user switches to that
     session (where its pending panel mounts immediately) or cancels the run.
3. **Animation budget**: `ZettCodeRoot.on_tick()` advances `transcript.advance_frame()` for the active session when
   working, and advances a compact sidebar spinner frame whenever *any* session has `status in ("starting", "working")`.
   When all sessions are idle and `reduced_motion` is false, the tick loop sleeps as before.

## 5. Ordering & anti-jitter optimization

Both **workspaces** and **sessions within a workspace** should surface active and attention-requiring work while
remaining spatially predictable.

### 5.1 Session ordering inside each workspace

Pinned sessions come first. Within each group, sort by `last_activity_at` descending and then by session key.
Approvals, working status, and unread replies affect badges and which rows survive the history cap, not ordering.
The direct attention shortcut still picks the oldest waiting approval or question first, then the newest unread session.

### 5.2 Workspace ordering

Pinned workspaces come first, followed by descending activity score within each group. Each session with real
conversation activity contributes a score that combines recency and the size of its own saved conversation file
(`data.jsonl` or `events.jsonl`):

- **Exponential decay**: `2 ** (-age / 2 days)`, so a session keeps about 71% after one day, 50% after two days,
  and 8.8% after seven days; future timestamps clamp to age zero;
- **File-size weight**: `1 + tier / 2`, where tiers are 0 below 64 KiB (`1x`), 1 below 512 KiB (`1.5x`), 2 below
  4 MiB (`2x`), and 3 at or above 4 MiB (`2.5x`); unknown or unreadable size uses tier 0;
- a session's contribution is `size_weight * decay`; a workspace's raw score is the sum over every eligible
  session, with no per-session cap and no hard age cutoff. Sizes weight ranking only and never gate eligibility.

Untouched drafts and non-conversation rows contribute nothing: a discovered session whose conversation file holds
only its header line (opened and never prompted) does not score. Discovered history participates even when collapsed
behind the display cap, though startup discovery is bounded per source scan and paging in more history can add
previously unknown contributions.

A workspace whose raw total is below `1/16` of one fresh smallest session collapses to **score 0 (cold)**; the floor
applies to the workspace sum, not to each session separately. A single small session falls below the floor after
8 days, a maximum-size one after about 10.64 days, and several sessions later.

Break score ties by the ordering timestamp, then newer `added_at`, then normalized path:

- a positive-score workspace uses its newest eligible session activity (clamped to `now`) as the ordering timestamp;
- a cold workspace (score 0) uses the newer of `added_at` and its newest eligible session activity of any age.

Thus active workspaces are ordered by decayed activity, positive-score ties go to the workspace used more recently,
and fully cold workspaces keep last-used order while a newly added empty workspace (`added_at`) can still lead older
cold history.

### 5.3 Startup discovery & anti-jitter rules

1. **Startup workspace discovery (lazy on first open)**: `zettcode` starts with `sidebar_visible = False` by
   default so the classic single-column layout and time-to-first-frame stay untouched. Disk workspace discovery runs
   lazily when the sidebar is opened (`Ctrl+B`), `Ctrl+K` is invoked, or a second session is created—populating the
   sidebar from:
   - the current launch directory (`cwd`),
   - directories saved in `~/.zettcode/workspaces.json`, and
   - recent directories that have persisted session history on disk (discovered asynchronously via `SessionTree` /
     `indexed_sessions` / `ExternalHistory`).
2. **Discrete activity timestamps only**: update `last_activity_at` only on discrete turn lifecycle events
   (`session_created`, `prompt_submitted`, `turn_finished`, `approval_requested`, `session_resumed`,
   `broker_message_received`)—never on `text_delta`, `thinking`, or `tool_progress`. Conversation-file size is
   sampled best-effort during discovery and snapshot loading, refreshed after a turn settles, and never statted
   during paint; a failed sample preserves the last known size.
3. **Row anchoring during sidebar interaction**: while `WorkspaceSidebar` holds keyboard focus
   (the selected row) or active mouse hover (the row under the pointer), that one row is anchored at its place in
   the sidebar — its workspace index and, for a session row, its visible index inside that workspace — while every
   other workspace and session keeps sorting live by the newest activity. Only a workspace header or a session row
   is anchorable: a `more`/`less` row holds its workspace header, and the add row falls back to the focused
   selection. An anchored Tier 4 session is exempt from the history display cap like the active session, so the
   held row cannot be pushed out of the visible list. Background changes therefore keep re-ordering the rest of
   the list without moving the row the reader is on; moving the selection or the pointer re-anchors the newly
   chosen row where it is displayed, and blur / mouse-leave releases the anchor so the whole list sorts live.
   While startup discovery is pending the anchor is not applied (`sort_frozen` is false; the discovered scores
   decide the order first); `WorkbenchState.finish_discovery` re-anchors the held row at its new place once the
   scan settles — merged or failed — and a discovery failure or cancellation settles it too.
4. **Sticky reading**: clear the unread badge when a session is opened, but keep its row eligible to bypass the history
   cap until the user switches away.
5. **Per-workspace display cap (`N = 5`)**: show the current session and sessions that are waiting, working, unread,
   or pinned, plus up to the **5** most recent remaining sessions. Use the `… +K more` row to expand the history
   without letting one repository with hundreds of sessions crowd out the others by default. Full history remains
   searchable via `Ctrl+K`.

## 6. TUI layout, widgets, and keybindings

### 6.1 Layout structure (`zettcode-tui` `HBox` + `VBox`)

```text
+-----------------------------------------------------------------------------+
| HeaderBar (workspace · session title · harness/model · bg summary [2⚡ 1!]) |
+-----------------------------------------------------------------------------+
| Rule                                                                        |
+-------------------------+---------------------------------------------------+
| WorkspaceSidebar (28c)  | MainPane (flex=1)                                 |
|                         |                                                   |
| ▾ zettcode          [+] |  TranscriptView (active session transcript)       |
|   ⚡ fix-tui-layout     |                                                   |
|   ● add-tests   [codex] |  ...                                              |
|   ○ refactor            |---------------------------------------------------|
| ▾ my-web-app        [+] |  TaskPanel / ApprovalPanel / QuestionPanel        |
|   ! migrate-db [claude] |  Flash / Completions / Steering / FollowUps       |
|   ○ api-docs            |  Composer (per-session draft)                     |
| ▸ empty-repo        [+] |                                                   |
| [+ Add workspace]       |                                                   |
+-------------------------+---------------------------------------------------+
| StatusBar (^B sidebar · ^N new · Alt+1..9 switch · ^K search · ^C cancel)   |
+-----------------------------------------------------------------------------+
```

- **Framework boundary**: `zettcode-tui` receives only generic primitives if needed (for example, a vertical `VRule`
  widget alongside `Rule`). All workspace/session semantics live in `zettcode-app`.
- **Hidden by default with on-screen discovery**: running `zettcode` starts with the sidebar collapsed (`width = 0`),
  preserving the clean single-column terminal experience. Users discover and open it via two on-screen cues:
  - **Welcome banner** (`app/ui/widgets/welcome.py`): adds `^B sidebar` alongside `/help commands  ·  /resume sessions`.
  - **Status bar & header** (`app/ui/bars.py`): while the sidebar is collapsed, includes `^B sidebar` in the rotating
    right-hand shortcut slot, and when multiple sessions exist or background runs are active, keeps a compact status
    pill in the header/status bar (e.g., `[2⚡ 1! · ^B]`).
- **Shortcut strip**: while the sidebar is shown with its footer on screen, no interactive page covers it, and focus
  is in the composer/main pane, the lower-left footer carries the shortcuts on a subtle keycap-styled `surface` dock
  and the status line's right-hand keys slot yields to it (other plugin segments on that side still show). The first
  footer row keeps the focus toggle and previous/next session keys fixed (formatted from the active keybinds,
  progressively compacting long modifier prefixes and labels so both keys and labels stay readable at the default
  28-column width); the second row holds each remaining enriched contextual hint (including `Ctrl+T thinking`,
  `Ctrl+V paste img`, `/keybinds rebind`, `/help commands`) calmly for 3.6 s with a semantic leading glyph and a
  clickable right-aligned `1/N ›` pager, then transitions via a brief 0.28 s eased slide-fade with grapheme-safe edge
  blending. The 60fps animation token is held only during the brief transition (using a single deduplicated timer
  during holds so idle wakeups stay near zero); hovering lifts the row background, brightens the pager, shows a
  pointer cursor, and pauses the cycle (snapping mid-transition cleanly to the settled hint); clicking the flow row
  steps to the next hint without stealing composer focus (including under reduced motion and multi-urgent states);
  covering pages or window blur pause without losing phase; and hint-list edits preserve the current phase. The
  `interrupt` hint while busy is omitted from the sidebar footer's flow (the transcript wait row still shows it, and
  the status-line keys slot shows it only when the footer does not own the shortcuts), so the working flow is the idle
  flow minus the unavailable exit hint and never gains an interrupt tip; `next alert` on pending approval/unread still
  preempts the flow immediately in the warning tone (including in single-row footers and when compacted) while
  pausing the regular phase. Reduced
  motion steps cleanly between whole hints instead. Narrow sidebars compact verbose hints monotonically rather than
  dropping them, drop labels before keys on the fixed row, rescue any overflow pinned key into the flow, and a short
  sidebar uses one row that keeps the fixed prefix complete before appending one fitting hint. Focusing the sidebar
  switches the footer to context-aware sidebar keys (adapting to session vs. workspace rows so `i rename` fits at 28
  columns and the exit key survives at 18 columns) and returns the rotating hint to the status line.
- **Responsive width**: when opened (`Ctrl+B`, or an optional `--sidebar` CLI flag), the sidebar defaults to `26–30`
  columns + `1` column `VRule`; automatically collapses if terminal width drops below `96` columns.

### 6.2 Mixed session row anatomy

Each session row in `WorkspaceSidebar` renders within ~26–28 columns:

- **Col 0–1**: state glyph (`⚡` / spinner for `working`, `!` warning color for approval/question, `●` accent/green for
  `unread`, `▸` or `•` for current active, `○` muted for idle/unloaded).
- **Middle (flex)**: truncated session title (`truncate(..., ELLIPSIS)`).
- **Trailing tag (optional/compact)**: short harness marker when non-native (e.g., `[cx]` / `[cl]` / `[ag]` or
  `codex` / `claude` / `agy` when width permits), plus subtle color distinction.

Collapsed workspace headers still show live rollup badges on the right, e.g. `▸ my-web-app  2⚡ 1!`.

### 6.3 Keyboard & mouse ergonomics

- **Mouse (`MouseEvent`)**: click workspace row to collapse/expand; click `[+]` to immediately open a blank draft
  session in that workspace (inheriting that workspace's or the global default harness/model, switchable via
  `/harness` or `/model` before sending the first prompt); click any session row to switch; wheel scrolls the sidebar
  independently of `TranscriptView`.
- **Keyboard**:
  - `Ctrl+\` / `Alt+S`: toggle sidebar visibility or move focus between `Composer` and `WorkspaceSidebar`.
  - Inside `WorkspaceSidebar`: `↑/↓` move, `←/→` collapse/expand workspace, `Enter` activate session and return focus
    to `Composer`, `n` new blank draft session in current workspace, `p` pin/unpin workspace or session, `x` close/hide
    the session tab from the active sidebar list (never deleting the persisted conversation on disk; if the session
    is currently `working`, prompt for confirmation before cancelling its active turn).
  - Global fast-switch (without leaving `Composer`): `Ctrl+Shift+←/→` previous/next session, `Ctrl+X [` / `Ctrl+X ]`
    fallback previous/next, `Ctrl+X k` quick switcher, `Ctrl+X n` new blank draft session in the active workspace,
    and `Ctrl+X !` jump directly to the next session in Tier 0 `waiting_approval`/`waiting_question`, or Tier 2
    `unread`. Every shortcut can be rebound or unbound from `/keybinds`.
  - `Ctrl+C`: cancels **only** the active session's running turn (does not disturb background sessions).
  - `Ctrl+D` / TUI exit: if any session is `working`, `starting`, or waiting on approval, show a confirmation prompt
    before gracefully cancelling all running worker turns, flushing/saving history, and shutting down the subprocess
    pool.

## 7. Persistence (`~/.zettcode/workspaces.json`)

Persist workspace workbench metadata separately from conversation logs:

- `workspaces`: ordered/pinned directories, `collapsed: bool`, `added_at`, optional `default_harness` /
  `default_model`, `show_all_history: bool`.
- `sidebar_width: int` (note: `sidebar_visible` always starts `False` on `zettcode` launch unless `--sidebar` or an
  explicit config opt-in is passed).
- `recent_session_keys`: MRU list so opening the sidebar restores workspace ordering and highlights recent sessions as
  `unloaded` stubs ready for one-click lazy resume.

Session transcripts themselves remain in their existing stores (`SessionStore` for native sessions and
`ExternalHistory` / vendor stores for external harnesses), discovered via `SessionTree`
(`packages/zettcode-sdk/src/zettcode/sdk/session_tree.py`).

## 8. Phased implementation plan

1. **Phase 1 — Server slot addressing & `WorkspaceWorkerPool`**:
   - Extend `zettcode-server` routes (`/prompts`, `/runs/{approvals,questions,steer,cancel}`, `/runs/state`) to accept
     explicit `session_id` targeting across `Runner` slots.
   - Build `WorkspaceWorkerPool` (async JSON-RPC stdio client manager keyed by normalized `Path`) with unit tests.
2. **Phase 2 — `SessionDriver` ABC & `TuiSessionState` pool**:
   - Define `SessionDriver` ABC, `LocalClientDriver` (preserving today's zero-overhead primary `cwd` launch),
     `NativeServerDriver`, and `ExternalHarnessDriver` (wrapping `ForegroundSession`).
   - Refactor `ZettCodeApp` / `ShellState` to hold `WorkbenchState`, per-session `Transcript` / draft / scroll / pending
     panels, and non-blocking background projection.
   - Implement Tier 0–4 session sorting, workspace sorting, and row-anchoring anti-jitter behavior with deterministic
     unit tests.
3. **Phase 3 — `WorkspaceSidebar` UI & persistence**:
   - Add `VRule` (if needed in `zettcode-tui`) and `WorkspaceSidebar` in `zettcode-app`, wired lazily into an `HBox`
     root layout (collapsed by default on launch with `^B sidebar` hints), responsive collapse, mouse interaction,
     `Ctrl+\` / `Ctrl+X` chord / `Ctrl+Shift+←/→` bindings, and `workspaces.json` persistence.
4. **Phase 4 — Verification, startup budget & invariants**:
   - Headless `Harness` tests covering concurrent native + external turns, background approval non-interruption,
     row-anchoring anti-jitter while navigating, and golden layout snapshots.
   - Benchmark `uv run python -m perf.startup --pty` and `uv run python -m perf.imports` against `main` to confirm
     zero time-to-first-frame or import regression.
   - Update `docs/internal/invariants.md` only as each concrete rule and its pinning test land.

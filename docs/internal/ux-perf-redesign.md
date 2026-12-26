# TUI Visual Craft & End-to-End Performance Overhaul

> **Base commit:** `7df5abee8` (immediately after PR #523: viewport-first lazy transcript reflow and low-latency TUI interactions).
> **Delivery:** Implemented across four isolated worktrees (`wave1-perf-runtime`, `wave2-ui-core`, `wave3-perf-engine`, `wave4-ui-polish`) and integrated into a single cohesive pull request to conserve CI capacity while keeping each concern cleanly separated.

---

## 1. Design Goals & Principles

1. **Elevate ZettCode's own visual identity rather than fighting it.**
   ZettCode's terminal UI already establishes a calm, editorial-terminal restraint rooted in Everforest (`background=None` on default `DARK`/`LIGHT` so the user's terminal profile shows through; named themes paint their own page cleanly). Every visual upgrade brings the rest of the shell up to the craft bar already set by `ConfirmDialog`, `EffortPage`, and `RightSidebarContainer`, while preserving deliberate design invariants (such as code blocks keeping `background=None`, exact right-margin breathing room, and boot-frame semantic styling parity).
2. **Never block the event loop.**
   No synchronous `git` subprocesses, unbounded file walks, or redundant SQLite opens during `render()` or idle polling. Use stale-while-revalidate background tasks with clean cancellation and synchronous fallbacks when no event loop is running.
3. **Pay only for what changed.**
   Eliminate 60 FPS idle repaint burn (`Toast`, `flash()`, resting `effort="ultra"`), reuse double-buffered canvases, batch PyO3 FFI calls per line in `_tui_core`, keep streaming/tool hot paths O(1), and defer heavy regex compilation until first use.
4. **Keep every contract honest.**
   Python 3.10+ compatible syntax only, ABCs for internal interfaces, zero regression across all 38 workspace packages, and regenerated brand/screen preview SVGs matching the live widgets bit-for-bit.

---

## 2. Four-Wave Architecture & Implementation

### Wave 1 — Async I/O, Zero Idle CPU Burn & Streaming/Console Hot Paths

| Area | Root Cause | Implementation | Key Files |
|---|---|---|---|
| **Non-blocking `git-status`** | `GitStatusCache.get()` ran up to 3 synchronous `git` subprocesses + untracked file reads inside `TuiApp.render()` every 2 s (30–250 ms stalls, up to 1.5 s). | Added stale-while-revalidate async refresh in `GitStatusCache.get(..., on_ready=...)` using a single coalesced `asyncio.to_thread` task when an event loop is running (keeping sync fallback without a loop), notifying the shell via `HOST_LINK` (`CommandHost.request_layout()`). | `packages/zettcode-git-status/src/zettcode/git_status/status.py`, `plugin.py` |
| **Timer-driven `Toast` & `flash()`** | `Toast` registered a continuous `scheduler.animate()` token for 3 s and `on_tick()` returned `None`; `ZettCodeRoot.on_tick()` called `settle_flash() -> app.invalidate()` on every frame for 1.5 s (60 FPS full-screen repaints for static notices). | Replaced continuous polling with one-shot `loop.call_later(duration, ...)` timers cancelled on unmount/close; `Toast.on_tick()` and `settle_flash()` return `False` while waiting and `True` only on expiry (preserving deterministic headless clock tests). | `packages/zettcode-tui/src/zettcode/tui/widgets/toast.py`, `packages/zettcode-app/src/zettcode/app/ui/app.py`, `widgets/root.py` |
| **Throttled resting `ultra` breath** | `ZettCodeRoot.on_tick()` returned `True` on every tick while `effort="ultra"` rested, burning idle CPU at up to 60 FPS. | Quantized `on_tick()` repaint gating to 5 Hz (`200 ms` steps via `_last_ultra_step`) while keeping `_breathe_ultra()` exact on demand, cutting idle `ultra` repaints by ~12× with smooth motion and identical SVG output. | `packages/zettcode-app/src/zettcode/app/ui/widgets/root.py` |
| **Stat-gated Inbox polling** | `InboxStore.pending_count()` opened SQLite and ran 2 queries every 2 s even when the DB never changed. | Cached `(db_mtime_ns, db_size, wal_mtime_ns, wal_size)` in `InboxStore._stat_key()`, returning cached counts in O(1) with zero SQLite opens when unchanged. | `packages/zettcode-app/src/zettcode/app/operator_inbox.py` |
| **Streaming hot-path fixes** | `complete_thinking()` reverse-scanned `entries` on every `TextDelta`; `advance_frame()` & `finish_running_rows()` called `_touch(index)` without `in_place=True` (defeating PR #523's exact in-place fast path); unclosed fenced code blocks re-parsed and re-wrapped all lines on every frame (O(L²)). | Tracked `_open_thinking` in O(1) on `EntryLog`; passed `in_place=True` in `TurnMixin.advance_frame()` and `finish_running_rows()`; added incremental open-fence line & wrap caching (`_open_fence` / `_wrapped_fence`) in `Markdown._sync()` with exact fresh-parse parity. | `packages/zettcode-app/src/zettcode/app/agent/conversation/transcript/log.py`, `stream.py`, `turn.py`, `packages/zettcode-tui/src/zettcode/tui/widgets/markdown.py` |
| **Fast `AnsiBuffer` & `ConsolePanel`** | Per-character Python loop in `AnsiBuffer.write()`, O(N) `del lines[0]` at 5,000-line cap, and full 5,000-line re-wrap on every `ConsolePanel.render()`. | Switched `AnsiBuffer.lines` to `collections.deque` (`popleft()`), batched printable runs via `_PRINTABLE_RUN` + `AnsiLine.put_run()`, cached `AnsiLine.rows(width)` by line version, and skipped `_furthest()` when `offset == 0`. | `packages/zettcode-tui/src/zettcode/tui/render/ansi.py`, `packages/zettcode-tui/src/zettcode/tui/widgets/console.py` |

---

### Wave 2 — Core UI Visual Craft, Contrast & Conversation Hierarchy

| Area | Improvement | Key Files |
|---|---|---|
| **Contrast & Light-mode fixes** | Fixed unreadable dark-mode `#b4befe` inheritance on `LIGHT.tools.web_search` & `ask_user` (plus TOML fallback to `search`/`plan`); gave `LIGHT` a distinct surface ladder (`surface="#f2f4f0"`, `surface_alt="#e6eae4"`); replaced low-contrast `theme.muted` on `theme.selection` rows with `blend(theme.subtle, theme.text, 0.5)` across `ListView`, `CompletionPopup`, and `FollowUpQueue`; fixed `_flash_line()` so `level="error"` paints a crisp `✕` error-tinted pill and `level="warning"` paints an amber warning pill instead of falling through to green. | `packages/zettcode-tui/src/zettcode/tui/core/theme.py`, `theme_file.py`, `widgets/list.py`, `widgets/completion.py`, `packages/zettcode-app/src/zettcode/app/ui/app.py`, `widgets/follow_up.py` |
| **Semantic Header & Status Bar** | Wired restrained semantic typography into builtin `ShellRows` and `boot_tree()` (sharing the same part palette and cell-for-cell swap parity at standard boot widths): brand mark `◈` in bold `accent`, title in `text`, `@handle` in `tools.message`, model in `subtle`, high/ultra effort in `heat_colour()`, busy/ready dot in `accent_bright`/`accent`, `full`/`bypass` permission in bold `warning`, cache % in `cache_colour()`, context % in `context_colour()` (warning ≥60%, bold error ≥80%), shortcut key in `accent_bright`. Fixed `StatusBar._tint()` so styled spans inherit `StatusBar(surface=True)` background without punching holes. | `packages/zettcode-app/src/zettcode/app/ui/bars.py`, `boot.py`, `packages/zettcode-tui/src/zettcode/tui/widgets/status.py` |
| **Composer, Queues & `CompletionPopup`** | Made `TextArea` prompt focus-aware (`theme.focus` bold when focused, `theme.muted` when blurred) and added a quiet overflow indicator (`3/11 ↑↓`) on long scrolled drafts; added soft tactile tinted backgrounds to paste/image chips and `@file` mentions in `Composer`; elevated `CompletionPopup` onto `theme.surface` and rendered `CompletionItem.current` (`✓`); inset `SteeringQueue`/`FollowUpQueue` badges by `CONTENT_RIGHT_MARGIN` with subtle pill tinting. | `packages/zettcode-tui/src/zettcode/tui/widgets/textarea.py`, `widgets/completion.py`, `packages/zettcode-app/src/zettcode/app/ui/widgets/composer.py`, `steering.py`, `follow_up.py` |
| **Markdown, Presenters & Diff parity** | Differentiated Markdown headings (H1 bold `text`, H2 bold `accent_bright`, H3–H6 bold `subtle`) while preserving `background=None` on code; calmed settled `ThinkingPresenter` headers to `theme.subtle` (`accent_bright` while running); gave `external` relays distinct `tools.subagent` teal; aligned `DiffView` with `FileChangePresenter` using calm full-row `addition_fill`/`deletion_fill` bands without harsh full-line bolding. | `packages/zettcode-tui/src/zettcode/tui/widgets/markdown.py`, `widgets/diff.py`, `packages/zettcode-presenters/src/zettcode/presenters/presenters.py` |

---

### Wave 3 — Render Engine, Rust `_tui_core`, Cold-Start & Discovery

| Area | Improvement | Key Files |
|---|---|---|
| **Rust `_tui_core` throughput** | Added `RustCanvas.clear()`, `copy_from()`, `blit_rect()`, and batched `draw_spans()` (single FFI crossing + single `STYLES.read()` lock per line, with `_rust_id` cached on interned `Style` instances); added a `GLYPHS.read()` fast path before taking a write lock on non-ASCII/CJK glyphs. Pre-compiled `_WORD_SPLIT`, added tab-free fast path in `expand_tabs()`, and lazily cached `TextLine.text`. | `packages/zettcode-tui/src/zettcode/tui/render/_rust_core/src/lib.rs`, `canvas.py`, `style.py`, `text.py` |
| **Double-buffered Canvas & loop hygiene** | Reused double-buffered `Canvas` objects across frames in `TuiApp.render()`, eliminated per-iteration `asyncio.ensure_future(wakeup.wait())` task churn in `TerminalRunner.wait_for_work()`, and deduplicated `BotTasksWidget._update_hover` invalidations by hovered target identity rather than raw `(x, y)` cells. | `packages/zettcode-tui/src/zettcode/tui/core/app.py`, `runner.py`, `packages/zettcode-bots/src/zettcode/bots/panel.py` |
| **Cold start, O(1) tools & disk discovery** | Compiled `code.py` language scanners lazily on first highlight (0 regexes compiled at import); parsed `config.toml` once before boot frame 1 via `labels.read_boot_settings()`; lowered `session_core.MIN_RUST_BYTES` from `2 MiB` to `64 KiB`; indexed open tool rows by `call_id` (`EntryLog._tools_by_call_id`) for O(1) `complete_tool`/`restate_tool`; switched `discover_disk_sessions()` to single-pass `os.scandir()` + O(1) workspace-key lookup in `discover_workspace_sessions()` and raised `_ROWS_MODEL_TTL` to `60.0 s`. | `packages/zettcode-tui/src/zettcode/tui/render/code.py`, `packages/zettcode-presenters/src/zettcode/presenters/labels.py`, `packages/zettcode/src/zettcode/cli.py`, `packages/zettcode-engine/src/zettcode/engine/storage/session_core.py`, `packages/zettcode-app/src/zettcode/app/agent/conversation/transcript/log.py`, `stream.py`, `workbench.py`, `widgets/workspace_sidebar.py` |

---

### Wave 4 — Unified Chrome, Scrolled-Up Scrollbar, Sidebar Focus & Welcome Polish

| Area | Improvement | Key Files |
|---|---|---|
| **Unified rounded chrome & bottom-drawer top edge** | Unified `Border`, `TaskPanel`, and `Toast` onto rounded `╭─╮` / `╰─╯` corners (with `Border` and `Toast` filled on `theme.surface`, fixing `Border` clearing with `DEFAULT_STYLE` and `Toast` painting transparently). Added a crisp 1-row `theme.border` top hairline and bold `accent_bright` keycap footer to `ListPage` so bottom drawers separate cleanly from user messages and match `EffortPage`/`ConfirmDialog`. | `packages/zettcode-tui/src/zettcode/tui/layout/spacing.py`, `widgets/tasks.py`, `widgets/toast.py`, `widgets/list_page.py` |
| **Quiet scrolled-up scrollbar & hover micro-interactions** | Added a whisper-quiet 1-cell scrollbar (`│` / `┃`) in `TranscriptView`'s reserved right margin **only while scrolled up** (skipping the return-badge row so the live tail stays completely uncluttered), with full click-to-jump and thumb drag support and hover highlight on the return-to-bottom badge. Terminal hover tracking (`DECSET 1003h`) activates while scrolled up or when a sidebar is open — providing `pointer` cursor feedback on the badge, scrollbar, and foldable tool/thinking headers during those modes — and is released at the live tail when both sidebars are hidden to avoid idle mouse-motion wakeups. | `packages/zettcode-app/src/zettcode/app/ui/widgets/transcript.py`, `workbench_mixin.py`, `app.py` |
| **Left sidebar focus parity & layer separation** | Matched `WorkspaceSidebar._paint_header()` to `RightSidebarContainer`'s focused header (`▌` accent bar + `blend(surface_alt, accent, 0.24)` fill when focused) and separated the active session row (`blend(surface, accent, 0.12)`) from workspace group rows (`theme.surface`). | `packages/zettcode-app/src/zettcode/app/ui/widgets/workspace_sidebar.py` |
| **Welcome keycaps & disclosure chevrons** | Highlighted shortcut keycaps (`Shift+Tab`, `Ctrl+\`, `Ctrl+X k`) in `accent_bright` alongside `accent` slash commands (`/help`) in `WelcomePresenter`, and lifted tool disclosure chevrons (`▸`/`▾`) from `theme.muted` to `theme.subtle`. | `packages/zettcode-presenters/src/zettcode/presenters/presenters.py` |

---

## 3. Measured Results (Before vs. After on `main` `7df5abee8`)

Benchmarked on macOS arm64 (Python 3.14, release `_tui_core.abi3.so`):

| Scenario | Before (`7df5abee8`) | After (4 Waves Integrated) | Improvement |
|---|---:|---:|---|
| Stream 200-line open Python code fence (`Markdown.lines(80)` per line) | `122.08 ms` | **`20.76 ms`** | **5.9× faster** (O(1)/line) |
| `AnsiBuffer.write()` ingest 10,000 ANSI-coloured lines (5,000-line cap) | `109.81 ms` | **`35.69 ms`** | **3.1× faster** (O(1) rotation + batch runs) |
| `ConsolePanel.render()` with 5,000-line scrollback @ 120×40 | `0.792 ms` | **`0.281 ms`** | **2.8× faster** (cached wrap + skip `_furthest` at tail) |
| `Canvas.draw_spans()` 40 lines × 8 styled spans incl. CJK (Rust `_tui_core`) | `0.057 ms` | **`0.040 ms`** | **30% faster** (1 FFI/line + read-first glyph lock) |
| `GitStatusPlugin.render()` when git takes 80–1,500 ms (live loop) | `80–1,500 ms` stall | **`< 0.1 ms`** | **Zero UI blocking** (stale-while-revalidate) |
| `Toast` (3 s) & `flash()` (1.5 s) repaint frames | ~90–180 full repaints | **2 frames** (show + hide) | **~98% fewer repaints** |
| Resting `effort="ultra"` idle tick cadence | up to 60 FPS | **5 FPS** (200 ms steps) | **~12× lower idle CPU** |
| `InboxStore.pending_count()` on unchanged DB (every 2 s) | SQLite open + 2 queries | **0 SQLite opens** | **Stat-gated O(1)** |
| `code.py` language scanners compiled at module import | 35+ regexes | **0 regexes** | **Lazy on first language use** |
| `config.toml` parses before boot frame 1 | 4 parses | **1 parse** | **4× fewer pre-frame reads** |
| Native Rust session parser threshold (`MIN_RUST_BYTES`) | `2 MiB` | **`64 KiB`** | Everyday sessions accelerated |

---

## 4. Verification Summary

- **Rust `_tui_core`**: `cargo test --no-default-features` (3/3 passed) + `make -C packages/zettcode-tui rust` + `test_rust_core.py` full Rust/Python parity.
- **Lint & Types**: `ruff format --check`, `ruff check`, and `mypy` (542 source files) — zero errors.
- **Brand & Screen Assets**: Regenerated `docs/public/terminal.svg` and `docs/public/screens/*.svg`; `test_docs.py` (33/33) and `test_golden.py` (11/11) green.
- **Full Workspace Suite**: `make check-all` across all 38 Python packages and all JS/TS clients + adversarial multi-round review (`DeepSeek V4.1 Flash`, `ultra` effort).

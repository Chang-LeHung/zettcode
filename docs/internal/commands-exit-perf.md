# Slash-Command Latency, Millisecond Exit, Inline Scroll & TLS Reliability

> **Landed in:** PR #537 (`a32616d3c`..`546f4897d`, immediately after `v0.7.1`).
> **Companion doc:** See [`ux-perf-redesign.md`](ux-perf-redesign.md) for the earlier render-engine, Rust `_tui_core`, streaming, and visual craft overhaul.

---

## 1. Methodology & Perf Infrastructure

Every optimization in PR #537 followed a strict measure-first loop rather than speculative tuning:

1. **Repeatable microbenchmarks (`packages/zettcode/perf/commands.py`, `make perf-commands`)**:
   Covers the interactive hot paths of `/context` (warm measure, scroll, compaction knob slide), `/hub` (60-row 1s tick, cursor scroll), `/plugins` (cold & warm catalog discovery), `/rewind` (preview height jitter count across 40 short/long prompts), and expanded inline tool wheel scrolling (20-tick trackpad burst latency & row travel).
2. **Realistic loaded-app exit benchmark (`packages/zettcode/perf/exit.py`)**:
   Measures teardown after prolonged use with simulated slow `git status` (1.5 s), workspace file walks, inbox SQLite polling, and warmed SDKs — reproducing the real post-use exit hang that synthetic clean-start benchmarks missed.
3. **Real-workspace end-to-end command open profiling**:
   Measured every slash command's real open latency against a heavy workspace (**216 recorded daemons, 195 workspaces, 33 MB conversation JSONL**), ranking commands by p50/p95 wall time so cold/warm entry bottlenecks received the same rigor as per-frame rendering.

### Running the benchmarks

```bash
make perf-commands                    # /context, /hub, /plugins, /rewind, inline wheel
uv run python -m perf.exit            # loaded-app post-use exit latency
```

---

## 2. Five Optimization Pillars

### Pillar 1 — Instant Progressive Open for All Slow Slash Commands

On heavy workspaces, synchronous or full-await disk/broker reads blocked the UI for 100–500+ ms before any panel appeared.

| Command | Bottleneck | Solution | Key Files |
|---|---|---|---|
| `/hub` | Serial `list_daemons`, `sessions.list`, and `_recent_graph` reads (141–500+ ms). | Parallelized reads in `HubCommand._read()`, cached last `HubData` per `me_id`, added 60 ms fast-wait (`asyncio.wait`) opening cached or skeleton data immediately, hydrated in-place with monotonic `read_at` guard, and re-triggered History load if the user switched tabs mid-load. | `packages/zettcode-commands/src/zettcode/commands/hub.py` |
| `/context` | Cold measurement on 33 MB transcripts took 98–190 ms. | Offloaded measurement off the event loop, added 60 ms fast-wait opening immediately with live `measured_context_tokens`, hydrated exact shares in-place via `ContextPage.set_report()`, guarded screen-stack top before auto-closing on empty sessions, and surfaced late load errors via transcript notice. | `packages/zettcode-commands/src/zettcode/commands/context.py`, `context_page.py` |
| `/tree` | Scanning 195 workspaces took 328 ms cold / 78 ms warm. | Cached `SessionTree` per session ID, opened within 60 ms (cached or loading placeholder), and updated in-place via `SessionTreePage.set_tree()` preserving selection and scroll offset. When a foreground turn is active and no cache exists yet, awaits `load_task` so an empty loading modal never blocks/auto-denies an incoming approval. | `packages/zettcode-app/src/zettcode/app/plugins/tree.py`, `packages/zettcode-app/src/zettcode/app/ui/widgets/session_tree.py` |
| `/usage`, `/usage all`, `/usage workspaces` | Cross-workspace global ledger scan over 195 workspaces took 320 ms. | Keyed local and global ledger caches by workspace/host scope, applied 60 ms fast-wait for both local warm refreshes and global tabs, and hydrated fresh ledgers in-place via `UsagePage.set_ledger()` / `set_global_ledger()`. | `packages/zettcode-commands/src/zettcode/commands/usage.py`, `usage_page.py` |
| `/resume` | `session_stats()` added ~58 ms before `SessionsPage` appeared. | Parallelized `sessions.list` + `read_external`, applied 60 ms fast-wait on `session_stats`, opened immediately, and filled counts in-place via `SessionsPage.set_stats()`. | `packages/zettcode-commands/src/zettcode/commands/handlers.py`, `sessions_page.py` |
| `/bot connect` | Synchronous `BotConnectionsPage` construction + duplicate `on_mount()` reload blocked the loop. | Kept `host.ensure_bot_hosted` on the loop, moved page hydration to `asyncio.to_thread(..., ensure_hosted=False)`, and guarded `on_mount()` with `self._hydrated` to skip duplicate sync reads. | `packages/zettcode-bots/src/zettcode/bots/tui_plugin.py`, `connections_page.py` |

**Unified cancellation discipline:** Every progressive page tracks both its wrapper task and the underlying `load_task` (`attach_loader(*tasks)` / `attach_bg_tasks()`), cancels all of them on `on_unmount()`, and attaches a `_consume_exception` done callback so early dismissal never logs `Task exception was never retrieved`.

---

### Pillar 2 — TUI Occlusion Culling, Widget Caching, Inline Scroll & Zero-Jitter `/rewind`

| Area | Root Cause | Solution | Key Files |
|---|---|---|---|
| **Opaque full-screen occlusion culling** | Full-screen overlays (`/context`, `/hub`, `/usage`, `/tree`) still re-rendered the entire occluded base transcript behind them on every frame. | Added `Screen.opaque` / `Widget.opaque = True` and `TuiApp._visible_screens()`. `render()` paints only from the topmost opaque full-screen overlay upward, while `tick()` still ticks all screens so timers settle cleanly. | `packages/zettcode-tui/src/zettcode/tui/core/screen.py`, `app.py`, `packages/zettcode-tui/tests/test_opaque_culling.py` |
| **`ListView` span & style cache** | Rebuilt `Span` tuples and row `Style` instances on every row paint during scrolling and 1s ticks. | Added bounded `_PARTS_SPAN_CACHE` (with `TypeError` guard for unhashable part keys) and hoisted row styles out of per-item loops. | `packages/zettcode-tui/src/zettcode/tui/widgets/list.py` |
| **Inline tool wheel scroll & image sizing** | Rapid trackpad wheel bursts jumped 60 rows/frame (skipping middle output) and re-rendered full tool bodies per notch; `read` image previews opened overly tall. | Cached settled expanded body lines in `ToolPresenter` (`_SETTLED_BODY_CACHE`, bypassing picture previews), added `wheel_speed` fractional accumulation + `<= 6` rows/frame clamp in `TranscriptView._handle_tool_wheel`, and tightened `fit_image_box` default (~30% height) and enlarged (~50% height) buckets while preserving aspect ratio. | `packages/zettcode-presenters/src/zettcode/presenters/presenters.py`, `packages/zettcode-app/src/zettcode/app/ui/widgets/transcript.py`, `packages/zettcode-tui/src/zettcode/tui/render/image.py` |
| **Zero-jitter `/rewind`** | Preview band height varied with the highlighted prompt's wrapped line count, shifting the prompt list up and down on every cursor move (40/40 height jumps). | Fixed `_preview_slot` strictly from panel geometry (independent of prompt text length), stabilized `_earlier()` demand-fill anchoring, and smoothed wheel steps. | `packages/zettcode-commands/src/zettcode/commands/rewind.py`, `packages/zettcode-commands/tests/test_command_panels_polish.py` |

---

### Pillar 3 — Per-Command Algorithm, Disk I/O & Warm-Up Optimizations

| Command | Root Cause | Solution | Key Files |
|---|---|---|---|
| `/plugins` | Accessing `importlib.metadata.PathDistribution.name` opens and email-parses `.dist-info/METADATA` on every call; `catalog()` ran synchronously on the event loop. | Cached `installed_entry_points` (holding a strong callable reference) and keyed `_summary`/`_distribution` caches by `str(dist._path)` without touching `dist.name`; offloaded `catalog()` to a worker thread (**176×** warm speedup). | `packages/zettcode-engine/src/zettcode/engine/plugins/loader.py`, `switches.py` |
| `/context` | `count_message`/`_count_tool` ran `json.dumps` before checking token cache; `Tokenizer.prepare()` had a startup race; `ContextPage` rebuilt lines/styles/rail on every scroll and slider animation frame; lazy command modules weren't warmed. | Checked cache before `json.dumps`, fixed `Tokenizer.prepare()` race, added `RLock`-guarded report cache with strong refs in `ContextExtension`, added Phase-2 `ImportPipeline` post-ready warming for command/storage modules, and cached `ContextPage.lines()`, `style_of()`, and compaction rail styles (**12.4×** knob slide, **4.3×** scroll). | `packages/zettcode-engine/src/zettcode/engine/agent/context.py`, `extensions/context.py`, `pipeline.py`, `packages/zettcode-commands/src/zettcode/commands/context_page.py` |
| `/hub` | 1s refresh rebuilt tables twice; `_TableView.has_overflow`, `_selected_overflow_fields`, `_tab_items`, and per-row `parts(theme)` recomputed on every paint. | Eliminated double rebuild on 1s ticks and cached overflow metadata, tab items, and tuple `parts(theme)` (**2.4–2.5×**). | `packages/zettcode-commands/src/zettcode/commands/hub.py` |
| `/monitor` | Re-read entire JSONL call log from byte 0 (`O(N)`) on every count. | Added inode (`st_ino`) + newline-bounded incremental byte-offset tracking (`O(Δ)`), resetting automatically on truncation/replacement. | `packages/zettcode-monitor/src/zettcode/monitor/recorder.py`, `tests/test_recorder_count.py` |
| `/config`, `/export` | Repeated TOML parses on unchanged `config.toml`; synchronous export read/render/write on the event loop. | Added `(mtime_ns, size)` cache for `load_config` and offloaded `/export` I/O to `asyncio.to_thread`. | `packages/zettcode-app/src/zettcode/app/ui/providers.py`, `packages/zettcode-engine/src/zettcode/engine/agent/exports.py` |

---

### Pillar 4 — Millisecond Post-Use Exit Architecture (`~1,500+ ms → 18.6 ms`)

After extended use, exiting ZettCode occasionally stalled for 1.5–3+ seconds. Profiling exposed the real culprit:

1. **`loop.shutdown_default_executor()` stall**: `asyncio.run()` waits for every thread in the default `ThreadPoolExecutor` before exiting. Any background `asyncio.to_thread()` still blocked in `git status`, a workspace file walk, an inbox SQLite query, or empty-session pruning held the entire process open until it finished.
   - **Fix**: Moved all periodic/fire-and-forget background polls (`GitStatusCache`, `FileMentions.warm`, `OperatorInboxMixin._poll_pending_count`, `ZettCodeEngine` `prune_empty`) onto **daemon threads** (`threading.Thread(..., daemon=True)`).
2. **Serial unbounded teardown**: Shutdown previously awaited inbox, title, update, harness, broker, active turn, and workbench cleanup sequentially, each with long or unbounded timeouts.
   - **Fix**: Restored the terminal immediately before background teardown in `cli.launch()`, parallelized independent shutdown groups with bounded timeouts across `ZettCodeApp.stop_background()` (`_stopping` guard + `finally: self.collector.close()`), `BrokerClient.close()`, `BotsTuiPlugin`, `WorkspaceWorkerPool` (`finally: process.kill()` on cancellation), `_stop_workbench()`, and `OperatorInboxMixin`.
3. **POSIX stdin EOF busy-spin**: Fixed `AsyncInput._read_ready()` unregistering the reader immediately on `b""` EOF instead of spinning the selector.

---

### Pillar 5 — Broker Recovery & Client TLS Trust-Store Resolution

- **`/broker` command**: Added `/broker [status|restart|start|stop]` serialized by an `asyncio.Lock` and wired to `DaemonCompanions`, backed by thread-safe explicit `out`/`err` streams in `zettcode.broker.cli` (preserving 1-argument `stop(dir)`/`start(dir)` call compatibility when `out`/`err` are omitted), and updated disconnect notices to suggest `/broker restart`.
- **Unified TLS (`zettcode.engine.tls`)**: Added `client_ssl_context()` and `ws_ssl_kwargs(url)` resolving CA roots in priority order:
  1. Explicit `SSL_CERT_FILE` / `SSL_CERT_DIR` (honoring existing `SSL_CERT_DIR` even when OpenSSL lazily reports `x509_ca == 0`).
  2. `truststore.SSLContext` when installed (native Keychain / CryptoAPI on macOS/Windows; OpenSSL system store on Linux, augmented with Linux system CA bundles including `/etc/ssl/certs/ca-bundle.crt` + `certifi` when OpenSSL's compiled-in store loads zero CAs).
  3. `ssl.create_default_context()` with the same Linux system bundle + `certifi` probes when `truststore` is absent.
  Wired across all 5 `wss://` IM adapters (`wecom` ×2, `feishu`, `slack`, `discord`) and `update.ssl_context()`.

---

## 3. Benchmarks (Before vs. After)

### Real-Workspace Slash-Command Open Latency (216 daemons, 195 workspaces, 33 MB session)

| Slash Command | Before | After | Speedup |
|---|---:|---:|---:|
| `/tree` (cold, 195 workspaces) | `327.9 ms` | **`20.0 ms`** | **16.4×** |
| `/tree` (warm) | `78.0 ms` | **`15.5 ms`** | **5.0×** |
| `/usage all` / `/usage workspaces` (195 workspaces) | `319.9 ms` | **`33.8–34.8 ms`** | **9.5×** |
| `/hub` (cold / warm) | `141–500+ ms` | **`30.9 ms` / `15.7 ms`** | **9–30×** |
| `/context` (cold, 33 MB session) | `97.6–190 ms` | **`19.9 ms`** | **5–9.5×** |
| `/resume` | `110.0 ms` | **`56.8 ms`** | **1.9×** |
| `/usage` (local warm) | `19.4 ms` | **`16.9 ms`** | **1.15×** |
| `/config`, `/rewind`, `/broker status`, `/plugins`, `/model`, `/effort`, `/help` | — | **`0.02–6.9 ms`** | **Instant** |

*(Note: After Windows CI verification, the fast-wait ceiling was raised from `15 ms` to `60 ms` to cover ~4 Windows 15.6 ms clock ticks without placeholder flicker on fast workspaces; worst-case heavy-workspace open remains capped at `<= 60 ms`, well under the 100 ms human instant-perception threshold.)*

### Microbenchmarks (`make perf-commands` & `perf.exit`, 120×40, 200-turn transcript)

| Benchmark | Before | After | Speedup |
|---|---:|---:|---:|
| `plugins catalog (warm)` | `8.81 ms` | **`0.05 ms`** | **176×** |
| `loaded app exit (1.5 s git + mentions + warm)` | `~1,500+ ms` | **`18.6 ms`** | **~80×** |
| `inline wheel (20-tick burst)` | `86.59 ms` (60-row jump) | **`1.49 ms`** (6-row jump) | **58×** (0 skipped lines) |
| `context knob slide` | `1,022.2 µs/f` | **`82.4 µs/f`** | **12.4×** |
| `plugins catalog (cold)` | `8.75 ms` | **`1.49 ms`** | **5.9×** |
| `context scroll` | `388.4 µs/f` | **`90.6 µs/f`** | **4.3×** |
| `context measure (warm)` | `0.50 ms` | **`0.12 ms`** | **4.2×** (`<0.001 ms` report hit) |
| `hub cursor scroll (60 rows)` | `677.9 µs/f` | **`275.3 µs/f`** | **2.5×** |
| `hub 1s tick (60 rows)` | `604.5 µs/f` | **`253.5 µs/f`** | **2.4×** |
| `rewind height jumps` | `40 / 40 steps` | **`0 / 40 steps`** | **Zero jitter** |

---

## 4. Cross-Version Async & Platform Lessons (Rules for Future Work)

These rules were surfaced directly by multi-round adversarial reviews and the Python 3.10–3.15 × Linux/Windows CI matrix:

1. **Never use `asyncio.wait_for(asyncio.shield(task), timeout)` for fast-wait progressive loading.**
   On CPython 3.13+, cancelling `shield`'s outer future on timeout attaches `_log_on_exception` to the inner task, which logs raw tracebacks to stderr if the inner task later raises — even when another coroutine catches it. Use `done, _ = await asyncio.wait({task}, timeout=...)` plus a `_consume_exception` done callback and explicit cancellation on `on_unmount()`.
2. **Never put `asyncio.wait_for(future, timeout)` inside a `while True:` background poll loop targeting Python 3.10–3.11.**
   CPython 3.10/3.11 `wait_for` (bpo-42130, fixed in 3.12) swallows an outer `CancelledError` if `future.set_result()` lands on the same event-loop tick as `task.cancel()`, causing `_stop_*` teardown (`asyncio.gather`) to deadlock forever. Use `loop.call_later(timeout, _on_timeout)` + direct `await future` + an explicit stopping flag checked on loop entry and before sleep.
3. **Never place periodic/unbounded background polls on `asyncio.to_thread()`.**
   `asyncio.run()` joins the default executor on exit. Any poll that can outlive the user's quit (`git status`, directory scans, SQLite reads, session pruning) must run on a `daemon=True` thread and suppress `RuntimeError` from `loop.call_soon_threadsafe` once the loop has closed.
4. **Account for Windows's 15.625 ms timer quantum in fast-wait budgets.**
   A `15 ms` timeout on Windows can expire in `< 1 ms` on the next OS clock tick before a worker thread schedules, flashing placeholder UI on fast operations. Keep fast-wait budgets at `>= 50–60 ms` (`0.06 s`), which stays well under 100 ms human-instant perception while giving Windows 3–4 full ticks.
5. **Never touch `PathDistribution.name` inside hot loops.**
   `importlib.metadata.PathDistribution.name` reads and email-parses `.dist-info/METADATA` from disk on every access. Key metadata caches by `str(dist._path)` instead.
6. **Respect `test_structure.py` layering in `zettcode.app.ui.*`.**
   UI modules must not import `zettcode.engine.*` directly; use standard-library `threading.Thread(..., daemon=True)` rather than importing engine daemon helpers into `app/ui/`.

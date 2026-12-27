# External Harness (`claude-code` / `codex` / `agy`) Parity Audit & Roadmap

Internal engineering reference for aligning external harnesses with native ZettCode across foreground TUI
(primary & secondary workbench sessions) and background daemons.

## Shipped in Wave 1 (Stage 1 P0 + Core Stage 2)

| Item | Status | Summary |
|---|---|---|
| Secondary header isolation & context leak | **done** | `bars.py::_model_header_right()` prioritizes active secondary sessions over primary `_foreground_choice`; secondary external sessions no longer inherit primary native `effort` or `permission`. |
| Secondary `/codex` targeting | **done** | `ShellCommands.codex` and `codex_words` target the active visible session (primary or secondary draft) instead of mutating primary `_foreground_choice`. |
| Primary external approval/question timeout & parking | **done** | Raised foreground approval/question timeout from 60s to 300s (preserving fail-closed timeout contracts); unfocused primary approvals/questions park on the workbench session (`_park_primary_external_approval` / `_park_primary_external_question`) instead of auto-denying. |
| External foreground titles & rename | **done** | Added optional `title` to `ExternalHistory._Metadata` / `initialize()`, `ForegroundSession.create*` / `bind_efforts`, `rename_foreground_session()`, and `list_foreground_sessions()` / sidebar discovery; draft titles (primary & secondary) persist atomically on journal creation, and bound renames persist before updating UI (surfacing lock errors cleanly if a turn is active). |
| Secondary `/effort`, `/harness`, `/model`, `/resume`, `change_permission` | **done** | Wired `_workbench_external_effort` (`create_with_effort`, `use_effort`, `bind_efforts`, `draft_efforts`), async discovery for `/harness codex|agy` and model picker, external reload on `/resume <current-id>`, and external guard in `change_permission`. |
| Multimodal foreground images | **done** | Unlocked image attachment & `Prompt(text, images=...)` forwarding for non-`text_only` external harnesses (`claude-code`, `agy`) across primary & secondary foreground sessions plus replay decoding. |
| Discovery timeout alignment | **done** | `ExternalBackend.discover_models` and `discover_input` honor `max(_DISCOVERY_TIMEOUT, descriptor.startup_timeout)` so AGY's 45s cold start no longer times out at 8s. |
| External Daemon `context`/`window` persistence & `--result-file` | **done** | `ExternalUsage.to_wire()` / `from_wire()` preserve `context` and `window`; `ExternalDaemon` writes `options.result_file` on direct turns, records `sender_id`, guards `MODE_STEER` on `interrupt_timeout`, and `Daemons.delete` cleans up stopped external daemon journals (`foreground=False`). |
| Streaming journal write efficiency | **done** | `ExternalHistory.open_writer()` keeps a single open append handle across `read_external_turn()`, eliminating per-token open/seek/read/close syscalls while still flushing every record before `on_event` delivery. |
| Gateway AGY replies & compaction notes | **done** | `gateway/chat.py` recognizes AGY's `mcp_zettcode-<hash>_send_message` broker replies as `reply` bubbles and renders `COMPACTION` events as `note` items. |
| Adapter startup timeout & queue backpressure | **done** | `ClaudeHarness.open()` bounds `connect()` and `get_server_info()` by `CLAUDE_CODE.startup_timeout` and omits empty text blocks on image-only prompts; `AgyConversation` uses a coalescing bounded `_EventQueue` (coalescing adjacent text/reasoning chunks into a single slot so text streaming bursts do not grow the queue, while capping distinct non-coalescing events at 8,192 and failing closed with `QueueFull` if exceeded). |
| Secondary external parity polish | **done** | `ExternalSessionDriver` gates `on_preview` by `foreground_preview`, emits `TurnContext` footers, and secondary reloads restore `on_plan`. |

## Shipped in Wave 2 (Stage 2b & Core Stage 3)

| Item | Status | Summary |
|---|---|---|
| Primary foreground follow-up queueing | **done** | Submitting a prompt while an external foreground turn is running queues a follow-up (respecting `text_only` image guards), drains automatically after a successful turn, and holds follow-ups on cancel/failure — matching native follow-up behavior. |
| Local host commands on external foreground sessions | **done** | Unblocked `/title`, `/bash`, and `/usage` in `HOST_SHELL_COMMANDS` (with `/bash` and `/usage` allowed beside an active turn); `SessionMixin.rename_session` persists `/title` for both draft and bound primary external sessions, and `/bash` resolves workspace via `host.client.workspace`. |
| External daemon auto-title & Claude preview streaming | **done** | `ExternalDaemon._auto_title()` sets a concise first-prompt title when no explicit `--title`/`--name` was supplied; `serve_external()` enables `preview_text=capabilities.foreground_preview` and `_read_turn()` streams live `AssistantPreview` deltas to broker watchers without duplicating committed `AssistantText`. |
| AGY ACP unified diff preservation | **done** | `zettcode-harness-agy` renders unified diffs from ACP `diff` blocks (`oldText`/`newText`) via `difflib.unified_diff`, falling back to `"Updated <path>"` only when text payloads are absent. |
| Single-probe `discover_catalog()` | **done** | Added `HarnessCatalog` and `HarnessRegistration.discover_catalog` to `zettcode-harness`, implemented single-subprocess probes in AGY, Claude Code, and Codex, exposed `ExternalBackend.discover_catalog()`, and wired `discover_foreground_catalogs()` in `app.py` so model + input discovery share one probe per harness. |

## Remaining Roadmap (Stages 2b & 3)

### Stage 2b — Lifecycle & Command Parity
- Cold handoff between foreground external sessions (`foreground=True`) and background daemons (`foreground=False`).
- External daemon transient-error retry loop (where consistent with `ECL1` fail-closed stream contracts) and batched follow-up messages.
- Unblock remaining read-only/local commands (`/context`, `/export`) on foreground external sessions where safe.
- Auto-title generation for external foreground sessions (daemon auto-title shipped in Wave 2).

### Stage 3 — `zettcode-harness` Contract v2
- Extend `TurnEvent` with `ToolProgress` (live bash stdout/stderr), `ToolUpdate`, `ReasoningPreview` (live thinking for Claude & Codex), `Compaction`, `UsageUpdated`, `SubagentActivity`, and `TurnEnd.stop_reason`.
- Extend `TurnTelemetry` with `cost_usd`, `cache_creation_input_tokens`, and `reasoning_output_tokens`.
- Support external harnesses in `BotCoordinator`.

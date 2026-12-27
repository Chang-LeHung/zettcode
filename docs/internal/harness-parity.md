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

## Remaining Roadmap (Stages 2b & 3)

### Stage 2b — Lifecycle & Command Parity
- Cold handoff between foreground external sessions (`foreground=True`) and background daemons (`foreground=False`).
- External daemon transient-error retry loop with backoff (matching native `Daemon._turn`) and batched follow-up messages.
- Unblock read-only/local commands (`/bash`, `/context`, `/usage`, `/title`, `/export`) on foreground external sessions where safe, and enable primary foreground follow-up queuing while busy.
- Auto-title generation for external foreground & daemon sessions.
- Claude Code daemon `preview_text=True` streaming for gateway watchers.

### Stage 3 — `zettcode-harness` Contract v2
- Extend `TurnEvent` with `ToolProgress` (live bash stdout/stderr), `ToolUpdate`, `ReasoningPreview` (live thinking for Claude & Codex), `Compaction`, `UsageUpdated`, `SubagentActivity`, and `TurnEnd.stop_reason`.
- Preserve ACP `diff` blocks in `zettcode-harness-agy` instead of collapsing to `"Updated <path>"`.
- Extend `TurnTelemetry` with `cost_usd`, `cache_creation_input_tokens`, and `reasoning_output_tokens`.
- Merge `discover_models` + `discover_input` into a single `discover_catalog()` probe (eliminating double subprocess spawns and double AGY probe sessions).
- Support external harnesses in `BotCoordinator`.

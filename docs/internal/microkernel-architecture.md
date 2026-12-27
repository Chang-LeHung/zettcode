# ZettCode Microkernel Architecture Review & Simplification Plan

Internal architecture plan for reducing cross-cutting $O(N^2)$ coupling in the core packages (`zettcode-app`,
`zettcode-engine`, `zettcode-sdk`) back to additive $O(N)$ plugin composition.

## Baseline Findings (`main` @ `2f6fb283b`)

- **Core concentration**: `zettcode-app` reached 52,098 LOC (led by `workbench_mixin.py` 5,642 LOC,
  `workspace_sidebar.py` 3,680 LOC, `app.py` 3,024 LOC, `workbench.py` 2,771 LOC, `providers.py` 1,472 LOC).
- **Broken guard**: `packages/zettcode/tests/test_structure.py::_sources()` previously scanned only
  `zettcode-app`, leaving 14 of 15 `LAYERS` rules unexecuted across the rest of the workspace.
- **Inverted & leaked boundaries**:
  - `zettcode-commands` depends upward on `zettcode-app`.
  - `zettcode-sdk` transitively pulls in `zettcode-tui` and `zettcode-plugin-api` via `zettcode-jit-harness`.
  - `zettcode-broker` depends on `zettcode-engine` only for 5 stdlib leaf modules (`filelock`, `wire`, `modes`,
    `processes`, `logging_setup`).
  - `zettcode-bots` is smeared across 5 packages (`engine`, `plugin-api`, `sdk`, `app`, `bots`) using duck-typed
    `getattr(host, ...)` backdoors.
- **Parallel stacks**: 3 external agent/bot systems, 3 inbox implementations, and 2 event projectors
  (`projection.py` vs `session_driver.py::project_server_event`).

## Shipped in Wave 1 (Phase 1 + Phase 2 Foundation)

| Item | Status | Summary |
|---|---|---|
| Workspace-wide layering guard | **done** | Fixed `test_structure.py::_sources()` to scan all `packages/*/src/zettcode`, enforcing all 15 `LAYERS` tuples across every distribution; `_imports()` defaults to including `TYPE_CHECKING` blocks (so relative-import and distribution-dependency tests still validate them), while `test_layers_only_import_downwards()` and `test_the_views_of_the_terminal_import_nothing_of_the_engine()` pass `include_type_checking=False`. |
| Remove `plugin_cli -> app` & `server/daemon/gateway -> engine/config` runtime leaks | **done** | Extracted `REQUIRED_AGENT_NAMES`/`REQUIRED_TUI_PLUGINS`/`REQUIRED_NAMES` into the zero-dependency leaf `zettcode.required_plugins` so `plugin_cli` imports neither `zettcode.app` nor `zettcode.sdk.builtins`; added SDK facade helpers (`config_for`, `store_root_for`, `persisted_session_mode`, `session_lock_filename`, `open_session_store`) and routed `daemon/cli.py`, `server/{app,runner}.py`, and `gateway/external_backend.py` session-store access through `zettcode.sdk` (note: `zettcode-gateway` intentionally retains its direct `zettcode.broker` client dependency as an external broker session, matching `AGENTS.md`). |
| Promote shared full-screen page chrome to `zettcode-tui` | **done** | Moved `DocumentPage`, `DetailPage`, `DetailSection`, `state_glyph`, `state_colour`, `context_colour`, and `cache_colour` into `zettcode-tui` (`tui/widgets/{document_page,chrome}.py`) with compat re-exports in `zettcode-app`; switched `zettcode-commands/{hub,hub_edit}.py` directly onto `zettcode.tui.widgets.chrome`. |
| Formalize `Command.preview`, `CommandHost.flash`, `CommandHost.push_modal` | **done** | Exposed `preview=` on `TuiGroup.register_command` / `TuiGroups.register_command`; implemented concrete `flash()` and `push_modal()` on `CommandHost`, `SettingsMixin` (inherited by `ZettCodeApp`), and `SecondaryCommandHost`; migrated `zettcode-bots/tui_plugin.py` off `getattr(host, "flash")`, `host.app` modal guards, and direct `app.push_screen` calls (remaining `app.screens.top` inspection and `app.height` sizing with fallback stay tracked for Phase 3). |

## Shipped in Wave 2 (Phase 2 & Phase 3 Decomposition)

| Item | Status | Summary |
|---|---|---|
| Promote `require_tui`, `PAGE_SCREEN`, & `COMMAND_ERRORS` | **done** | Moved `require_tui()` into `zettcode.plugin_api.plugin`, `PAGE_SCREEN` into `zettcode.plugin_api.commands`, and `COMMAND_ERRORS` into `zettcode.sdk.errors` (with compat re-exports in `zettcode.app`); migrated `zettcode-commands/{handlers,context,usage,hub}.py` off `zettcode.app.plugins.groups`, `zettcode.app.errors`, `zettcode.app.ui.shell`, and `zettcode.app.ui.widgets.bottom_panel` (`hub.py` and `usage.py` now have zero `zettcode.app` imports). |
| Decompose `workbench_mixin.py` god file | **done** | Extracted `workbench_state.py` (`WorkbenchStateBase` + `SidebarSlotWidget`), `workbench_right_panel.py` (`WorkbenchRightPanelMixin`), `workbench_bots.py` (`WorkbenchBotsMixin`), and `workbench_approvals.py` (`WorkbenchApprovalsMixin`), cutting `workbench_mixin.py` by ~1,580 lines (6,014 → 4,431 LOC) and isolating Bot host hooks into a single module ready for Phase 3 plugin-boundary extraction. |

## Shipped in Phase 2 (Dependency Graph Cleanup & Standalone TUI Plugins)

| Item | Status | Summary |
|---|---|---|
| Pure-stdlib leaf `zettcode-wire` | **done** | Extracted `filelock`, `logging_setup`, `modes`, `processes`, and `wire` from `zettcode-engine` into zero-dependency `packages/zettcode-wire/`; `zettcode-broker` replaced its `zettcode-engine` dependency with `zettcode-wire` (pinned by `test_structure.py::test_the_broker_depends_on_wire_leaves_and_not_the_engine`). |
| Headless `zettcode-jit-harness` + `zettcode-jit-harness-tui` split | **done** | Extracted `zettcode.subcommand` leaf, moved `engine/harness_{paths,workspace,library}.py` into headless `zettcode-jit-harness`, moved `/harness` TUI browser & command into `packages/zettcode-jit-harness-tui/` (`zettcode.tui`), and added `test_structure.py::test_the_sdk_transitive_closure_never_pulls_in_tui_plugin_api_or_app` proving `zettcode-sdk` pulls in neither `zettcode-tui` nor `zettcode-plugin-api` nor `zettcode-app`. |
| Break `zettcode-commands -> zettcode-app` dependency inversion | **done** | Promoted pure primitives (`whole_if_whole`, `format_ago`, `heat_colour`, `LineArea`, `search_field`) to `zettcode-tui`, moved shared `EffortPage`/`ModelPage`/`HistoryViewer` ABC + `CommandHost.create_history_viewer` to `zettcode-plugin-api`, moved command-owned pages (`ContextPage`, `PluginsPage`, `SessionsPage`, `BashPage`, `commandline/`) into `zettcode-commands`, removed `zettcode-app` from `packages/zettcode-commands/pyproject.toml`, and added `("zettcode.commands", ("zettcode.app",))` to `test_structure.py::LAYERS`. |
| Unbundle `/hub` & extract standalone TUI plugins + `register_overlay` | **done** | Unbundled `/hub` from `CommandsPlugin` (`REQUIRED_PLUGINS`) into optional `HubPlugin` (`zettcode.tui` `hub`), formalized `OverlayProvider` / `TuiGroup.register_overlay(...)` in `zettcode-plugin-api`, generalized `ZettCodeRoot` overlays, and extracted `pet-overlay`, `tree`, `inbox`, and `updater` as optional `zettcode.tui` plugins. |

## Next Milestones (Phases 3–4)

### Phase 3 — Complete God-File Split & `zettcode-bots` Decoupling
1. Continue splitting remaining responsibilities from `workbench_mixin.py` (`SidebarController`, `SecondarySessionRouter`, `SessionLifecycleManager`, `WorkbenchDiscovery`; `WorkbenchRightPanelMixin`, `WorkbenchBotsMixin`, and `WorkbenchApprovalsMixin` extracted in Wave 2).
2. Introduce `SidebarSectionProvider` and formal `WorkbenchHost` lifecycle hooks on `zettcode-plugin-api`; move `workbench_bots.py`, `BOTS` sidebar UI, `BotEntry`, `engine/session_mode.py`, and `sdk/bots*.py` into `zettcode-bots`.
3. Unify `project_server_event` (`session_driver.py`) with `TranscriptProjector` (`projection.py`) and extract `ForegroundHarnessController` from `app.py`.

### Phase 4 — Microkernel Completion
1. Add extensible session metadata bag, generic `ctx.contribute(...)` registry, `Plugin.warm_modules()`, and plugin-owned config `table=` declarations (eliminating `ZettCodeConfig` / `sdk.SETTINGS` / `providers.py` duplication).
2. Converge `gateway/bots.py` + `roles.py` onto the unified `zettcode-harness` + daemon contract and unify the 3 inbox implementations onto one event-driven queue.
3. Move offline usage projections (`engine/storage/ledger.py`, `engine/export/`) out of the turn-execution kernel.

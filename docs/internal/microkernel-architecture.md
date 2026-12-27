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

## Shipped in Phase 3 (God-File Decomposition, Event Projection Unification & `zettcode-bots` Decoupling)

| Item | Status | Summary |
|---|---|---|
| Unify event projection onto `TranscriptProjector` | **done** | Converged `session_driver.py::project_server_event` onto `TranscriptProjector` (`app/agent/conversation/projection.py`), eliminating the duplicate server/local event projection pipeline. |
| Extract `ForegroundHarnessController` from `ZettCodeApp` | **done** | Moved foreground external-harness catalog discovery, input-surface assembly, `/model` / `/effort` / `/export` handling, and turn execution out of `app.py` (3,246 → 2,369 LOC) into `app/ui/foreground_harness.py`. |
| Complete `WorkbenchMixin` god-file decomposition | **done** | Finished splitting `workbench_mixin.py` (6,014 LOC baseline → 4,452 LOC after Wave 2 → **282 LOC** thin facade) into focused controller mixins: `workbench_sidebar.py`, `workbench_discovery.py`, `workbench_lifecycle.py`, `workbench_secondary.py`, and `workbench_drivers.py` (alongside Wave 2's `workbench_state.py`, `workbench_right_panel.py`, `workbench_bots.py`, and `workbench_approvals.py`). |
| Formalize `SidebarSectionProvider` & `CommandHost` hooks | **done** | Added `plugin_api/sidebar.py` (`SidebarSectionProvider`, `SidebarSectionContext`, `SidebarSectionItem`, `SidebarSectionAction`) and `plugin_api/groups.py` (`TuiGroup.register_sidebar_section`), plus typed workbench/bot hooks on `CommandHost` (`plugin_api/commands.py`). |
| Decouple `BOTS` sidebar section & remove `getattr(host` backdoors | **done** | Migrated the left-sidebar `BOTS` section to `SidebarSectionProvider` registered by `zettcode-bots` (`tui_plugin.py`), so disabling `bots-ui` removes the `BOTS` section cleanly; eliminated all `getattr(host, ...)` backdoors and `_agent.runtime.persistence` digs in `zettcode-bots/tui_plugin.py` (pinned by `test_structure.py::test_bots_tui_plugin_has_no_host_getattr_backdoors_or_private_persistence_digs`). |

## Shipped in Phase 4 (Microkernel Primitives, Gateway Convergence & Structural Guards)

| Item | Status | Summary |
|---|---|---|
| Extensible `SessionMetadataBag` & generic `ctx.contribute(...)` | **done** | Added `engine/session_metadata.py` (`SessionMetadataBag`) to replace scattered per-feature `dict[session_id, ...]` caches on `ZettCodeEngine` with one namespaced per-session metadata store, and added generic typed `ctx.contribute(...)` contribution slots on `PluginContext` (`engine/plugins/context.py`). |
| Declarative `Plugin.warm_modules(config)` | **done** | Added `Plugin.warm_modules(config)` on `Plugin` (`engine/plugins/plugin.py`), migrated built-in plugins (`subagents`, `mcp`, `messaging`, etc.) to declare their own off-loop warm-up modules, and removed the hardcoded `WARM_MODULES_WHEN` table from `engine/core.py` (pinned by `test_structure.py::test_engine_core_does_not_hardcode_warm_modules_when`). |
| Plugin-owned `SettingDescriptor` with `table=` schema & dynamic `/config` | **done** | Extended `engine/plugins/settings.py` with declarative `SettingDescriptor` / `table=` declarations so plugins describe their own TOML table settings alongside `PluginSetting` switches; wired `/config` Tab 5 (`providers.py` + `config_form.py`) to discover and round-trip plugin settings dynamically from `plugins.settings_schema` without hardcoding per-plugin switches. |
| Declarative `UiSegment.cache_key` & `ComposerSlotProvider` (`TaskPanelPlugin`) | **done** | Added `UiSegment.cache_key` / `PluginUiMixin.slot_cache_key` so `app/ui/bars.py` eliminates its hardcoded `ShellRows` identity special-case and third-party bar plugins get identical caching; added `plugin_api/composer_slot.py` (`ComposerSlotProvider`, `TuiGroup.register_composer_slot`) and moved `TaskPanel` mounting into optional `zettcode.tui` plugin `TaskPanelPlugin` (`app/plugins/task_panel.py`) while keeping `zettcode-todos` headless. |
| Declarative `child_shared` subagent extension policy | **done** | Added `child_shared` (`bool | Callable[[ZettCodeConfig], bool]`) on `register_extension` / `register_extension_factory` and replaced the hardcoded plugin-class blacklist in `sdk/builtins.py::_shared_with_children` with `child_shared_policy` (pinned by `test_structure.py::test_sdk_builtins_does_not_hardcode_plugin_extension_blacklist_for_children`). |
| Event-driven SDK inbox waiter | **done** | Replaced the `500 × 10ms` `sleep(0.01)` busy-polling loop in `sdk/client.py::_start_waiting` with an `asyncio.Event` (`_idle_event` / `_wait_until_free`) that wakes immediately when an in-flight stream releases its busy slot (pinned by `test_structure.py::test_sdk_client_inbox_waiter_is_event_driven_without_busy_polling`). |
| Gateway harness & permission vocabulary convergence | **done** | Converged `gateway/service.py::NATIVE_SHELL_LEVELS` onto `zettcode.sdk.daemons.PERMISSIONS`, reused `zettcode.wire.HARNESS_CLAUDE_CODE` and shared `host.json` helpers (`read_host_session`/`write_host_session`) across `SdkBackend` and `ExternalBackend`, unified `gateway/service.py::_harness_entry`, and single-sourced `VENDOR_PERMISSIONS` / `provider_uses_workspace` / `default_vendor_permission` in `gateway/roles.py` for gateway-owned in-process `BotProvider` bots (preserving the clean boundary between `zettcode-harness` daemons and `zettcode-code-agents` vendor bots, and keeping all W12–W23 and BOTP2–BOTP8 invariants green). |
| Turn-execution kernel isolation & microkernel guards | **done** | Pinned turn-kernel isolation (`engine/core.py` never imports `zettcode.engine.storage.ledger` or `zettcode.engine.export`) and all Phase 3–4 microkernel invariants (`MK1`–`MK5` in `docs/internal/invariants.md`) in `packages/zettcode/tests/test_structure.py`. |

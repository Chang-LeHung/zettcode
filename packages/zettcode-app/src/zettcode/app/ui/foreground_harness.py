"""Foreground external-harness controller owned by :class:`ZettCodeApp`.

Encapsulates model and input-catalog discovery, input surface construction,
``/model`` / ``/effort`` / ``/export`` dispatch, 2-stage auto-title summarization,
and foreground turn execution for external harnesses (Claude Code, Codex, AGY)
while keeping the host's state fields and forwarding methods 100% compatible
with existing mixins and tests.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

from zettcode.daemon.external_usage import ExternalUsage, generation_seconds, tokens
from zettcode.error_text import describe_error
from zettcode.harness import EffortOptions, HarnessCommand, HarnessInputCatalog, TurnTelemetry
from zettcode.mention import MentionProvider
from zettcode.messaging.relayed import Relayed
from zettcode.plugin_api.commands import Command, CommandResult
from zettcode.plugin_api.state import Activity, TurnContext
from zettcode.presenters.text import clock_text, elapsed_text
from zettcode.prompt import PromptPart, carries_image
from zettcode.sdk.external_effort import (
    CANONICAL_EFFORTS,
    AdaptedEffortOptions,
    adapt_effort_options,
    canonical_effort_name,
    clamp_effort_for_model,
    resolve_requested_effort,
)
from zettcode.sdk.external_title import summarize_external_session_title
from zettcode.sdk.harness_cache import (
    cached_model_efforts,
    cached_model_supports_effort,
    has_fresh_input_cache,
)
from zettcode.sdk.harnesses import external_backends, sanitize_commands
from zettcode.sdk.types import Usage
from zettcode.tui import SEPARATOR, CompletionItem, walk
from zettcode.wording import UNTITLED_SESSION

from .followups import FollowUp
from .foreground import (
    ForegroundChoice,
    codex_workspace_write_supported,
    discover_foreground_choices,
    draw_event,
    foreground_choices,
    iter_discovered_foreground_catalogs,
)
from .foreground_tools import messaging_tools
from .input_surface import (
    BlockedCommandRoute,
    ExternalInputSurface,
    HarnessCommandRoute,
    HostCommandRoute,
    InputSurface,
    PromptRoute,
)
from .widgets import EFFORT_ROWS, EffortPage, ModelPage, bottom_panel
from .widgets.completer import COMMAND_PREFIX

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.harness import (
        ApprovalCapability,
        ApprovalDecision,
        ApprovalRequest,
        QuestionAnswer,
        QuestionRequest,
        Tool,
    )
    from zettcode.plugin_api.entries import MarkdownEntry
    from zettcode.sdk.external_session import ForegroundSession

    from ..agent.agent import SessionLink
    from .app import ZettCodeApp
    from .widgets.side_answer import SideAnswer

logger = logging.getLogger("zettcode.terminal")


def _app_attr(name: str, default: Any) -> Any:
    """Read a module attribute via ``zettcode.app.ui.app`` so test monkeypatches propagate."""
    mod = sys.modules.get("zettcode.app.ui.app")
    return getattr(mod, name, default) if mod is not None else default


def _is_zero_turn_session(session: object) -> bool:
    """Return True when ``session`` is a bound 0-turn draft (e.g. created by ``/effort`` before Turn 1)."""
    if session is None:
        return False
    has_turns_fn = getattr(session, "has_turns", None)
    if not callable(has_turns_fn):
        return False
    try:
        return not bool(has_turns_fn())
    except Exception:  # noqa: BLE001
        return False


class ForegroundHarnessController:
    """Orchestrates foreground external-harness discovery, commands, and turns for :class:`ZettCodeApp`."""

    def __init__(self, host: ZettCodeApp) -> None:
        self._host = host
        self._title_tasks: set[asyncio.Task[None]] = set()
        self._title_tasks_by_sid: dict[str, asyncio.Task[None]] = {}
        self._last_adapted_efforts: dict[tuple[str, str], AdaptedEffortOptions] = {}
        self._known_no_effort: set[tuple[str, str]] = set()

    def cancel_external_title_task(self, session_id: str | None) -> None:
        """Cancel any in-flight Stage-2 auto-title summarization task for ``session_id``."""
        if not session_id:
            return
        task = self._title_tasks_by_sid.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    def is_truly_bound(self) -> bool:
        """Return whether the primary conversation has committed at least one external turn (or resumed one)."""
        host = self._host
        if host._foreground_choice is None or host._harness_draft:
            return False
        return not _is_zero_turn_session(host._foreground_session)

    def _is_primary_draft(self) -> bool:
        """Return whether the primary conversation is an unbound or 0-turn external draft."""
        host = self._host
        return host._harness_draft or (
            host._foreground_choice is not None and _is_zero_turn_session(host._foreground_session)
        )

    # -- model & input discovery --------------------------------------------

    def model_draft_active(self) -> bool:
        """Return whether the visible or shell draft can still choose any harness model."""
        host = self._host
        return self._is_primary_draft() or host._active_workbench_draft() is not None

    def start_model_discovery(self, *, retry: bool = False) -> None:
        """Probe on demand; only explicitly opening the picker retries a failed probe."""
        host = self._host
        if not host._model_draft_active() and not self.is_truly_bound():
            return
        task = host._foreground_catalog_task
        if task is not None:
            if not task.done():
                return
            if not task.cancelled() and not (retry and host._foreground_catalog_fallback):
                return
        backends = _app_attr("external_backends", external_backends)()
        if not any(backend.model_discovery or backend.catalog_discovery for backend in backends.values()):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        host._foreground_catalog_task = loop.create_task(host._discover_model_catalog())

    def _apply_catalog_snapshot(self, catalog: tuple[ForegroundChoice, ...], *, final: bool) -> None:
        host = self._host
        prefix = COMMAND_PREFIX.fullmatch(host.composer.text[: host.composer.token_start()])
        refresh_inline = bool(
            (host._model_draft_active() or host._foreground_choice is not None)
            and prefix
            and prefix.group(1) == "/model"
            and (host.completions.visible or not host.composer.completion_candidates())
        )
        host._foreground_catalog = catalog
        truly_bound = self.is_truly_bound()
        if not truly_bound and (host._harness_draft or _is_zero_turn_session(host._foreground_session)):
            current = host._foreground_choice
            if current is not None:
                updated = next((item for item in catalog if item.argument == current.argument), None)
                if updated is not None:
                    host._foreground_choice = updated
                elif final:
                    # Do not silently send the next draft to a different model or to the native provider.
                    host.flash(f"{current.argument} is no longer offered. Use /model to choose again.", level="error")
        pages = [
            widget for screen in host.app.screens for widget in walk(screen.widget) if isinstance(widget, ModelPage)
        ]
        draft = host._active_workbench_draft()
        if pages:
            if draft is not None:
                from .secondary_host import SecondaryCommandHost

                client = SecondaryCommandHost(host, draft).client
                workbench_current = host._workbench_draft_choice(draft)
                for widget in pages:
                    widget.update_choices(client, catalog, current=workbench_current, bound=False)
            elif host._visible_is_primary():
                if not truly_bound:
                    for widget in pages:
                        widget.update_choices(host.client, catalog, current=host._foreground_choice, bound=False)
                elif host._foreground_choice is not None:
                    bound_choices = self.external_model_choices()
                    for widget in pages:
                        widget.update_choices(host.client, bound_choices, current=host._foreground_choice, bound=True)
        host.composer._hits = None
        if refresh_inline:
            host._refresh_completions(keep_selection=True)
        host.app.request_layout()

    async def discover_model_catalog(self) -> None:
        host = self._host
        draft = host._active_workbench_draft()
        workspace = draft.workspace if draft is not None else host.client.workspace
        discover_fn = _app_attr("discover_foreground_choices", discover_foreground_choices)
        default_discover_fn = _app_attr("_DEFAULT_DISCOVER_FOREGROUND_CHOICES", discover_foreground_choices)
        if discover_fn is default_discover_fn:
            base = list(host._foreground_catalog or self.static_choices())
            by_harness: dict[str, tuple[ForegroundChoice, ...]] = {}
            order: list[str] = []
            for item in base:
                if item.harness not in by_harness:
                    order.append(item.harness)
                by_harness[item.harness] = (*by_harness.get(item.harness, ()), item)
            backends_map = _app_attr("external_backends", external_backends)()
            any_fallback = False
            async for harness_id, choices, fallback, input_catalog in iter_discovered_foreground_catalogs(workspace):
                any_fallback |= fallback
                if harness_id not in by_harness:
                    order.append(harness_id)
                by_harness[harness_id] = choices
                if input_catalog is not None and (input_catalog.commands or input_catalog.mentions):
                    backend = backends_map.get(harness_id)
                    cat_hook = getattr(backend, "catalog_discovery", None) if backend is not None else None
                    authoritative = (
                        has_fresh_input_cache(harness_id, cat_hook, workspace) if cat_hook is not None else True
                    )
                    host._record_discovered_input(harness_id, workspace, input_catalog, authoritative=authoritative)
                merged = tuple(c for hid in order for c in by_harness.get(hid, ()))
                host._foreground_catalog_fallback = any_fallback
                self._apply_catalog_snapshot(merged, final=False)
            final_catalog = tuple(c for hid in order for c in by_harness.get(hid, ()))
            host._foreground_catalog_fallback = any_fallback
            self._apply_catalog_snapshot(final_catalog, final=True)
        else:
            catalog, host._foreground_catalog_fallback = await discover_fn(workspace)
            self._apply_catalog_snapshot(catalog, final=True)

    def external_model_choices(self) -> tuple[ForegroundChoice, ...]:
        """Offer all external choices on drafts, same-harness choices on bound external sessions, and none on bound native."""
        host = self._host
        if self._is_primary_draft():
            if host._foreground_catalog is None:
                host._foreground_catalog = self.static_choices()
            return host._foreground_catalog
        if not self.is_truly_bound():
            return ()
        current = host._foreground_choice
        if current is None:
            return ()
        catalog = host._foreground_catalog
        if catalog is None:
            catalog = self.static_choices()
            host._foreground_catalog = catalog
        same_harness = [item for item in catalog if item.harness == current.harness]
        if not same_harness:
            return (current,)
        for idx, item in enumerate(same_harness):
            if item.argument == current.argument:
                same_harness[idx] = current
                return tuple(same_harness)
        return (current, *same_harness)

    def subcommand_items(self, command: Command, items: tuple[CompletionItem, ...]) -> tuple[CompletionItem, ...]:
        """Keep native command words unless the conversation is already bound to an external harness."""
        host = self._host
        if command.name != "/model":
            return items
        if not host._visible_is_primary():
            draft = host._active_workbench_draft()
            if draft is not None:
                host._start_model_discovery()
                current = host._workbench_draft_choice(draft)
                external = tuple(
                    CompletionItem(
                        choice.argument,
                        label=choice.label,
                        description=f"using {choice.title} harness · draft model",
                        final=True,
                        current=choice == current,
                    )
                    for choice in host._draft_model_choices()
                )
                return (*items, *external)
            active = host._workbench.active_session() if host._workbench is not None else None
            if active is not None and active.runtime_kind == "external" and active.harness_id and active.model:
                same = [c for c in host._draft_model_choices() if c.harness == active.harness_id]
                current_choice = host._workbench_draft_choice(active)
                if current_choice is not None and all(c.argument != current_choice.argument for c in same):
                    same = [current_choice, *same]
                fixed_single = len(same) <= 1
                suffix = " · fixed for this session" if fixed_single else f" · switch within {same[0].title}"
                return tuple(
                    CompletionItem(
                        c.argument,
                        label=c.label,
                        description=f"using {c.title} harness · session model{suffix}",
                        final=True,
                        current=(current_choice is not None and c.argument == current_choice.argument),
                    )
                    for c in same
                )
            return items
        truly_bound = self.is_truly_bound()
        host._start_model_discovery()
        current = host._foreground_choice
        choices = host._external_model_choices()
        native = () if truly_bound else tuple(item for item in items if not host._external_model_argument(item.value))
        fixed_single = truly_bound and len(choices) <= 1
        external = tuple(
            CompletionItem(
                choice.argument,
                label=choice.label,
                description=f"using {choice.title} harness · session model"
                + (
                    " · fixed for this session"
                    if fixed_single
                    else (f" · switch within {choice.title}" if truly_bound else "")
                ),
                final=True,
                current=(current is not None and choice.argument == current.argument),
            )
            for choice in choices
        )
        return (*native, *external)

    @staticmethod
    def external_model_argument(argument: str) -> bool:
        """Reserve installed harness prefixes; other colons can occur in native model names."""
        prefix, separator, _ = argument.partition(":")
        return bool(separator and prefix in _app_attr("external_backends", external_backends)())

    async def _apply_bound_model_switch(self, choice: ForegroundChoice) -> None:
        """Switch a bound (or 0-turn effort-bound) primary external session to ``choice`` within the same harness."""
        from zettcode.sdk.external_session import _UNSET, ForegroundSession

        host = self._host
        previous_choice = host._foreground_choice
        session = host._foreground_session
        previous_label = previous_choice.label if previous_choice is not None else ""

        # Clamp any saved effort against the target model's cached effort options when known.
        clamped_ui = host._foreground_effort
        vendor_effort_arg: Any = _UNSET
        effort_changed = False
        previous_ui_effort = host._foreground_effort
        cached_eff = cached_model_efforts(choice.harness, choice.model, host.client.workspace)
        supports = cached_model_supports_effort(choice.harness, choice.model, host.client.workspace)
        backend = _app_attr("external_backends", external_backends)().get(choice.harness)
        if (
            cached_eff is None
            and supports is None
            and host._foreground_effort is not None
            and not host._turn_running
            and backend is not None
            and not backend.descriptor.capabilities.bound_effort
            and (backend.descriptor.capabilities.select_effort or backend.descriptor.capabilities.open_effort)
        ):
            with contextlib.suppress(Exception):
                probed = await ForegroundSession.draft_efforts(
                    host.client.workspace,
                    choice.harness,
                    choice.model,
                    workspace_write=host._foreground_workspace_write,
                    collaboration_mode=host._foreground_collaboration,
                )
                cached_eff = probed
                supports = bool(probed.options)
        if supports is False:
            if host._foreground_effort is not None:
                clamped_ui = None
                vendor_effort_arg = None
                effort_changed = True
            host._foreground_effort_levels = ()
        elif cached_eff is not None and cached_eff.options:
            adapted = adapt_effort_options(cached_eff)
            host._foreground_effort_levels = adapted.levels
            if host._foreground_effort is not None:
                new_ui, new_vendor, changed = clamp_effort_for_model(host._foreground_effort, adapted)
                clamped_ui = new_ui
                vendor_effort_arg = new_vendor
                effort_changed = changed
        else:
            host._foreground_effort_levels = ()
            if (
                backend is not None
                and backend.descriptor.capabilities.bound_effort
                and host._foreground_effort is not None
            ):
                # Uncached AGY target model: reset to provider default so resume never fails on an unoffered tier.
                clamped_ui = None
                vendor_effort_arg = None
                effort_changed = True

        if session is not None:
            if host._turn_running:
                prev_staged = host._staged_foreground_switch
                base_prev_choice = prev_staged[3] if prev_staged is not None else previous_choice
                base_prev_effort = prev_staged[4] if prev_staged is not None else previous_ui_effort
                staged_vendor = vendor_effort_arg
                if staged_vendor is _UNSET and prev_staged is not None and prev_staged[2] is not _UNSET:
                    staged_vendor = prev_staged[2]
                host._staged_foreground_switch = (
                    choice,
                    clamped_ui,
                    staged_vendor,
                    base_prev_choice,
                    base_prev_effort,
                )
            elif callable(getattr(session, "use_model", None)):
                if vendor_effort_arg is _UNSET:
                    host._foreground_session = await session.use_model(choice.model)
                else:
                    host._foreground_session = await session.use_model(choice.model, effort=vendor_effort_arg)

        host._foreground_choice = choice
        host._foreground_model = choice.model
        host._foreground_effort = clamped_ui
        host._foreground_retry_text = None
        if previous_choice is None or previous_choice.argument != choice.argument:
            host.transcript.model_changed(previous_label, choice.label)
        if effort_changed and previous_ui_effort != clamped_ui:
            host.transcript.effort_changed(previous_ui_effort or "", clamped_ui or "default")
        host.root.sync_ultra_breathe()
        host._sync_messaging()
        host.composer._hits = None
        host._refresh_completions()
        host._sync_primary_workbench()

    async def _discard_zero_turn_session_if_needed(self, target_harness: str) -> None:
        host = self._host
        session = host._foreground_session
        if session is None or not _is_zero_turn_session(session):
            return
        if getattr(session, "harness", None) == target_harness:
            return
        from zettcode.sdk.external_session import delete_foreground_session

        ws = getattr(session, "workspace", None)
        sid = getattr(session, "id", None)
        host._foreground_session = None
        host._foreground_effort = None
        host._foreground_effort_levels = ()
        host._harness_draft = True
        if ws is not None and isinstance(sid, str):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(delete_foreground_session, ws, sid)

    async def harness_model(self, argument: str) -> CommandResult | None:
        """Handle external model selection; allow full switching on 0-turn drafts and same-harness switching once bound."""
        host = self._host
        backends = _app_attr("external_backends", external_backends)()
        current = host._foreground_choice
        truly_bound = self.is_truly_bound()
        if not argument:
            host._start_model_discovery(retry=True)
        elif host._external_model_argument(argument) or truly_bound:
            host._start_model_discovery()

        normalized_arg = argument.strip()
        if (
            normalized_arg
            and host._external_model_argument(normalized_arg)
            and not any(choice.argument == normalized_arg for choice in host._external_model_choices())
            and (
                self._is_primary_draft()
                or (truly_bound and current is not None and normalized_arg.startswith(f"{current.harness}:"))
            )
        ):
            task = host._foreground_catalog_task
            if task is None and any(
                backend.model_discovery or backend.catalog_discovery for backend in backends.values()
            ):
                host._start_model_discovery()
                task = host._foreground_catalog_task
            if task is not None:
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    if not task.cancelled():
                        raise

        choices = host._external_model_choices()
        if normalized_arg:
            if truly_bound and current is not None:
                if normalized_arg == current.argument:
                    return CommandResult()
                if host._external_model_argument(normalized_arg):
                    target_harness = normalized_arg.partition(":")[0]
                    if target_harness == current.harness:
                        choice = next((c for c in choices if c.argument == normalized_arg), None)
                        if choice is None:
                            raise ValueError(f"Unknown or unavailable {current.title} model: {normalized_arg}")
                        await self._apply_bound_model_switch(choice)
                        return CommandResult(relayout=True)
                raise ValueError(
                    f"{current.title} cannot switch models across harnesses in this session; "
                    f"choose a {current.title} model or use /new."
                )
            if not host._external_model_argument(normalized_arg):
                return None
            if not host._harness_draft and not _is_zero_turn_session(host._foreground_session):
                raise ValueError("This session is bound to ZettCode. Use /new to choose another harness.")
            choice = next((c for c in choices if c.argument == normalized_arg), None)
            if choice is None:
                title = backends[normalized_arg.partition(":")[0]].title
                raise ValueError(f"Unknown or unavailable {title} model: {normalized_arg}")
            if _is_zero_turn_session(host._foreground_session):
                if current is not None and choice.harness == current.harness:
                    await self._apply_bound_model_switch(choice)
                    return CommandResult(relayout=True)
                await self._discard_zero_turn_session_if_needed(choice.harness)
            host._use_foreground(choice)
            return CommandResult(relayout=True)

        if not choices:
            return None
        page = ModelPage(
            host.client,
            on_select=host.select_model,
            on_cancel=host.close_page,
            external=choices,
            on_external=host._select_foreground,
            current=current,
            bound=truly_bound,
        )
        return CommandResult(widget=bottom_panel(page, rows=14))

    def select_foreground(self, choice: ForegroundChoice) -> None:
        """Apply an external picker row (draft cross-harness or bound same-harness)."""
        host = self._host
        host.close_page()
        truly_bound = self.is_truly_bound()
        if truly_bound:
            current = host._foreground_choice
            if current is None or choice.argument == current.argument:
                return
            if choice.harness != current.harness:
                host.flash(
                    f"This session is bound to {current.title}; choose a {current.title} model or use /new.",
                    level="error",
                )
                return
            host.submit(f"/model {choice.argument}", command=True)
            return
        if not host._harness_draft and not _is_zero_turn_session(host._foreground_session):
            if choice != host._foreground_choice:
                host.flash("The harness is already bound. Use /new to choose another.", level="error")
            return
        if _is_zero_turn_session(host._foreground_session):
            host.submit(f"/model {choice.argument}", command=True)
            return
        try:
            if host._busy:
                raise ValueError(f"Cannot choose {choice.title} while the native session is busy or read-only.")
            host._use_foreground(choice)
        except ValueError as error:
            host.transcript.error(str(error))

    def use_foreground(self, choice: ForegroundChoice) -> None:
        """Apply an unbound external choice without changing the native placeholder's model."""
        host = self._host
        if host.client.busy or host.client.session.locked:
            raise ValueError(f"Cannot choose {choice.title} while the native session is busy or read-only.")
        if host._foreground_choice is None or host._foreground_choice.harness != choice.harness:
            host._foreground_workspace_write = choice.harness == "codex" and codex_workspace_write_supported()
            host._foreground_collaboration = "default"
        if host._foreground_choice != choice:
            host._foreground_retry_text = None
            host._foreground_effort = None
            cached_eff = cached_model_efforts(choice.harness, choice.model, host.client.workspace)
            host._foreground_effort_levels = adapt_effort_options(cached_eff).levels if cached_eff is not None else ()
        host._foreground_choice = choice
        host._sync_messaging()
        host.composer._hits = None
        host._refresh_completions()
        host._sync_primary_workbench()

    # -- input surface & harness input discovery ----------------------------

    def foreground_input_key(self, harness_id: str, workspace: Path | None = None) -> str:
        """Return the cache key for an external harness's input catalog, scoped by workspace when secondary."""
        host = self._host
        if workspace is None:
            return harness_id
        try:
            resolved = workspace.resolve()
            primary = host.client.workspace.resolve()
        except OSError:
            resolved = workspace
            primary = host.client.workspace
        if resolved == primary:
            return harness_id
        return f"{harness_id}@{resolved}"

    def active_external_harness(self) -> tuple[str, Path] | None:
        """Return ``(harness_id, workspace)`` when the currently visible session uses an external harness."""
        host = self._host
        active = host._workbench.active_session() if host._workbench is not None else None
        if active is not None and not active.is_primary_local:
            if active.runtime_kind == "external" and active.harness_id:
                return (active.harness_id, active.workspace)
            return None
        if host._foreground_choice is not None:
            return (host._foreground_choice.harness, host.client.workspace)
        return None

    def _model_supports_effort(self, harness_id: str, model_id: str, workspace: Path) -> bool:
        backends = _app_attr("external_backends", external_backends)()
        backend = backends.get(harness_id)
        if backend is None:
            return False
        caps = backend.descriptor.capabilities
        if not (caps.select_effort or caps.open_effort or caps.bound_effort):
            return False
        if not model_id:
            return True
        if (harness_id, model_id) in self._known_no_effort:
            return False
        known = cached_model_supports_effort(harness_id, model_id, workspace)
        return known is not False

    def input_surface(self) -> InputSurface:
        """Return the slash-command and ``@``-mention surface for the active harness."""
        host = self._host
        backends = _app_attr("external_backends", external_backends)()
        active = host._workbench.active_session() if host._workbench is not None else None
        harness_id: str | None = None
        harness_title = ""
        model_id = ""
        has_turns = True
        workspace = host.client.workspace
        session_mode = host._active_session_mode()
        if active is not None and not active.is_primary_local:
            if active.runtime_kind == "external" and active.harness_id:
                harness_id = active.harness_id
                workspace = active.workspace
                model_id = active.model or ""
                fg_sec = getattr(active.driver, "session", None)
                has_turns = active.session_id is not None and not _is_zero_turn_session(fg_sec)
                backend = backends.get(harness_id)
                harness_title = backend.title if backend is not None else harness_id
            else:
                return host._native_surface
        else:
            choice = host._foreground_choice
            if choice is None:
                return host._native_surface
            harness_id = choice.harness
            harness_title = choice.title
            model_id = host._foreground_model or choice.model
            has_turns = self.is_truly_bound()
        assert harness_id is not None
        cache_key = host._foreground_input_key(harness_id, workspace)
        catalog = host._foreground_inputs.get(cache_key)
        if catalog is None:
            backend = backends.get(harness_id)
            catalog = (
                HarnessInputCatalog(commands=backend.descriptor.commands)
                if backend is not None
                else HarnessInputCatalog()
            )
        file_mentions = next(
            (
                provider
                for provider in host._active_mentions().providers
                if isinstance(provider, MentionProvider) and provider.kind == "file"
            ),
            None,
        )

        def _discover() -> None:
            host._start_input_discovery(harness_id, workspace=workspace)

        return ExternalInputSurface(
            harness_id,
            harness_title,
            host._commands,
            catalog,
            file_mentions=file_mentions,
            subcommand_items=host._subcommand_items,
            on_discover=_discover,
            session_mode=session_mode,
            effort_supported=self._model_supports_effort(harness_id, model_id, workspace),
            has_turns=has_turns,
            btw_supported=host.client.active_model is not None,
        )

    def start_input_discovery(self, harness_id: str, *, workspace: Path | None = None) -> None:
        """Probe an external harness's workspace commands and mentions in the background."""
        host = self._host
        target_ws = workspace if workspace is not None else host.client.workspace
        cache_key = host._foreground_input_key(harness_id, target_ws)
        if cache_key in host._foreground_input_discovered:
            return
        task = host._foreground_input_tasks.get(cache_key)
        if task is not None and not task.done():
            return
        backend = _app_attr("external_backends", external_backends)().get(harness_id)
        if backend is None or (
            getattr(backend, "input_discovery", None) is None and getattr(backend, "catalog_discovery", None) is None
        ):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        host._foreground_input_tasks[cache_key] = loop.create_task(
            host._discover_harness_input(harness_id, workspace=target_ws)
        )

    def record_discovered_input(
        self,
        harness_id: str,
        workspace: Path,
        discovered: HarnessInputCatalog,
        *,
        authoritative: bool = True,
    ) -> None:
        host = self._host
        cache_key = host._foreground_input_key(harness_id, workspace)
        if authoritative:
            host._foreground_input_discovered.add(cache_key)
        backend = _app_attr("external_backends", external_backends)().get(harness_id)
        static = backend.descriptor.commands if backend is not None else ()
        merged_commands = sanitize_commands((*static, *discovered.commands))
        host._foreground_inputs[cache_key] = HarnessInputCatalog(
            commands=merged_commands,
            mentions=discovered.mentions,
        )

    async def discover_harness_input(self, harness_id: str, *, workspace: Path | None = None) -> None:
        host = self._host
        target_ws = workspace if workspace is not None else host.client.workspace
        cache_key = host._foreground_input_key(harness_id, target_ws)
        catalog_task = host._foreground_catalog_task
        if catalog_task is not None and not catalog_task.done():
            try:
                await asyncio.shield(catalog_task)
            except Exception:  # noqa: BLE001 - fall back to dedicated input probe
                pass
            if cache_key in host._foreground_input_discovered:
                return
        backend = _app_attr("external_backends", external_backends)().get(harness_id)
        if backend is None:
            return
        discover_input_fn = getattr(backend, "discover_input", None)
        discover_catalog_fn = getattr(backend, "discover_catalog", None)
        if callable(discover_catalog_fn) and getattr(backend, "catalog_discovery", None) is not None:
            try:
                _, _, discovered = await discover_catalog_fn(target_ws, await_input=True)
            except TypeError:
                _, _, discovered = await discover_catalog_fn(target_ws)
        elif callable(discover_input_fn) and getattr(backend, "input_discovery", None) is not None:
            discovered = await discover_input_fn(target_ws)
        else:
            return
        host._record_discovered_input(harness_id, target_ws, discovered, authoritative=True)
        active_ext = host._active_external_harness()
        if active_ext is not None and host._foreground_input_key(active_ext[0], active_ext[1]) == cache_key:
            host.composer._hits = None
            host._refresh_completions(keep_selection=True)
            host.app.invalidate()

    def update_foreground_commands(
        self, harness_id: str, commands: tuple[HarnessCommand, ...], *, workspace: Path | None = None
    ) -> None:
        """Merge commands announced by a live external conversation into its cached catalog."""
        host = self._host
        if not commands:
            return
        target_ws = workspace if workspace is not None else host.client.workspace
        cache_key = host._foreground_input_key(harness_id, target_ws)
        backend = _app_attr("external_backends", external_backends)().get(harness_id)
        static = backend.descriptor.commands if backend is not None else ()
        existing = host._foreground_inputs.get(cache_key)
        merged = sanitize_commands((*static, *(existing.commands if existing is not None else ()), *commands))
        mentions = existing.mentions if existing is not None else ()
        if existing is not None and existing.commands == merged:
            return
        host._foreground_inputs[cache_key] = HarnessInputCatalog(commands=merged, mentions=mentions)
        active_ext = host._active_external_harness()
        if active_ext is not None and host._foreground_input_key(active_ext[0], active_ext[1]) == cache_key:
            host.composer._hits = None
            if host.completions.visible:
                host._refresh_completions(keep_selection=True)
            host.app.invalidate()

    # -- foreground slash commands (/export, /effort, /btw) -----------------

    async def harness_export(self, argument: str) -> CommandResult:
        """Export the bound foreground external session's local history to Markdown."""
        session = self._host._foreground_session
        if session is None:
            raise ValueError("Nothing to export yet — send a message first.")
        target = argument.strip() or None
        written = await asyncio.to_thread(session.export_markdown, target)
        return CommandResult(message=f"Exported to `{written}`")

    def _adapted_for_choice(self, choice: ForegroundChoice) -> AdaptedEffortOptions | None:
        host = self._host
        cached_eff = cached_model_efforts(choice.harness, choice.model, host.client.workspace)
        if cached_eff is not None and cached_eff.options:
            adapted = adapt_effort_options(cached_eff)
            self._last_adapted_efforts[(choice.harness, choice.model)] = adapted
            return adapted
        return self._last_adapted_efforts.get((choice.harness, choice.model))

    def _translate_effort_argument(self, choice: ForegroundChoice, argument: str) -> tuple[str, str, bool]:
        """Translate a typed effort argument onto ``(ui_level, vendor_id, clamped)``.

        Canonical ZettCode tier names (``off..ultra``) and known vendor options are mapped or clamped;
        unrecognized tokens pass straight through so vendor confirmation produces its exact error message.
        """
        cleaned = argument.strip()
        adapted = self._adapted_for_choice(choice)
        if adapted is None or not adapted.levels:
            return canonical_effort_name(cleaned), cleaned, False
        lowered = cleaned.lower()
        if (
            cleaned in adapted.to_vendor
            or lowered in adapted.to_vendor
            or cleaned in adapted.to_canonical
            or lowered in adapted.to_canonical
            or lowered in CANONICAL_EFFORTS
        ):
            return resolve_requested_effort(cleaned, adapted)
        return cleaned, cleaned, False

    async def harness_effort(self, argument: str) -> CommandResult:
        """Adapt vendor effort options onto ZettCode's canonical scale and confirm on the binding."""
        from zettcode.sdk.external_session import ForegroundSession

        host = self._host
        choice = host._foreground_choice
        assert choice is not None
        session = host._foreground_session
        if (
            session is None
            and host._harness_draft
            and not any(item.argument == choice.argument for item in host._external_model_choices())
        ):
            raise ValueError(f"{choice.argument} is no longer offered. Use /model to choose again.")

        if argument:
            prev_staged = host._staged_foreground_switch if host._turn_running else None
            target_choice = prev_staged[0] if prev_staged is not None and prev_staged[0] is not None else choice
            if self._adapted_for_choice(target_choice) is None and argument.strip().lower() in CANONICAL_EFFORTS:
                # Fetch effort options once if a canonical ZettCode tier was typed before opening the picker.
                from zettcode.harness import HarnessUnavailable
                from zettcode.sdk.errors import ConfigurationError

                try:
                    if session is not None and not host._turn_running:
                        raw_levels = await session.efforts()
                    else:
                        backend = _app_attr("external_backends", external_backends)().get(target_choice.harness)
                        if backend is not None and not backend.descriptor.capabilities.bound_effort:
                            raw_levels = await ForegroundSession.draft_efforts(
                                host.client.workspace,
                                target_choice.harness,
                                target_choice.model,
                                workspace_write=host._foreground_workspace_write,
                                collaboration_mode=host._foreground_collaboration,
                            )
                        else:
                            raw_levels = EffortOptions()
                    if raw_levels.options:
                        self._last_adapted_efforts[(target_choice.harness, target_choice.model)] = adapt_effort_options(
                            raw_levels
                        )
                except (ConfigurationError, HarnessUnavailable):
                    raise
                except Exception:  # noqa: BLE001
                    pass

            previous_ui = host._foreground_effort
            staged_only = False
            if host._turn_running and session is not None:
                from zettcode.sdk.errors import ConfigurationError
                from zettcode.sdk.external_effort import valid_effort_id

                if (
                    cached_model_supports_effort(target_choice.harness, target_choice.model, host.client.workspace)
                    is False
                ):
                    raise ConfigurationError(
                        f"{target_choice.title} does not offer reasoning effort for {target_choice.model}."
                    )
                adapted_mid = self._adapted_for_choice(target_choice)
                cleaned_arg = argument.strip()
                if adapted_mid is not None and adapted_mid.levels:
                    ui_level, vendor_effort, clamped = resolve_requested_effort(cleaned_arg, adapted_mid)
                else:
                    if not valid_effort_id(cleaned_arg) or cleaned_arg.lower() not in CANONICAL_EFFORTS:
                        raise ConfigurationError(
                            f"Unknown or unverified reasoning effort {cleaned_arg!r}; wait for the turn to finish or choose a valid tier."
                        )
                    ui_level = canonical_effort_name(cleaned_arg)
                    vendor_effort = (
                        "none" if (target_choice.harness == "codex" and ui_level == "off") else cleaned_arg.lower()
                    )
                    clamped = False
                base_prev_choice = prev_staged[3] if prev_staged is not None else choice
                base_prev_effort = prev_staged[4] if prev_staged is not None else previous_ui
                staged_choice_val = prev_staged[0] if prev_staged is not None else None
                host._staged_foreground_switch = (
                    staged_choice_val,
                    ui_level,
                    vendor_effort,
                    base_prev_choice,
                    base_prev_effort,
                )
                staged_only = True
            else:
                ui_level, vendor_effort, clamped = self._translate_effort_argument(choice, argument)
                if session is None:
                    draft_title = host._normalized_draft_title(host._foreground_draft_title)
                    title_kw: dict[str, Any] = {"title": draft_title} if draft_title is not None else {}
                    session = await ForegroundSession.create_with_effort(
                        host.client.workspace,
                        choice.harness,
                        choice.model,
                        vendor_effort,
                        workspace_write=host._foreground_workspace_write,
                        collaboration_mode=host._foreground_collaboration,
                        **title_kw,
                    )
                    host._bind_foreground_effort_session(session)
                else:
                    await session.use_effort(vendor_effort)

            adapted_now = self._adapted_for_choice(target_choice)
            if adapted_now is not None and adapted_now.levels:
                host._foreground_effort_levels = adapted_now.levels
            host._foreground_effort = ui_level
            host.root.sync_ultra_breathe()
            clamp_note = f" (adapted from {argument.strip()})" if clamped else ""
            verb = "staged" if staged_only else "confirmed"
            host.transcript.notice(
                f"{target_choice.title} {verb} reasoning effort {ui_level}{clamp_note} for the next turn."
            )
            scale = host._foreground_effort_levels or CANONICAL_EFFORTS
            anim_from = previous_ui or (adapted_now.current if adapted_now is not None else None)
            if anim_from and anim_from != ui_level and anim_from in scale and ui_level in scale:
                host.start_effort_animation(anim_from, ui_level)
            host._sync_primary_workbench()
            return CommandResult(relayout=True)

        if session is None:
            backend = _app_attr("external_backends", external_backends)().get(choice.harness)
            if backend is not None and backend.descriptor.capabilities.bound_effort:
                draft_title = host._normalized_draft_title(host._foreground_draft_title)
                title_kw = {"title": draft_title} if draft_title is not None else {}
                session, levels = await ForegroundSession.bind_efforts(
                    host.client.workspace,
                    choice.harness,
                    choice.model,
                    workspace_write=host._foreground_workspace_write,
                    collaboration_mode=host._foreground_collaboration,
                    **title_kw,
                )
                host._bind_foreground_effort_session(session)
            else:
                levels = await ForegroundSession.draft_efforts(
                    host.client.workspace,
                    choice.harness,
                    choice.model,
                    workspace_write=host._foreground_workspace_write,
                    collaboration_mode=host._foreground_collaboration,
                )
            raw_current = levels.current
        else:
            levels = await session.efforts()
            raw_saved = session.saved_effort()
            if raw_saved is not None and all(level.id != raw_saved for level in levels.options):
                host.transcript.notice(
                    f"Saved reasoning effort {raw_saved} is no longer offered; choose another level."
                )
                raw_saved = None
            raw_current = raw_saved if raw_saved is not None else levels.current

        if not levels.options:
            self._known_no_effort.add((choice.harness, choice.model))
            host.composer._hits = None
            host._refresh_completions()
            return CommandResult(message=f"{choice.title} does not offer reasoning effort for {choice.model}.")

        adapted = adapt_effort_options(EffortOptions(levels.options, raw_current))
        self._last_adapted_efforts[(choice.harness, choice.model)] = adapted
        host._foreground_effort_levels = adapted.levels

        def select(level: str) -> None:
            host.close_page()
            if host._foreground_choice == choice and host._foreground_session is session:
                host.submit(f"/effort {level}", command=True)

        page = EffortPage(
            adapted.levels,
            adapted.current,
            notes=adapted.notes,
            on_select=select,
            on_cancel=host.close_page,
        )
        return CommandResult(widget=bottom_panel(page, rows=EFFORT_ROWS))

    def bind_foreground_effort_session(self, session: ForegroundSession) -> None:
        host = self._host
        host._foreground_session = session
        host._foreground_draft_title = None
        host._harness_draft = False
        host._sync_messaging()
        host.composer._hits = None
        host._refresh_completions()
        host._sync_primary_workbench()

    async def stream_external_side_answer(self, answer: SideAnswer) -> None:
        """Answer a ``/btw`` side question using recent ``ExternalHistory`` context without mutating the session."""
        from zettcode.sdk.external_title import ask_external_side

        host = self._host
        panel = host.side_answer_panel
        session = host._foreground_session
        context_lines: list[str] = []
        if session is not None:
            with contextlib.suppress(Exception):
                page = await asyncio.to_thread(session.history, limit=40)
                for ev in page.events:
                    if ev.kind == "user" and isinstance(t := ev.payload.get("text"), str) and t.strip():
                        context_lines.append(f"User: {t.strip()[:600]}")
                    elif ev.kind == "assistant" and isinstance(t := ev.payload.get("text"), str) and t.strip():
                        context_lines.append(f"Assistant: {t.strip()[:600]}")
        prompt_text = answer.question
        if context_lines:
            joined = "\n".join(context_lines[-16:])
            prompt_text = (
                f"Side question about the current external conversation:\n\n"
                f"<conversation_excerpt>\n{joined}\n</conversation_excerpt>\n\n"
                f"Question: {answer.question}"
            )

        def _on_delta(text: str) -> None:
            answer.body += text
            if panel.answer is answer:
                panel.body.append(text)
                panel.refresh()

        def _on_activity(label: str) -> None:
            answer.activity = label
            if panel.answer is answer:
                panel.refresh()

        def _on_tool_start(call_id: str, name: str) -> None:
            answer.tools[call_id] = name

        def _on_tool_end(call_id: str) -> None:
            answer.tools.pop(call_id, None)

        try:
            answer.activity = "Waiting for model"
            if panel.answer is answer:
                panel.refresh()
            reply = await ask_external_side(
                host.client,
                prompt_text,
                on_delta=_on_delta,
                on_activity=_on_activity,
                on_tool_start=_on_tool_start,
                on_tool_end=_on_tool_end,
            )
            if reply and answer.body != reply:
                answer.body = reply
                if panel.answer is answer:
                    panel.body.set_text(reply)
            answer.state = "answered"
            answer.activity = ""
        except asyncio.CancelledError:
            answer.state = "stopped"
            answer.activity = ""
            raise
        except Exception as error:  # noqa: BLE001
            answer.state = "failed"
            answer.activity = describe_error(error)
        finally:
            answer.ended = monotonic()
            if panel.answer is answer:
                panel.refresh()

    # -- foreground submit routing & turn execution -------------------------

    def route_submit(self, value: str, *, command: bool, explicit_command: bool | None) -> tuple[bool | None, bool]:
        """Handle a submission when the primary view has an external foreground choice selected."""
        host = self._host
        choice = host._foreground_choice
        if choice is None:
            return None, command
        if host._busy:
            if command and host._turn_running:
                surface = host._input_surface()
                route = surface.route_submit(value)
                if isinstance(route, BlockedCommandRoute):
                    host.flash(route.reason, level="error")
                    return False, command
                if isinstance(route, HostCommandRoute) and route.command.busy_policy(route.argument) == "now":
                    from .widgets.harness_approval_page import HarnessApprovalPage
                    from .widgets.live_question_page import LiveQuestionPage

                    widget = next(screen.widget for screen in reversed(host.app.screens) if screen.interactive)
                    if not any(
                        (isinstance(child, LiveQuestionPage) and child.foreground)
                        or isinstance(child, HarnessApprovalPage)
                        for child in walk(widget)
                    ):
                        host._run_command_now(route.command, route.argument, draft=value)
                        return True, command
            if not command and host._turn_running and host._foreground_session is not None:
                parts = tuple(host.composer.parts())
                if value.strip() or carries_image(parts):
                    backend = _app_attr("external_backends", external_backends)().get(choice.harness)
                    if carries_image(parts) and (backend is None or backend.descriptor.capabilities.text_only):
                        host.flash(
                            f"{choice.title} foreground sessions take plain text only (no images).", level="error"
                        )
                        return False, command
                    return host._queue_follow_up(FollowUp(value, parts or (value,)), slot=host._editing_slot), command
            host._refuse_busy()
            return False, command
        if explicit_command is False:
            return host._submit_foreground(value), command
        route = host._input_surface().route_submit(value)
        if isinstance(route, HostCommandRoute):
            return None, True
        if isinstance(route, BlockedCommandRoute):
            host.flash(route.reason, level="error")
            return False, command
        if isinstance(route, (HarnessCommandRoute, PromptRoute)):
            return host._submit_foreground(value), command
        return None, command

    def submit_foreground(self, value: str) -> bool:
        """Validate without expanding host references, then reserve the foreground request slot."""
        host = self._host
        parts = tuple(host.composer.parts())
        if not value.strip() and not carries_image(parts):
            return False
        choice = host._foreground_choice
        assert choice is not None
        if host._harness_draft and not any(item.argument == choice.argument for item in host._external_model_choices()):
            host.flash(f"{choice.argument} is no longer offered. Use /model to choose again.", level="error")
            return False
        backend = _app_attr("external_backends", external_backends)().get(choice.harness)
        if carries_image(parts) and (backend is None or backend.descriptor.capabilities.text_only):
            host.flash(f"{choice.title} foreground sessions take plain text only (no images).", level="error")
            return False
        host._harness_draft = False
        host._foreground_retry_text = None
        host._refresh_completions()
        host._start_foreground(value, parts=parts)
        return True

    def start_foreground_relay(self, relayed: Relayed) -> None:
        self._host._start_foreground(relayed.text, relayed=relayed)

    def _build_foreground_stop(self, choice: ForegroundChoice) -> asyncio.Event | None:
        from zettcode.sdk.external_session import ForegroundStop

        host = self._host
        backend = _app_attr("external_backends", external_backends)().get(choice.harness)
        live_review = host._foreground_workspace_write or host._foreground_collaboration == "plan"
        return (
            (ForegroundStop() if live_review else asyncio.Event())
            if backend is not None
            and (
                backend.descriptor.capabilities.foreground_interrupt
                or backend.descriptor.capabilities.daemon_read_only
                or (
                    backend.descriptor.capabilities.foreground_broker
                    and choice.harness in host.agent.runtime.config.trusted_foreground_harnesses
                )
            )
            and backend.descriptor.capabilities.interrupt_timeout is not None
            else None
        )

    def start_foreground(self, value: str, *, relayed: Relayed | None = None, parts: Sequence[PromptPart] = ()) -> None:
        host = self._host
        choice = host._foreground_choice
        assert choice is not None
        host._foreground_stop = self._build_foreground_stop(choice)
        host._turn_running = True
        host._set_busy(True)
        if host._visible_is_primary():
            host._activity = Activity.RUNNING
        turn = (
            host._run_foreground(value, parts=parts)
            if relayed is None
            else host._run_foreground(value, relayed=relayed)
        )
        host._task = asyncio.create_task(turn)
        host._task.add_done_callback(host._foreground_done)
        host.app.invalidate()

    def foreground_done(self, task: asyncio.Task[None]) -> None:
        # A cancellation before the coroutine first runs cannot execute its finally block.
        host = self._host
        if task.cancelled() and host._task is task:
            host._settle_queues(completed=False, turn=True)
            if host._foreground_choice is not None:
                clock = _app_attr("clock_text", clock_text)()
                host._settle_wait(
                    f"Stopped for {elapsed_text(0.0)} {SEPARATOR} {clock}",
                    turn=TurnContext("Stopped", 0.0, clock, Usage(), 0, 0),
                )
            host._finish_foreground()

    def finish_foreground(self) -> None:
        host = self._host
        host._foreground_stop = None
        host._turn_running = False
        host._set_busy(False)
        if host._visible_is_primary():
            host._activity = Activity.READY
        host._clear_primary_pending()
        flush_rename = getattr(host, "_flush_pending_external_rename", None)
        if callable(flush_rename) and host._foreground_session is not None:
            flush_rename(getattr(host._foreground_session, "id", None))
        host.composer._hits = None
        host._refresh_completions()
        host.app.invalidate()
        if host._visible_is_primary() and getattr(host, "_pending", None):
            host._start_next_command()
        elif host._visible_is_primary() and host._follow_ups and not host._follow_ups_held:
            host._start_follow_up()
        elif host._foreground_relay is not None and host._visible_is_primary():
            host._start_next_relayed()

    def _schedule_external_title_summary(
        self,
        session: ForegroundSession,
        choice: ForegroundChoice,
        *,
        question: str,
        answer: str,
    ) -> None:
        host = self._host
        is_auto_fn = getattr(session, "is_title_auto", None)
        if not callable(is_auto_fn):
            return
        try:
            if not is_auto_fn():
                return
        except Exception:  # noqa: BLE001
            return

        async def _summarize() -> None:
            title = await summarize_external_session_title(
                host.client,
                workspace=session.workspace,
                session_id=session.id,
                harness_id=choice.harness,
                model=choice.model,
                question=question,
                answer=answer,
            )
            if not title or getattr(host, "_stopping", False):
                return
            current_fg = host._foreground_session
            if current_fg is not None and getattr(current_fg, "id", None) == session.id:
                if host._visible_is_primary():
                    host._session_title = title
                if host._workbench is not None and host._primary_session_key is not None:
                    primary = host._workbench.sessions.get(host._primary_session_key)
                    if primary is not None:
                        primary.title = title
                host._sync_messaging()
                host._invalidate_workbench()
                host.app.invalidate()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(_summarize())
        self._title_tasks.add(task)
        self._title_tasks_by_sid[session.id] = task

        def _cleanup_title(done: asyncio.Task[None], sid: str = session.id) -> None:
            self._title_tasks.discard(done)
            if self._title_tasks_by_sid.get(sid) is done:
                self._title_tasks_by_sid.pop(sid, None)

        task.add_done_callback(_cleanup_title)

    async def _commit_staged_switch(self, session: ForegroundSession | None) -> None:
        from zettcode.sdk.external_session import _UNSET

        host = self._host
        staged = host._staged_foreground_switch
        host._staged_foreground_switch = None
        if staged is None or session is None:
            return
        staged_choice, staged_ui_effort, staged_vendor_effort, prev_choice, prev_ui_effort = staged
        try:
            active_session = session
            if staged_choice is not None and callable(getattr(active_session, "use_model", None)):
                if staged_vendor_effort is _UNSET:
                    active_session = await active_session.use_model(staged_choice.model)
                elif staged_vendor_effort is None:
                    active_session = await active_session.use_model(staged_choice.model, effort=None)
                else:
                    active_session = await active_session.use_model(staged_choice.model)
                    if callable(getattr(active_session, "use_effort", None)):
                        await active_session.use_effort(staged_vendor_effort)
                host._foreground_session = active_session
            elif (
                staged_vendor_effort is not _UNSET
                and staged_vendor_effort is not None
                and callable(getattr(active_session, "use_effort", None))
            ):
                await active_session.use_effort(staged_vendor_effort)
            if staged_ui_effort is not None and staged_vendor_effort is not _UNSET:
                target = staged_choice or host._foreground_choice
                if target is not None:
                    host._primary_transcript.notice(
                        f"{target.title} confirmed reasoning effort {staged_ui_effort} for the next turn."
                    )
        except Exception as error:  # noqa: BLE001 - roll back unapplied staged setting and surface failure
            host._foreground_choice = prev_choice
            if prev_choice is not None:
                host._foreground_model = prev_choice.model
            host._foreground_effort = prev_ui_effort
            host.root.sync_ultra_breathe()
            host._sync_primary_workbench()
            host._primary_transcript.error(f"Could not apply staged setting: {describe_error(error)}")

    async def run_foreground(
        self,
        value: str,
        *,
        relayed: Relayed | None = None,
        parts: Sequence[PromptPart] = (),
        shown: str | None = None,
        inline_command: bool = False,
    ) -> None:
        """Open the bound harness and stream into the transcript without calling the native client."""
        from zettcode.harness import (
            ApprovalDecision,
            AssistantText,
            EphemeralEvent,
            Prompt,
            ReasoningPreview,
            ToolCall,
            ToolOutcome,
            ToolProgress,
            UsageUpdated,
            VisibleEvent,
        )
        from zettcode.harness import Image as HarnessImage
        from zettcode.plugin_api.entries import ThinkingEntry
        from zettcode.sdk.external_session import ForegroundSession, ForegroundStop

        host = self._host
        raw_images = tuple(part for part in parts if isinstance(part, tuple))
        prompt_images = tuple(
            HarnessImage(media_type=media_type, data=base64.b64encode(data).decode("ascii"))
            for data, media_type in raw_images
        )
        prompt_payload = Prompt(value, prompt_images)

        task = asyncio.current_task()
        choice = host._foreground_choice
        assert choice is not None
        backends = _app_attr("external_backends", external_backends)()
        all_harness_titles = {choice.title, *(b.title for b in backends.values())}
        now_monotonic = _app_attr("monotonic", monotonic)
        started = now_monotonic()
        outcome = f"{choice.title} failed"
        completed = False
        streamed = False
        reply_chunks: list[str] = []
        preview: MarkdownEntry | None = None
        thinking_preview: ThinkingEntry | None = None
        tool_calls = 0
        failed_tools = 0
        before_usage = host._foreground_usage
        turn_summary: TurnContext | None = None
        was_first_turn = False
        inline_command_turn = inline_command
        if inline_command_turn:
            host._foreground_stop = self._build_foreground_stop(choice)
            host._turn_running = True

        def on_preview(delta: str | None) -> None:
            nonlocal preview
            if preview is not None or delta is not None:
                preview = host._primary_transcript.preview_answer(preview, delta)
                host.app.invalidate()

        def clear_thinking_preview() -> None:
            nonlocal thinking_preview
            if thinking_preview is not None:
                thinking_preview = host._primary_transcript.preview_thinking(thinking_preview, None)
                host.app.invalidate()

        def on_ephemeral(event: EphemeralEvent) -> None:
            nonlocal thinking_preview
            if isinstance(event, ReasoningPreview):
                if thinking_preview is not None or event.delta is not None:
                    thinking_preview = host._primary_transcript.preview_thinking(thinking_preview, event.delta)
                    host.app.invalidate()
            elif isinstance(event, ToolProgress):
                host._primary_transcript.append_tool_progress(event.call_id, event.text)
                host.app.invalidate()
            elif isinstance(event, UsageUpdated):
                if session is not None and host._foreground_session is session:
                    updated = host._foreground_usage.with_live(event)
                    if updated != host._foreground_usage:
                        host._foreground_usage = updated
                        host.app.invalidate()

        def on_plan(items: tuple[tuple[str, str], ...]) -> None:
            if host._foreground_choice is choice:
                host._foreground_tasks = items
                host._refresh_tasks()

        def on_event(event: VisibleEvent) -> None:
            nonlocal streamed, tool_calls, failed_tools
            on_preview(None)
            clear_thinking_preview()
            if isinstance(event, AssistantText) and event.text:
                streamed = True
                reply_chunks.append(event.text)
            if isinstance(event, ToolCall):
                tool_calls += 1
            elif isinstance(event, ToolOutcome) and event.error:
                failed_tools += 1
            draw_event(host._primary_transcript, event, harness=choice.harness, on_plan=on_plan)
            host.app.invalidate()

        messenger: SessionLink | None = None
        detach: Callable[[], None] | None = None
        session: ForegroundSession | None = None
        created_draft_title: str | None = host._foreground_draft_title
        fresh_codex_write = (
            choice.harness == "codex" and host._foreground_workspace_write and host._foreground_session is None
        )
        observed = False

        def sync_auto_title() -> None:
            if relayed is not None or session is None or host._foreground_session is not session:
                return
            if getattr(session, "id", None) in getattr(host, "_pending_external_renames", {}):
                return
            read_title = getattr(session, "saved_title", None)
            saved = read_title() if callable(read_title) else None
            if not saved:
                return
            placeholders = {None, "", "New session", UNTITLED_SESSION, *all_harness_titles}
            if host._visible_is_primary() and host._session_title in placeholders:
                host._session_title = saved
            if host._workbench is not None and host._primary_session_key is not None:
                primary = host._workbench.sessions.get(host._primary_session_key)
                if primary is not None and primary.title in placeholders:
                    primary.title = saved
            host._sync_messaging()
            host._invalidate_workbench()

        def ready() -> None:
            nonlocal fresh_codex_write
            fresh_codex_write = False
            sync_auto_title()
            host._sync_messaging()

        def on_commands(commands: tuple[HarnessCommand, ...]) -> None:
            host._update_foreground_commands(choice.harness, commands)

        try:
            if relayed is None:
                host._primary_transcript.user_message(shown or value, images=raw_images)
            else:
                host._primary_transcript.relayed_message(relayed)
            host._primary_transcript.wait_for_model(choice.title, tips=False)
            session = host._foreground_session
            if session is None:
                draft_title = host._normalized_draft_title(host._foreground_draft_title)
                created_draft_title = draft_title
                title_kw: dict[str, Any] = {"title": draft_title} if draft_title is not None else {}
                session = ForegroundSession.create(
                    host.client.workspace,
                    choice.harness,
                    choice.model,
                    workspace_write=host._foreground_workspace_write,
                    collaboration_mode=host._foreground_collaboration,
                    **title_kw,
                )
                host._foreground_session = session
                host._foreground_draft_title = None
                was_first_turn = relayed is None
                host._sync_messaging()
                host._sync_primary_workbench()
            else:
                was_first_turn = relayed is None and _is_zero_turn_session(session)

            def is_current() -> bool:
                return (
                    (inline_command_turn or host._task is task)
                    and host._foreground_session is session
                    and host._foreground_choice is not None
                    and host._foreground_choice.harness == choice.harness
                )

            def _host_permission() -> str:
                raw = getattr(host.client, "permission", None)
                return raw.strip().lower() if isinstance(raw, str) else ""

            async def approve(request: ApprovalRequest, capability: ApprovalCapability) -> ApprovalDecision:
                from zettcode.harness import ApprovalCapability as _ApprovalCapability

                perm = _host_permission()
                if perm == "full":
                    return (
                        ApprovalDecision.FULL if capability is _ApprovalCapability.FULL else ApprovalDecision.ALLOW_ONCE
                    )
                if perm == "deny":
                    return ApprovalDecision.DENY
                if choice.harness == "codex" and any(not active_task.done() for active_task in host._now_tasks):
                    return ApprovalDecision.DENY
                return await host._foreground_approval(
                    choice.title, request, capability, is_current=is_current, codex=choice.harness == "codex"
                )

            async def ask(request: QuestionRequest) -> tuple[QuestionAnswer, ...] | None:
                # A busy command or open Needs you modal may already own the screen. Do not open a
                # question underneath a panel that is already on its way.
                if any(not active_task.done() for active_task in host._now_tasks):
                    host._primary_transcript.notice("External question declined because another panel is opening.")
                    host.app.invalidate()
                    return None
                return await host._foreground_question(
                    choice.title, request, is_current=is_current, codex=choice.harness == "codex"
                )

            backend = backends.get(choice.harness)
            present_preview = (
                on_preview if backend is not None and backend.descriptor.capabilities.foreground_preview else None
            )
            stop = host._foreground_stop
            if isinstance(stop, ForegroundStop) and host.app.presenting:
                detach = host.app.on_presentation_end(stop.revoke)
            if relayed is not None and not (host._foreground_broker_binding() is session and host._messaging_live):
                raise RuntimeError("This foreground session is no longer accepting broker messages")
            approve_cb = approve if (host.app.presenting or _host_permission() in ("full", "deny")) else None
            if host._foreground_broker_binding(allow_unbound=relayed is None) is session:
                messenger = host.messenger if host._messaging_live else None

                def messaging_current() -> bool:
                    return (
                        host._messaging_live
                        and host.messenger is messenger
                        and is_current()
                        and host._foreground_broker_binding() is session
                    )

                tools: tuple[Tool, ...] = ()
                if messenger is not None:
                    messenger.answering = relayed
                    tools = messaging_tools(
                        messenger, session.id, messaging_current, messaging_only=choice.harness == "codex"
                    )
                end = await session.prompt(
                    prompt_payload,
                    on_event=on_event,
                    stop=stop,
                    on_approval=approve_cb,
                    on_question=ask if host.app.presenting else None,
                    is_current=messaging_current if relayed is not None else is_current,
                    tools=tools,
                    relayed=relayed,
                    on_preview=present_preview,
                    on_ephemeral=on_ephemeral,
                    on_ready=ready,
                    on_commands=on_commands,
                )
            elif stop is not None:
                end = await session.prompt(
                    prompt_payload,
                    on_event=on_event,
                    on_approval=approve_cb,
                    on_question=ask if host.app.presenting else None,
                    stop=stop,
                    on_preview=present_preview,
                    on_ephemeral=on_ephemeral,
                    on_ready=ready,
                    on_commands=on_commands,
                )
            elif host.app.presenting or approve_cb is not None:
                end = await session.prompt(
                    prompt_payload,
                    on_event=on_event,
                    on_approval=approve_cb,
                    on_question=ask if host.app.presenting else None,
                    on_preview=present_preview,
                    on_ephemeral=on_ephemeral,
                    on_ready=ready,
                    on_commands=on_commands,
                )
            else:
                end = await session.prompt(
                    prompt_payload,
                    on_event=on_event,
                    on_preview=present_preview,
                    on_ephemeral=on_ephemeral,
                    on_ready=ready,
                    on_commands=on_commands,
                )
            on_preview(None)
            clear_thinking_preview()
            sync_auto_title()
            staged_pending = host._staged_foreground_switch is not None
            if host._foreground_session is session:
                host._foreground_usage = before_usage.observe(end.telemetry)
                if end.telemetry is not None and not staged_pending:
                    host._foreground_model = end.telemetry.model or host._foreground_model
                    if end.telemetry.effort:
                        host._foreground_effort = canonical_effort_name(end.telemetry.effort)
                observed = True
            if end.interrupted:
                elapsed = _app_attr("monotonic", monotonic)() - started
                clock = _app_attr("clock_text", clock_text)()
                outcome = f"Stopped for {elapsed_text(elapsed)} {SEPARATOR} {clock}"
                host._primary_transcript.complete_thinking()
                host._primary_transcript.summarize_changes(host.client.workspace)
                turn_usage = self.external_turn_usage(before_usage, end.telemetry)
                turn_summary = TurnContext("Stopped", elapsed, clock, turn_usage, tool_calls, failed_tools)
            elif end.error:
                elapsed = _app_attr("monotonic", monotonic)() - started
                clock = _app_attr("clock_text", clock_text)()
                outcome = f"Failed for {elapsed_text(elapsed)} {SEPARATOR} {clock}"
                host._primary_transcript.complete_thinking()
                host._primary_transcript.error(end.error)
                turn_usage = self.external_turn_usage(before_usage, end.telemetry)
                turn_summary = TurnContext("Failed", elapsed, clock, turn_usage, tool_calls, failed_tools)
            else:
                elapsed = _app_attr("monotonic", monotonic)() - started
                clock = _app_attr("clock_text", clock_text)()
                outcome = f"Processed for {elapsed_text(elapsed)} {SEPARATOR} {clock}"
                completed = True
                host._primary_transcript.complete_thinking()
                if end.text and not streamed:
                    host._primary_transcript.append_answer(end.text)
                    reply_chunks.append(end.text)
                if host._primary_transcript.turn_said_nothing():
                    host._primary_transcript.notice(f"{choice.title} returned no reply.")
                host._primary_transcript.summarize_changes(host.client.workspace)
                turn_usage = self.external_turn_usage(before_usage, end.telemetry)
                turn_summary = TurnContext("Processed", elapsed, clock, turn_usage, tool_calls, failed_tools)
                if (
                    was_first_turn
                    and session is not None
                    and getattr(session, "id", None) not in getattr(host, "_pending_external_renames", {})
                ):
                    self._schedule_external_title_summary(
                        session,
                        choice,
                        question=shown or value,
                        answer="".join(reply_chunks),
                    )
        except asyncio.CancelledError:
            elapsed = _app_attr("monotonic", monotonic)() - started
            clock = _app_attr("clock_text", clock_text)()
            outcome = f"Stopped for {elapsed_text(elapsed)} {SEPARATOR} {clock}"
            turn_summary = TurnContext("Stopped", elapsed, clock, Usage(), tool_calls, failed_tools)
        except Exception as error:
            logger.exception("foreground_turn.failed")
            elapsed = _app_attr("monotonic", monotonic)() - started
            clock = _app_attr("clock_text", clock_text)()
            outcome = f"Failed for {elapsed_text(elapsed)} {SEPARATOR} {clock}"
            host._primary_transcript.complete_thinking()
            host._primary_transcript.error(f"{choice.title}: {describe_error(error)}")
            turn_summary = TurnContext("Failed", elapsed, clock, Usage(), tool_calls, failed_tools)
            if (
                fresh_codex_write
                and relayed is None
                and host._task is task
                and host._foreground_choice is choice
                and host._foreground_session is session
            ):
                host._foreground_session = None
                host._foreground_draft_title = created_draft_title
                host._harness_draft = True
                host._foreground_retry_text = value
                host.composer._hits = None
                host._refresh_completions()
                host._sync_primary_workbench()
                host._primary_transcript.notice(
                    "Your prompt is saved. Run /codex read-only, then press Enter to resubmit."
                )
        finally:
            on_preview(None)
            clear_thinking_preview()
            if not observed and session is not None and host._foreground_session is session:
                host._foreground_usage = before_usage.observe(None)
            if detach is not None:
                detach()
            if messenger is not None:
                messenger.answering = None
            await self._commit_staged_switch(session)
            flush_rename_async = getattr(host, "_flush_pending_external_rename_async", None)
            if callable(flush_rename_async) and session is not None:
                await flush_rename_async(getattr(session, "id", None))
            host._close_run()
            host._settle_queues(completed=completed, turn=True)
            host._settle_wait(outcome, turn=turn_summary)
            host._clear_primary_pending()
            if inline_command_turn:
                host._foreground_stop = None
                host._turn_running = False
                host.composer._hits = None
                host._refresh_completions()
            else:
                host._finish_foreground()

    @staticmethod
    def external_turn_usage(before: ExternalUsage, telemetry: object) -> Usage:
        """Build a per-turn Usage snapshot from external TurnTelemetry for the settled turn line."""
        if not isinstance(telemetry, TurnTelemetry):
            return Usage()
        inp = tokens(telemetry.input_tokens)
        out = tokens(telemetry.output_tokens)
        cached = tokens(telemetry.cached_input_tokens)
        if telemetry.thread_totals:
            baseline = before.thread_baseline()
            if baseline is None:
                return Usage()
            inp = max(0, inp - baseline[0]) if inp is not None else None
            out = max(0, out - baseline[1]) if out is not None else None
            if before.cache is None and baseline[0] > 0:
                cached = None
            elif cached is not None:
                prev_cached = before.cache.read_tokens if before.cache is not None else 0
                cached = max(0, cached - prev_cached)
        if inp is None and out is None:
            return Usage()
        input_total = inp or 0
        cache_ok = cached is not None and input_total > 0 and cached <= input_total
        seconds = generation_seconds(telemetry.generation_seconds)
        if seconds is None and not telemetry.thread_totals:
            seconds = before.cumulative_window(generation_seconds(telemetry.generation_total_seconds))
        calls = tokens(telemetry.requests)
        requests = calls if calls is not None and calls > 0 and not telemetry.thread_totals else 1
        return Usage(
            input_tokens=input_total,
            output_tokens=out or 0,
            cache_read_tokens=cached if cache_ok and cached is not None else 0,
            seconds=seconds or 0.0,
            requests=requests,
            cache_reported=cache_ok,
        )

    # -- shutdown helpers ---------------------------------------------------

    def revoke_stop_on_shutdown(self) -> None:
        host = self._host
        if host._foreground_stop is not None and (
            host._foreground_workspace_write or host._foreground_collaboration == "plan"
        ):
            host._foreground_stop.set()

    async def stop_background_tasks(self) -> None:
        host = self._host
        catalog = host._foreground_catalog_task
        if catalog is not None and not catalog.done():
            catalog.cancel()
            await asyncio.gather(catalog, return_exceptions=True)
        input_tasks = list(host._foreground_input_tasks.values())
        host._foreground_input_tasks.clear()
        for task in input_tasks:
            if not task.done():
                task.cancel()
        if input_tasks:
            await asyncio.gather(*input_tasks, return_exceptions=True)
        title_tasks = list(self._title_tasks)
        self._title_tasks.clear()
        for task in title_tasks:
            if not task.done():
                task.cancel()
        if title_tasks:
            await asyncio.gather(*title_tasks, return_exceptions=True)

    def static_choices(self) -> tuple[ForegroundChoice, ...]:
        """Load the cached/static foreground harness catalog using the app module's patchable symbol."""
        fn = _app_attr("foreground_choices", foreground_choices)
        default_fn = _app_attr("_DEFAULT_FOREGROUND_CHOICES", foreground_choices)
        if fn is default_fn:
            return fn(self._host.client.workspace)
        return fn()

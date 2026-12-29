"""Foreground external-harness controller owned by :class:`ZettCodeApp`.

Encapsulates model and input-catalog discovery, input surface construction,
``/model`` / ``/effort`` / ``/export`` dispatch, and foreground turn execution
for external harnesses (Claude Code, Codex, AGY) while keeping the host's
state fields and forwarding methods 100% compatible with existing mixins and tests.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

from zettcode.daemon.external_usage import ExternalUsage, generation_seconds, tokens
from zettcode.error_text import describe_error
from zettcode.harness import HarnessCommand, HarnessInputCatalog, TurnTelemetry
from zettcode.mention import MentionProvider
from zettcode.messaging.relayed import Relayed
from zettcode.plugin_api.commands import Command, CommandResult
from zettcode.plugin_api.state import Activity, TurnContext
from zettcode.presenters.text import clock_text, elapsed_text
from zettcode.prompt import PromptPart, carries_image
from zettcode.sdk.harnesses import external_backends, sanitize_commands
from zettcode.sdk.types import Usage
from zettcode.tui import SEPARATOR, CompletionItem, walk
from zettcode.wording import UNTITLED_SESSION

from .followups import FollowUp
from .foreground import (
    ForegroundChoice,
    codex_workspace_write_supported,
    discover_foreground_catalogs,
    discover_foreground_choices,
    draw_event,
    foreground_choices,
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

logger = logging.getLogger("zettcode.terminal")


def _app_attr(name: str, default: Any) -> Any:
    """Read a module attribute via ``zettcode.app.ui.app`` so test monkeypatches propagate."""
    mod = sys.modules.get("zettcode.app.ui.app")
    return getattr(mod, name, default) if mod is not None else default


class ForegroundHarnessController:
    """Orchestrates foreground external-harness discovery, commands, and turns for :class:`ZettCodeApp`."""

    def __init__(self, host: ZettCodeApp) -> None:
        self._host = host

    # -- model & input discovery --------------------------------------------

    def model_draft_active(self) -> bool:
        """Return whether the visible or shell draft can still choose a harness model."""
        host = self._host
        return host._harness_draft or host._active_workbench_draft() is not None

    def start_model_discovery(self, *, retry: bool = False) -> None:
        """Probe on demand; only explicitly opening the picker retries a failed probe."""
        host = self._host
        if not host._model_draft_active():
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

    async def discover_model_catalog(self) -> None:
        host = self._host
        draft = host._active_workbench_draft()
        workspace = draft.workspace if draft is not None else host.client.workspace
        discover_fn = _app_attr("discover_foreground_choices", discover_foreground_choices)
        default_discover_fn = _app_attr("_DEFAULT_DISCOVER_FOREGROUND_CHOICES", discover_foreground_choices)
        if discover_fn is default_discover_fn:
            catalog, host._foreground_catalog_fallback, discovered_inputs = await discover_foreground_catalogs(
                workspace
            )
            for harness_id, input_catalog in discovered_inputs.items():
                host._record_discovered_input(harness_id, workspace, input_catalog)
        else:
            catalog, host._foreground_catalog_fallback = await discover_fn(workspace)
        prefix = COMMAND_PREFIX.fullmatch(host.composer.text[: host.composer.token_start()])
        # Refresh an open inline model menu, or one whose prefix matched no rows yet. Do not undo Escape.
        refresh_inline = bool(
            host._model_draft_active()
            and prefix
            and prefix.group(1) == "/model"
            and (host.completions.visible or not host.composer.completion_candidates())
        )
        host._foreground_catalog = catalog
        if not host._model_draft_active():
            return  # The first submitted turn (or a resume) already fixed the binding.
        if host._harness_draft:
            current = host._foreground_choice
            if current is not None:
                updated = next((item for item in host._foreground_catalog if item.argument == current.argument), None)
                if updated is not None:
                    host._foreground_choice = updated
                else:
                    # Do not silently send the next draft to a different model or to the native provider.
                    host.flash(f"{current.argument} is no longer offered. Use /model to choose again.", level="error")
        pages = [
            widget for screen in host.app.screens for widget in walk(screen.widget) if isinstance(widget, ModelPage)
        ]
        # Refresh only the picker of the surface being looked at: a hidden draft or a bound secondary
        # session keeps its own choices even if a probe started before the view changed.
        draft = host._active_workbench_draft()
        if pages:
            if draft is not None:
                from .secondary_host import SecondaryCommandHost

                client = SecondaryCommandHost(host, draft).client
                workbench_current = host._workbench_draft_choice(draft)
                for widget in pages:
                    widget.update_choices(client, host._foreground_catalog, current=workbench_current, bound=False)
            elif host._visible_is_primary() and host._harness_draft:
                for widget in pages:
                    widget.update_choices(
                        host.client, host._foreground_catalog, current=host._foreground_choice, bound=False
                    )
        host.composer._hits = None
        if refresh_inline:
            host._refresh_completions(keep_selection=True)
        host.app.request_layout()

    def external_model_choices(self) -> tuple[ForegroundChoice, ...]:
        """Offer the same external choices inline, in the picker, and as command arguments."""
        host = self._host
        if not host._harness_draft:
            return (host._foreground_choice,) if host._foreground_choice is not None else ()
        return host._foreground_catalog or ()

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
                choice = host._workbench_draft_choice(active)
                if choice is not None:
                    return (
                        CompletionItem(
                            choice.argument,
                            label=choice.label,
                            description=f"using {choice.title} harness · session model · fixed for this session",
                            final=True,
                            current=True,
                        ),
                    )
            return items
        host._start_model_discovery()
        current = host._foreground_choice
        bound = current is not None and not host._harness_draft
        native = () if bound else tuple(item for item in items if not host._external_model_argument(item.value))
        external = tuple(
            CompletionItem(
                choice.argument,
                label=choice.label,
                description=f"using {choice.title} harness · session model"
                + (" · fixed for this session" if bound else ""),
                final=True,
                current=choice == current,
            )
            for choice in host._external_model_choices()
        )
        return (*native, *external)

    @staticmethod
    def external_model_argument(argument: str) -> bool:
        """Reserve installed harness prefixes; other colons can occur in native model names."""
        prefix, separator, _ = argument.partition(":")
        return bool(separator and prefix in _app_attr("external_backends", external_backends)())

    async def harness_model(self, argument: str) -> CommandResult | None:
        """Handle external model selection; leave native-only behavior to the registered command."""
        host = self._host
        backends = _app_attr("external_backends", external_backends)()
        current = host._foreground_choice
        bound = current is not None and not host._harness_draft
        if not argument:
            host._start_model_discovery(retry=True)
        elif host._external_model_argument(argument):
            host._start_model_discovery()
        if (
            argument
            and host._harness_draft
            and host._external_model_argument(argument)
            and not any(choice.argument == argument for choice in host._external_model_choices())
        ):
            # A dynamic catalog (Codex, AGY) may still be probing: a qualified ID given directly
            # must wait for that probe instead of being rejected as unknown.
            task = host._foreground_catalog_task
            if task is None and any(
                backend.model_discovery or backend.catalog_discovery for backend in backends.values()
            ):
                host._start_model_discovery()
                task = host._foreground_catalog_task
            if task is not None:
                try:
                    # The probe belongs to the shell, not to this one command: Ctrl-C cancels the
                    # command and must leave the catalog probe running for the next open.
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    if not task.cancelled():
                        raise
        choices = host._external_model_choices()
        if argument:
            if current is not None and not host._harness_draft:
                if argument == current.argument:
                    return CommandResult()
                raise ValueError(f"{current.title} cannot switch models in this session. Use /new.")
            if not host._external_model_argument(argument):
                return None
            if not host._harness_draft:
                raise ValueError("This session is bound to ZettCode. Use /new to choose another harness.")
            choice = next((choice for choice in choices if choice.argument == argument), None)
            if choice is None:
                title = backends[argument.partition(":")[0]].title
                raise ValueError(f"Unknown or unavailable {title} model: {argument}")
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
            bound=bound,
        )
        return CommandResult(widget=bottom_panel(page, rows=14))

    def select_foreground(self, choice: ForegroundChoice) -> None:
        """Apply an actual external picker row, never a guess from a native model name."""
        host = self._host
        host.close_page()
        if not host._harness_draft:
            if choice != host._foreground_choice:
                host.flash("The harness is already bound. Use /new to choose another.", level="error")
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
        host._foreground_choice = choice
        # Native turn hooks are not fired by a picker or a foreground turn: their host client still
        # points at the native placeholder, not the vendor conversation.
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

    def input_surface(self) -> InputSurface:
        """Return the slash-command and ``@``-mention surface for the active harness."""
        host = self._host
        backends = _app_attr("external_backends", external_backends)()
        active = host._workbench.active_session() if host._workbench is not None else None
        harness_id: str | None = None
        harness_title = ""
        workspace = host.client.workspace
        session_mode = host._active_session_mode()
        if active is not None and not active.is_primary_local:
            if active.runtime_kind == "external" and active.harness_id:
                harness_id = active.harness_id
                workspace = active.workspace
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

    def record_discovered_input(self, harness_id: str, workspace: Path, discovered: HarnessInputCatalog) -> None:
        host = self._host
        cache_key = host._foreground_input_key(harness_id, workspace)
        host._foreground_input_discovered.add(cache_key)
        existing = host._foreground_inputs.get(cache_key)
        if existing is not None:
            merged_commands = sanitize_commands((*discovered.commands, *existing.commands))
            merged_mentions = discovered.mentions or existing.mentions
            catalog = HarnessInputCatalog(commands=merged_commands, mentions=merged_mentions)
        else:
            catalog = discovered
        host._foreground_inputs[cache_key] = catalog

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
        if callable(discover_input_fn) and getattr(backend, "input_discovery", None) is not None:
            discovered = await discover_input_fn(target_ws)
        elif callable(discover_catalog_fn) and getattr(backend, "catalog_discovery", None) is not None:
            _, _, discovered = await discover_catalog_fn(target_ws)
        else:
            return
        host._record_discovered_input(harness_id, target_ws, discovered)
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

    # -- foreground slash commands (/export, /effort) -----------------------

    async def harness_export(self, argument: str) -> CommandResult:
        """Export the bound foreground external session's local history to Markdown."""
        session = self._host._foreground_session
        if session is None:
            raise ValueError("Nothing to export yet — send a message first.")
        target = argument.strip() or None
        written = await asyncio.to_thread(session.export_markdown, target)
        return CommandResult(message=f"Exported to `{written}`")

    async def harness_effort(self, argument: str) -> CommandResult:
        """Use the vendor's choices and confirm while the ordinary command slot is held."""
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
            if session is None:
                draft_title = host._normalized_draft_title(host._foreground_draft_title)
                title_kw: dict[str, Any] = {"title": draft_title} if draft_title is not None else {}
                session = await ForegroundSession.create_with_effort(
                    host.client.workspace,
                    choice.harness,
                    choice.model,
                    argument,
                    workspace_write=host._foreground_workspace_write,
                    collaboration_mode=host._foreground_collaboration,
                    **title_kw,
                )
                host._bind_foreground_effort_session(session)
            else:
                await session.use_effort(argument)
            host._foreground_effort = argument
            host.root.sync_ultra_breathe()
            host.transcript.notice(f"{choice.title} confirmed reasoning effort {argument} for the next turn.")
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
            current = levels.current
        else:
            levels = await session.efforts()
            current = session.saved_effort()
            if current is not None and all(level.id != current for level in levels.options):
                host.transcript.notice(f"Saved reasoning effort {current} is no longer offered; choose another level.")
            if current is None:
                current = levels.current
        if not levels.options:
            return CommandResult(message=f"{choice.title} does not offer reasoning effort for {choice.model}.")

        def select(level: str) -> None:
            host.close_page()
            # Route through the same idle guard as a typed choice. No announcement before the awaited result.
            if host._foreground_choice == choice and host._foreground_session is session:
                host.submit(f"/effort {level}", command=True)

        page = EffortPage(
            tuple(level.id for level in levels.options),
            current,
            notes={level.id: level.description for level in levels.options},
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

    # -- foreground submit routing & turn execution -------------------------

    def route_submit(self, value: str, *, command: bool, explicit_command: bool | None) -> tuple[bool | None, bool]:
        """Handle a submission when the primary view has an external foreground choice selected."""
        host = self._host
        choice = host._foreground_choice
        if choice is None:
            return None, command
        if host._busy:
            if command and host._turn_running:
                chosen, argument = host._lookup(value)
                if (
                    chosen is not None
                    and chosen.name in ("/inbox", "/tree", "/bash", "/usage")
                    and chosen.busy_policy(argument) == "now"
                ):
                    from .widgets.harness_approval_page import HarnessApprovalPage
                    from .widgets.live_question_page import LiveQuestionPage

                    widget = next(screen.widget for screen in reversed(host.app.screens) if screen.interactive)
                    if not any(
                        (isinstance(child, LiveQuestionPage) and child.foreground)
                        or (choice.harness == "codex" and isinstance(child, HarnessApprovalPage))
                        for child in walk(widget)
                    ):
                        host._run_command_now(chosen, argument, draft=value)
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

    def start_foreground(self, value: str, *, relayed: Relayed | None = None, parts: Sequence[PromptPart] = ()) -> None:
        host = self._host
        choice = host._foreground_choice
        assert choice is not None
        from zettcode.sdk.external_session import ForegroundStop

        backend = _app_attr("external_backends", external_backends)().get(choice.harness)
        live_review = host._foreground_workspace_write or host._foreground_collaboration == "plan"
        host._foreground_stop = (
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
        host.app.invalidate()
        if host._visible_is_primary() and host._follow_ups and not host._follow_ups_held:
            host._start_follow_up()
        elif host._foreground_relay is not None and host._visible_is_primary():
            host._start_next_relayed()

    async def run_foreground(
        self, value: str, *, relayed: Relayed | None = None, parts: Sequence[PromptPart] = ()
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
        now_monotonic = _app_attr("monotonic", monotonic)
        started = now_monotonic()
        outcome = f"{choice.title} failed"
        completed = False
        streamed = False
        preview: MarkdownEntry | None = None
        thinking_preview: ThinkingEntry | None = None
        tool_calls = 0
        failed_tools = 0
        before_usage = host._foreground_usage
        turn_summary: TurnContext | None = None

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
            streamed |= isinstance(event, AssistantText) and bool(event.text)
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
            read_title = getattr(session, "saved_title", None)
            saved = read_title() if callable(read_title) else None
            if not saved:
                return
            placeholders = (None, "", "New session", UNTITLED_SESSION, choice.title)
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
                host._primary_transcript.user_message(value, images=raw_images)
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
                host._sync_messaging()
                host._sync_primary_workbench()

            def is_current() -> bool:
                return host._task is task and host._foreground_session is session and host._foreground_choice is choice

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
                # A busy /inbox command may be loading its page off-thread. Do not open a
                # question underneath a panel that is already on its way.
                if any(not active_task.done() for active_task in host._now_tasks):
                    host._primary_transcript.notice("External question declined because another panel is opening.")
                    host.app.invalidate()
                    return None
                return await host._foreground_question(
                    choice.title, request, is_current=is_current, codex=choice.harness == "codex"
                )

            backend = _app_attr("external_backends", external_backends)().get(choice.harness)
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
            if host._foreground_session is session:
                host._foreground_usage = before_usage.observe(end.telemetry)
                if end.telemetry is not None:
                    host._foreground_model = end.telemetry.model or host._foreground_model
                    host._foreground_effort = end.telemetry.effort or host._foreground_effort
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
                if host._primary_transcript.turn_said_nothing():
                    host._primary_transcript.notice(f"{choice.title} returned no reply.")
                host._primary_transcript.summarize_changes(host.client.workspace)
                turn_usage = self.external_turn_usage(before_usage, end.telemetry)
                turn_summary = TurnContext("Processed", elapsed, clock, turn_usage, tool_calls, failed_tools)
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
                # Before on_ready the SDK has not submitted the prompt. Drop only the active shell
                # binding; never delete or rewrite a journal another process may already have seen.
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
            host._close_run()
            host._settle_queues(completed=completed, turn=True)
            host._settle_wait(outcome, turn=turn_summary)
            host._clear_primary_pending()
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
                # A snapshot after a gap or an unknown start has no attributable delta for this turn.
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
        # A vendor's cumulative API time is paired only with a known baseline; a per-turn window is used as
        # reported. A thread-total snapshot carries the thread's cumulative count, which is not this turn's
        # model calls; only a per-turn report is shown, else the observed turn keeps tokens visible.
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
            host._foreground_stop.set()  # Revoke local vendor replies before shutdown first yields.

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

    @staticmethod
    def static_choices() -> tuple[ForegroundChoice, ...]:
        """Load the static foreground harness catalog using the app module's patchable symbol."""
        return _app_attr("foreground_choices", foreground_choices)()

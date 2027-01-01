"""Secondary session commands, model/effort settings, and remote operations for :class:`WorkbenchMixin`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlencode

from zettcode.error_text import describe_error
from zettcode.plugin_api.state import Activity
from zettcode.presenters.text import terminal_safe
from zettcode.prompt import PromptPart
from zettcode.session_mode import MODE_BOT, MODE_GENERAL
from zettcode.tui import Screen
from zettcode.wording import UNTITLED_SESSION

from .shell import PAGE_SCREEN
from .widgets import bottom_panel
from .workbench_state import WorkbenchStateBase

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.workbench import TuiSessionState
    from .foreground import ForegroundChoice

logger = logging.getLogger("zettcode.terminal.workbench")

_SHELL_GLOBAL_COMMANDS = frozenset(
    {
        "/broker",
        "/theme",
        "/pet",
        "/statusline",
        "/keybinds",
        "/config",
        "/plugins",
        "/sidebar",
        "/quit",
        "/exit",
    }
)


class WorkbenchSecondaryMixin(WorkbenchStateBase):
    """Owns secondary session draft models, slash-command routing, settings sync, and remote actions."""

    if TYPE_CHECKING:

        def _workbench_new_session(self, workspace: Path | None = None) -> None: ...
        def _build_external_driver(self, session: TuiSessionState, fg: Any = None) -> Any: ...
        def _normalized_draft_title(self, title: str | None) -> str | None: ...
        def _workbench_submit_secondary_prompt(
            self,
            session: TuiSessionState,
            text: str,
            parts: Sequence[PromptPart] = (),
            *,
            shown: str | None = None,
            instructions: str | None = None,
            cache: str | None = None,
        ) -> bool: ...
        def _on_driver_session_bound(self, session_key: str, session_id: str) -> None: ...
        def _on_driver_finished(self, session_key: str, completed: bool, outcome: str, turn: Any) -> None: ...
        def _drain_secondary_after_work(self, session: TuiSessionState) -> None: ...
        def _settle_session_queues(self, session: TuiSessionState, *, completed: bool, turn: bool) -> None: ...
        def _resolve_external_wire_effort(self, session: TuiSessionState, fg: Any = None) -> str | None: ...

    def _is_secondary_zero_turn_draft(self, session: TuiSessionState | None) -> bool:
        """Return whether ``session`` is an unbound secondary draft or a 0-turn external effort-bound draft."""
        if session is None or session.is_primary_local:
            return False
        if session.session_id is None:
            return True
        from ..agent.workbench import has_conversation_entries

        if session.runtime_kind != "external" or session.is_live or has_conversation_entries(session.transcript):
            return False
        fg = getattr(session.driver, "session", None)
        has_turns_fn = getattr(fg, "has_turns", None)
        if fg is not None and callable(has_turns_fn):
            try:
                return not bool(has_turns_fn())
            except Exception:  # noqa: BLE001
                return False
        try:
            from zettcode.sdk.external_session import _journal

            journal = _journal(session.workspace, session.session_id)
            if not journal.path.is_file():
                return True
            return not journal.has_turns()
        except Exception:  # noqa: BLE001
            return False

    def _discard_secondary_zero_turn_external(self, session: TuiSessionState) -> None:
        """Delete an unused 0-turn external journal and rekey ``session`` back to an unbound draft."""
        if session.runtime_kind != "external" or session.session_id is None:
            return
        old_sid = session.session_id
        self._pending_external_renames.pop(old_sid, None)
        session.driver = None
        with contextlib.suppress(Exception):
            from zettcode.sdk.external_session import delete_foreground_session

            delete_foreground_session(session.workspace, old_sid)
        session.session_id = None
        if self._workbench is not None and not session.key.startswith("draft:"):
            self._workbench_draft_seq += 1
            new_key = f"draft:{self._workbench_draft_seq}"
            self._workbench.rekey_session(session.key, new_key)

    def _active_workbench_draft(self) -> TuiSessionState | None:
        """Return the visible secondary workbench draft (unbound or 0-turn external draft), if any."""
        workbench = self._workbench
        active = workbench.active_session() if workbench is not None else None
        if active is None or active.is_primary_local or not self._is_secondary_zero_turn_draft(active):
            return None
        return active

    def _draft_model_choices(self) -> tuple[ForegroundChoice, ...]:
        """Return the cached native-plus-harness catalog shared by foreground and workbench drafts."""
        catalog = getattr(self, "_foreground_catalog", None)
        if catalog:
            return catalog
        from .foreground import foreground_choices

        return foreground_choices(self.client.workspace)

    def _workbench_draft_choice(self, session: TuiSessionState) -> ForegroundChoice | None:
        """Return the harness choice shown as current for an external draft, if any."""
        if session.runtime_kind != "external" or not session.harness_id or not session.model:
            return None
        argument = f"{session.harness_id}:{session.model}"
        choice = next((item for item in self._draft_model_choices() if item.argument == argument), None)
        if choice is not None:
            return choice
        from zettcode.sdk.harnesses import external_backends

        from .foreground import ForegroundChoice

        backend = external_backends().get(session.harness_id)
        title = backend.title if backend is not None else session.harness_id
        return ForegroundChoice(session.harness_id, title, session.model, session.model)

    def _workbench_apply_external_choice(self, session: TuiSessionState, choice: ForegroundChoice) -> None:
        """Bind an unbound (or 0-turn) workbench draft to one harness model."""
        from .foreground import codex_workspace_write_supported

        if session.session_id is not None:
            if session.runtime_kind == "external" and session.harness_id == choice.harness:
                self._workbench_set_model(session, choice.model)
                return
            self._discard_secondary_zero_turn_external(session)
        previous = session.model if session.runtime_kind == "external" else None
        session.runtime_kind = "external"
        session.harness_id = choice.harness
        session.model = choice.model
        session.effort = None
        session.driver = None
        session.collaboration_mode = "default"
        session.workspace_write = choice.harness == "codex" and codex_workspace_write_supported()
        if previous != choice.model:
            session.transcript.model_changed(previous or "", choice.model)
        self.flash(f"Draft switched to {choice.title} · {choice.model}", level="success")
        self.app.invalidate()
        self._invalidate_workbench()

    def _workbench_apply_native_choice(self, session: TuiSessionState, model_name: str) -> bool:
        """Bind an unbound (or 0-turn external) workbench draft back to a configured native ZettCode model."""
        if self.client.models and not any(
            item.name == model_name or item.model == model_name for item in self.client.models
        ):
            names = ", ".join(item.name for item in self.client.models)
            self.flash(f"Unknown model {model_name!r}; choose from {names}", level="error")
            return False
        if session.runtime_kind == "external":
            if session.session_id is not None:
                self._discard_secondary_zero_turn_external(session)
            session.runtime_kind = "native"
            session.harness_id = None
            session.effort = None
            session.workspace_write = False
            session.collaboration_mode = "default"
            session.driver = None
        return self._workbench_set_model(session, model_name)

    def _workbench_apply_draft_model_argument(self, session: TuiSessionState, argument: str) -> bool:
        from zettcode.sdk.harnesses import external_backends

        from .foreground import ForegroundChoice

        argument = argument.strip()
        if not argument:
            return False
        if ":" in argument:
            harness, _, model = argument.partition(":")
            backend = external_backends().get(harness)
            if backend is not None:
                model = model.strip()
                if not model or any(char.isspace() for char in model):
                    self.flash(f"Choose a {backend.title} model as {harness}:<model>", level="error")
                    return False
                choice = next((item for item in self._draft_model_choices() if item.argument == argument), None)
                if choice is None:
                    choice = ForegroundChoice(harness, backend.title, model, model)
                self._workbench_apply_external_choice(session, choice)
                return True
        if any(item.name == argument or item.model == argument for item in self.client.models):
            return self._workbench_apply_native_choice(session, argument)
        if session.runtime_kind == "external" and session.harness_id and not any(char.isspace() for char in argument):
            return self._workbench_set_model(session, argument)
        self.flash(f"Unknown model {argument!r}", level="error")
        return False

    def _workbench_draft_model_command(self, session: TuiSessionState, argument: str) -> bool:
        """Offer native models and every installed harness model for an unbound workbench draft."""
        if argument:
            return self._workbench_apply_draft_model_argument(session, argument)
        from .secondary_host import SecondaryCommandHost
        from .widgets import ModelPage

        start = getattr(self, "_start_model_discovery", None)
        if callable(start):
            start(retry=True)
        choices = self._draft_model_choices()
        current = self._workbench_draft_choice(session)

        def choose_native(name: Any) -> None:
            self.close_page()
            self._workbench_apply_native_choice(session, name.name)

        def choose_external(choice: ForegroundChoice) -> None:
            self.close_page()
            self._workbench_apply_external_choice(session, choice)

        page = ModelPage(
            SecondaryCommandHost(cast(Any, self), session).client,
            on_select=choose_native,
            on_cancel=self.close_page,
            external=choices,
            on_external=choose_external,
            current=current,
            bound=False,
        )
        self.app.push_screen(Screen(bottom_panel(page, rows=12), name=PAGE_SCREEN, modal=True))
        return True

    def _session_model_info(self, session: TuiSessionState):
        """Return the configured ``ModelInfo`` for ``session`` (or ``None`` for external/unconfigured)."""
        if session.runtime_kind == "external":
            return None
        primary = self.model
        if session.model:
            if primary is not None and (primary.name == session.model or primary.model == session.model):
                return primary
            for item in self.client.models:
                if item.name == session.model or item.model == session.model:
                    return item
        return primary

    def _active_session_model(self):
        workbench = self._workbench
        active = workbench.active_session() if workbench is not None else None
        if active is None or active.is_primary_local:
            return self.model
        return self._session_model_info(active)

    def _clamp_session_effort(self, session: TuiSessionState) -> None:
        """Move a secondary session's effort to the nearest level its current model accepts."""
        target = self._session_model_info(session)
        if target is None or not target.efforts or not session.effort or session.effort in target.efforts:
            return
        try:
            from zettcode.config import ReasoningEffort

            order = tuple(level.value for level in ReasoningEffort)
            position = order.index(session.effort)
            clamped = min(target.efforts, key=lambda level: (abs(order.index(level) - position), order.index(level)))
        except ValueError:
            return
        previous = session.effort
        session.effort = clamped
        session.transcript.effort_changed(previous, clamped)
        from ..agent.session_driver import NativeServerDriver

        if isinstance(session.driver, NativeServerDriver):
            session.driver.effort = clamped
            session.driver._synced_settings = None

    def _reconcile_native_session_model(self, session: TuiSessionState) -> None:
        """Drop a saved model/effort the current configuration no longer offers, letting the worker fall back."""
        if session.runtime_kind != "native":
            return
        if (
            session.model
            and self.client.models
            and not any(item.name == session.model or item.model == session.model for item in self.client.models)
        ):
            session.model = None
            session.effort = None
        target = self._session_model_info(session)
        if target is not None and session.effort and (not target.efforts or session.effort not in target.efforts):
            session.effort = None

    def _workbench_run_command(self, session: TuiSessionState, raw: str) -> bool | None:
        """Dispatch any slash command in a secondary session through the real command & plugin pipeline.

        TUI commands and third-party plugins run in-process against :class:`SecondaryCommandHost`,
        fetching and mutating session state over the workspace's stdio JSON-RPC worker while building
        their own TUI widgets directly.
        """
        name, _, arg = raw.strip().partition(" ")
        name = name.lower()
        arg = arg.strip()

        # Shell-global commands that act on the terminal UI itself run on the shell directly.
        if name in _SHELL_GLOBAL_COMMANDS:
            return None

        # Secondary-session lifecycle commands owned by the workbench rather than the primary engine.
        if name == "/new":
            if session.mode == MODE_BOT:
                if session.is_working or session.is_attention:
                    self.flash("Stop or finish the current turn before /new.", level="error")
                    return False
                if session.locked:
                    self.flash("Session is open in another ZettCode process (read-only)", level="error")
                    return False
                asyncio.ensure_future(self._workbench_reset_bot_context(session))
                return True
            self._workbench_new_session(session.workspace)
            return True
        if name == "/harness":
            from zettcode.sdk.harnesses import external_backends

            head = arg.split()[0].lower() if arg else ""
            if head == "zettcode" or head in external_backends():
                if not self._is_secondary_zero_turn_draft(session) or session.is_working:
                    self.flash("Switch harness only before sending the first prompt in a draft.", level="error")
                    return False
                if session.runtime_kind == "external" and session.session_id is not None:
                    self._discard_secondary_zero_turn_external(session)
                if head == "zettcode":
                    session.runtime_kind = "native"
                    session.harness_id = None
                    session.model = self.model.name if self.model is not None else None
                    session.workspace_write = False
                    session.collaboration_mode = "default"
                    session.effort = None
                    session.driver = None
                    self.flash("Draft switched to native ZettCode", level="success")
                else:
                    from .foreground import codex_workspace_write_supported

                    backend = external_backends()[head]
                    session.runtime_kind = "external"
                    session.harness_id = head
                    session.workspace_write = codex_workspace_write_supported() if head == "codex" else False
                    session.collaboration_mode = "default"
                    session.effort = None
                    cached = self._draft_model_choices()
                    first_choice = next((c for c in cached if c.harness == head), None)
                    if first_choice is not None:
                        session.model = first_choice.model
                    else:
                        models = backend.descriptor.models
                        session.model = models[0].id if models else ""
                        asyncio.ensure_future(self._discover_secondary_harness_model(session, head))
                    session.driver = None
                    self.flash(f"Draft switched to {backend.title}", level="success")
                self._invalidate_workbench()
                return True
        if name == "/clear":
            if session.runtime_kind == "external":
                title = session.harness_id or "this external harness"
                session.transcript.error(f"/clear is not available with {title}. Use /new to start a fresh session.")
                self.app.request_layout()
                return False
            if session.is_working or session.is_attention:
                self.flash("Stop or finish the current turn before /clear.", level="error")
                return False
            session.transcript.clear()
            self._invalidate_workbench()
            self.app.request_layout()
            return True
        if name == "/export":
            if not session.session_id or (
                session.runtime_kind == "external" and self._is_secondary_zero_turn_draft(session)
            ):
                self.flash("Nothing to export yet — send a message first.", level="info")
                return False
            if session.runtime_kind == "external":
                asyncio.ensure_future(self._workbench_export_external(session, arg))
                return True
            asyncio.ensure_future(self._workbench_export_remote(session, arg))
            return True
        if name == "/recap" and session.runtime_kind == "external":
            if self.model is None:
                session.transcript.error("Configure a native ZettCode model first to use /recap on external sessions.")
                self.app.request_layout()
                return False
            if self._is_secondary_zero_turn_draft(session):
                self.flash("Nothing to recap yet — send a message first.", level="info")
                return False
        if (
            name == "/model"
            and self._is_secondary_zero_turn_draft(session)
            and not (session.is_working or session.is_attention)
        ):
            return self._workbench_draft_model_command(session, arg)
        if name == "/model" and session.runtime_kind == "external":
            if session.is_working or session.is_attention:
                if not arg:
                    return self._workbench_pick_external_model(session)
                return self._queue_secondary_external_model(session, arg, raw)
            if arg:
                return self._workbench_set_model(session, arg)
            return self._workbench_pick_external_model(session)
        if name == "/effort" and session.runtime_kind == "external":
            from zettcode.sdk.harness_cache import cached_model_supports_effort

            if cached_model_supports_effort(session.harness_id or "", session.model or "", session.workspace) is False:
                self.flash(
                    f"Reasoning effort is not supported for this {session.harness_id or 'external'} model.",
                    level="error",
                )
                return False
            if session.is_working or session.is_attention:
                if not arg:
                    self.flash(
                        "/effort: wait for the current turn to finish, or pass a tier (e.g. /effort high)",
                        level="info",
                    )
                    return False
                return self._queue_secondary_external_effort(session, arg, raw)
            if session.command_task is not None and not session.command_task.done():
                self.flash("/effort: wait for the current command to finish or press Esc to stop it", level="info")
                return False
            session.command_task = asyncio.ensure_future(self._workbench_external_effort(session, arg))
            return True

        if session.runtime_kind == "external":
            from .input_surface import EXTERNAL_BLOCKED_COMMANDS, HOST_RESERVED_COMMANDS

            ext_cmd, _ = self._lookup(raw)
            host_opted_in = (
                ext_cmd is not None and ext_cmd.external_visible and ext_cmd.matches_mode(session.mode or MODE_GENERAL)
            )
            if name not in HOST_RESERVED_COMMANDS and name not in EXTERNAL_BLOCKED_COMMANDS and not host_opted_in:
                # A vendor command (Codex's /compact, /review, ...) belongs to the harness, not to the host.
                from zettcode.sdk.harnesses import external_backends

                harness = session.harness_id or ""
                key_fn = getattr(self, "_foreground_input_key", None)
                cache_key = key_fn(harness, session.workspace) if callable(key_fn) and harness else harness
                catalog = getattr(self, "_foreground_inputs", {}).get(cache_key)
                found = external_backends().get(harness)
                offered = {c.name for c in (catalog.commands if catalog is not None else ())}
                if found is not None:
                    offered |= {c.name for c in found.descriptor.commands}
                if name not in offered:
                    session.transcript.error(f"{name} is not available with {harness or 'this external harness'}.")
                    self.app.request_layout()
                    return False
                if session.locked:
                    self.flash("Session is open in another ZettCode process (read-only)", level="error")
                    return False
                if session.is_working or session.is_attention:
                    return self._send_while_busy(raw)
                return self._workbench_submit_secondary_prompt(session, raw)

        command, argument = self._lookup(raw)
        if command is None:
            session.transcript.error(f"Unknown command: {name}. Try /help.")
            self.app.request_layout()
            return True
        if not command.matches_mode(session.mode or MODE_GENERAL):
            # The lookup above is not filtered by mode, so a Bot-only command would otherwise run in a general session.
            allowed = "/".join(command.modes)
            session.transcript.error(f"{command.name} is only available in {allowed} sessions.")
            self.app.request_layout()
            return False

        busy = session.is_working or session.is_attention
        try:
            policy = command.busy_policy(argument)
        except Exception as error:  # noqa: BLE001 - report misbehaving plugin busy policy cleanly
            logger.warning("workbench.command_policy_failed", extra={"command": command.name, "reason": str(error)})
            session.transcript.error(f"{command.name}: {describe_error(error)}")
            self.app.request_layout()
            return False
        if busy:
            if policy == "refuse":
                self.flash(f"{command.name}: wait for the current turn to finish or press Esc to stop it", level="info")
                return False
            if policy == "queue":
                session.queued_commands.append((command, argument, raw))
                self.flash(f"Queued {command.name} to run after this turn", level="info")
                return True
            if policy == "prompt":
                if command.build_prompt is not None:
                    return self._send_while_busy(raw, command=True)
                session.queued_commands.append((command, argument, raw))
                self.flash(f"Queued {command.name} to run after this turn", level="info")
                return True

        if session.command_task is not None and not session.command_task.done():
            self.flash(f"{command.name}: wait for the current command to finish or press Esc to stop it", level="info")
            return False

        session.command_task = asyncio.ensure_future(self._execute_workbench_command(session, command, argument, raw))
        return True

    async def _run_remote_plain_command(
        self, session: TuiSessionState, plain_name: str, argument: str, cmd_host: Any
    ) -> Any:
        """Execute a headless ``ctx.commands`` plugin command inside the target workspace worker.

        Returns a :class:`CommandResult` when handled by the worker, or ``None`` if the worker
        reports ``404`` so the caller can fall back to the local handler.
        """
        from zettcode.plugin_api.commands import CommandResult

        from ..agent.worker_pool import StdioServerError

        worker = await self._ensure_worker_pool().acquire(session.workspace)
        slug = quote(plain_name.lstrip("/"), safe="")
        sid = session.session_id
        if not sid:
            # An untouched draft has no session id yet. Bind it before the worker command runs so the command
            # cannot fall back to whichever unrelated session happens to be the worker's current slot.
            sid = await worker.new_session(pin=True)
            session.session_id = sid
            self._on_driver_session_bound(session.key, sid)
        payload: dict[str, Any] = {"argument": argument, "session_id": sid}
        try:
            reply = await worker.request("POST", f"/commands/{slug}", payload)
        except StdioServerError as error:
            if error.status == 404:
                return None
            raise
        body = reply.body if isinstance(reply.body, dict) else {}
        prompt_text = str(body.get("prompt") or "")
        if prompt_text:
            shown = str(body.get("shown") or "") or None
            cache = str(body.get("cache") or "") or None
            started = await cmd_host.prompt(prompt_text, shown=shown, cache=cache)
            if not started:
                reason = "session is read-only" if session.locked else "session is busy"
                raise RuntimeError(f"Could not start {plain_name} ({reason}).")
        widget = None
        markdown = str(body.get("markdown") or "")
        if markdown:
            from .widgets import DocumentPage

            widget = DocumentPage(markdown, title=plain_name)
        return CommandResult(
            message=str(body.get("message") or ""),
            notification=str(body.get("notification") or ""),
            widget=widget,
        )

    async def _execute_workbench_command(self, session: TuiSessionState, command: Any, argument: str, raw: str) -> None:
        """Run any built-in or plugin command handler against ``SecondaryCommandHost``."""
        from zettcode.plugin_api.commands import CommandContext

        from .secondary_host import SecondaryCommandHost

        cmd_host = SecondaryCommandHost(cast(Any, self), session)
        cancelled = False
        try:
            if command.name == "/compact":
                await self._workbench_compact_remote(session)
                return
            plain_name = getattr(command.handler, "_plain_command_name", None)
            result = None
            if isinstance(plain_name, str) and session.runtime_kind == "native":
                result = await self._run_remote_plain_command(session, plain_name, argument, cmd_host)
            if result is None:
                result = await command.handler(CommandContext(argument=argument, ui=cmd_host, host=cmd_host, draft=raw))
            if result.run is not None:
                if result.intro:
                    self.flash(result.intro)
                result = await result.run
        except asyncio.CancelledError:
            cancelled = True
            session.transcript.notice("stopped")
            raise
        except Exception as error:  # noqa: BLE001 - report any command or plugin failure into the session
            logger.warning("workbench.command_failed", extra={"command": command.name, "reason": str(error)})
            session.transcript.error(f"{command.name}: {describe_error(error)}")
        else:
            if result.message:
                session.transcript.markdown(result.message)
            if result.notification:
                self.notify(result.notification, level="success")
            if result.widget is not None:
                if self._workbench is not None and self._workbench.active_session_key == session.key:
                    self.app.push_screen(Screen(result.widget, name=PAGE_SCREEN, modal=True))
            if result.relayout:
                self.app.request_layout()
        finally:
            if session.command_task is asyncio.current_task():
                session.command_task = None
            self.app.invalidate()
            self._invalidate_workbench()
            if (
                not cancelled
                and not session.is_working
                and not session.is_attention
                and (session.run_task is None or session.run_task.done())
            ):
                self._drain_secondary_after_work(session)

    async def _workbench_reset_bot_context(self, session: TuiSessionState) -> None:
        """Reset a secondary native Bot session's context in place without changing its session ID."""
        from zettcode.sdk.types import Usage

        from .secondary_host import SecondaryCommandHost
        from .widgets.welcome import WELCOME

        if session.runtime_kind == "external":
            title = session.harness_id or "external harness"
            self.flash(
                f"Cannot reset an external {title} Bot session in place while keeping its session ID.",
                level="error",
            )
            return

        try:
            if session.session_id:
                host = SecondaryCommandHost(cast(Any, self), session)
                try:
                    await host.client.session.rewind(None)
                except Exception as error:  # noqa: BLE001 - tolerate an unpersisted brand-new Bot session
                    if "Unknown session" not in str(error) and "404" not in str(error):
                        raise
            session.transcript.clear()
            session.transcript.welcome(WELCOME)
            session.usage = Usage()
            session.follow_tail = True
            session.scroll_top = 0
            if session.follow_ups:
                texts = [item.text for item in session.follow_ups]
                session.follow_ups.clear()
                session.follow_up_selected = None
                session.editing_slot = None
                restored = "\n\n".join(texts)
                session.draft = f"{session.draft}\n\n{restored}" if session.draft.strip() else restored
            if self._workbench is not None and self._workbench.active_session_key == session.key:
                self.view.scroll_end()
                self.view.clear_selection()
                self._usage = session.usage
            sid_hint = session.session_id[:8] if session.session_id else "draft"
            self.notify(f"reset context for Bot session {sid_hint} (session ID kept)", level="success")
        except Exception as error:  # noqa: BLE001 - report rewind failures without leaving the Bot
            session.transcript.error(f"/new: {describe_error(error)}")
        finally:
            self._invalidate_workbench()
            self.app.request_layout()

    def _workbench_set_model(self, session: TuiSessionState, model_name: str) -> bool:
        if session.runtime_kind == "external":
            from zettcode.sdk.external_effort import adapt_effort_options, clamp_effort_for_model
            from zettcode.sdk.external_session import _UNSET, ForegroundSession
            from zettcode.sdk.harness_cache import cached_model_efforts, cached_model_supports_effort
            from zettcode.sdk.harnesses import external_backends

            harness_id = session.harness_id or ""
            backend = external_backends().get(harness_id)
            harness_title = backend.title if backend is not None else (harness_id or "external harness")
            cleaned_arg = model_name.strip()
            if ":" in cleaned_arg:
                prefix, _, tail = cleaned_arg.partition(":")
                if prefix != harness_id:
                    self.flash(
                        f"This session is bound to {harness_title}; choose a {harness_title} model or use /new.",
                        level="error",
                    )
                    return False
                cleaned_arg = tail.strip()
            same_choices = [c for c in self._draft_model_choices() if c.harness == harness_id]
            if same_choices and all(c.model != cleaned_arg for c in same_choices) and cleaned_arg != session.model:
                self.flash(
                    f"Unknown or unavailable {harness_title} model {cleaned_arg!r}; choose a {harness_title} model or use /new.",
                    level="error",
                )
                return False
            if not cleaned_arg or any(ch.isspace() for ch in cleaned_arg):
                self.flash(f"Select a valid {harness_title} model.", level="error")
                return False
            previous = session.model or ""
            previous_effort = session.effort
            clamped_ui = session.effort
            vendor_effort_arg: Any = _UNSET
            supports = cached_model_supports_effort(harness_id, cleaned_arg, session.workspace)
            cached_eff = cached_model_efforts(harness_id, cleaned_arg, session.workspace)
            if supports is False:
                if session.effort is not None:
                    clamped_ui = None
                    vendor_effort_arg = None
            elif cached_eff is not None and cached_eff.options and session.effort is not None:
                adapted = adapt_effort_options(cached_eff)
                clamped_ui, vendor_effort_arg, _ = clamp_effort_for_model(session.effort, adapted)
            elif backend is not None and backend.descriptor.capabilities.bound_effort and session.effort is not None:
                clamped_ui = None
                vendor_effort_arg = None
            session.model = cleaned_arg
            session.effort = clamped_ui
            if previous != cleaned_arg:
                session.transcript.model_changed(previous, cleaned_arg)
            if previous_effort != clamped_ui and previous_effort is not None:
                session.transcript.effort_changed(previous_effort, clamped_ui or "default")
            if session.driver is not None:
                if hasattr(session.driver, "model"):
                    session.driver.model = cleaned_arg
                if hasattr(session.driver, "effort"):
                    session.driver.effort = (
                        vendor_effort_arg
                        if vendor_effort_arg is not _UNSET
                        else self._resolve_external_wire_effort(session, getattr(session.driver, "session", None))
                    )
            if session.session_id is not None:
                sid = session.session_id
                ws = session.workspace

                async def _persist_ext_model() -> None:
                    try:
                        fg: ForegroundSession | None = getattr(session.driver, "session", None)
                        if fg is None:
                            fg = await asyncio.to_thread(ForegroundSession.read, ws, sid)
                        if vendor_effort_arg is _UNSET:
                            updated_fg = await fg.use_model(cleaned_arg)
                        else:
                            updated_fg = await fg.use_model(cleaned_arg, effort=vendor_effort_arg)
                        if session.driver is not None and hasattr(session.driver, "session"):
                            session.driver.session = updated_fg
                    except Exception as error:  # noqa: BLE001
                        session.transcript.error(f"/model: {describe_error(error)}")
                        self.app.request_layout()

                persist_task = asyncio.ensure_future(_persist_ext_model())
                object.__setattr__(session, "_ext_model_task", persist_task)
            else:
                session.driver = None
            self.app.request_layout()
            self._invalidate_workbench()
            return True
        if self.client.models and not any(
            item.name == model_name or item.model == model_name for item in self.client.models
        ):
            names = ", ".join(item.name for item in self.client.models)
            self.flash(f"Unknown model {model_name!r}; choose from {names}", level="error")
            return False
        previous = session.model or (self.model.name if self.model is not None else "")
        previous_effort = session.effort
        previous_driver_model = getattr(session.driver, "model", None)
        previous_driver_effort = getattr(session.driver, "effort", None)
        session.model = model_name
        if previous != model_name:
            session.transcript.model_changed(previous, model_name)
            self._clamp_session_effort(session)
        if session.session_id is None:
            session.driver = None
        elif session.runtime_kind == "native":
            from ..agent.session_driver import NativeServerDriver

            if isinstance(session.driver, NativeServerDriver):
                session.driver.model = model_name
                session.driver._synced_settings = None
            if self._background_started or self._worker_pool is not None:
                asyncio.ensure_future(
                    self._workbench_patch_worker_settings(
                        session,
                        model=model_name,
                        previous_model=previous,
                        previous_effort=previous_effort,
                        previous_driver_model=previous_driver_model,
                        previous_driver_effort=previous_driver_effort,
                    )
                )
        self.app.request_layout()
        self._invalidate_workbench()
        return True

    def _workbench_set_effort(self, session: TuiSessionState, level: str) -> bool:
        if session.runtime_kind == "external":
            if session.is_working or session.is_attention:
                self.flash("/effort: wait for the current turn to finish or press Esc to stop it", level="info")
                return False
            session.command_task = asyncio.ensure_future(self._workbench_external_effort(session, level))
            return True
        if session.locked:
            self.flash("Session is open in another ZettCode process (read-only)", level="error")
            return False
        target_model = self._session_model_info(session)
        efforts = target_model.efforts if target_model is not None else self.client.efforts
        if target_model is not None and not efforts:
            self.flash(f"{target_model.name} does not support reasoning effort.", level="error")
            return False
        if efforts and level not in efforts:
            self.flash(f"Unknown effort {level!r}; choose from {', '.join(efforts)}", level="error")
            return False
        previous = session.effort or self.client.effort or ""
        previous_driver_effort = getattr(session.driver, "effort", None)
        session.effort = level
        if level != previous:
            session.transcript.effort_changed(previous, level)
            self.start_effort_animation(previous, level)
        if session.runtime_kind == "native":
            from ..agent.session_driver import NativeServerDriver

            if isinstance(session.driver, NativeServerDriver):
                session.driver.effort = level
                session.driver._synced_settings = None
            if session.session_id and (self._background_started or self._worker_pool is not None):
                asyncio.ensure_future(
                    self._workbench_patch_worker_settings(
                        session,
                        effort=level,
                        previous_effort=previous,
                        previous_driver_effort=previous_driver_effort,
                    )
                )
        self._invalidate_workbench()
        return True

    async def _discover_secondary_harness_model(self, session: TuiSessionState, harness_id: str) -> None:
        from zettcode.sdk.harnesses import external_backends

        backend = external_backends().get(harness_id)
        if backend is None:
            return
        try:
            models, _ = await backend.discover_models(session.workspace)
        except Exception:  # noqa: BLE001
            return
        if (
            self._workbench is None
            or self._workbench.sessions.get(session.key) is not session
            or session.runtime_kind != "external"
            or session.harness_id != harness_id
            or session.session_id is not None
        ):
            return
        if models and not (session.model or "").strip():
            session.model = models[0].id
            session.driver = None
            self.app.request_layout()
            self._invalidate_workbench()

    async def _workbench_external_effort(self, session: TuiSessionState, argument: str) -> None:
        """Apply or open the canonical-adapted effort picker for a secondary external session."""
        from zettcode.harness import EffortOptions
        from zettcode.sdk.external_effort import (
            CANONICAL_EFFORTS,
            adapt_effort_options,
            canonical_effort_name,
            resolve_requested_effort,
        )
        from zettcode.sdk.external_session import ForegroundSession
        from zettcode.sdk.harness_cache import cached_model_efforts
        from zettcode.sdk.harnesses import external_backends

        from .widgets import EffortPage

        harness_id = session.harness_id or ""
        backend = external_backends().get(harness_id)
        title = backend.title if backend is not None else (harness_id or "External harness")
        model = (session.model or "").strip()
        if not model:
            self.flash("Select a model with /model first.", level="error")
            return
        pending_model_task = getattr(session, "_ext_model_task", None)
        if isinstance(pending_model_task, asyncio.Task) and not pending_model_task.done():
            with contextlib.suppress(Exception):
                await pending_model_task
        fg: ForegroundSession | None = getattr(session.driver, "session", None)
        if session.session_id is not None and (fg is None or fg.model != model):
            try:
                fg = await asyncio.to_thread(ForegroundSession.read, session.workspace, session.session_id)
                if session.driver is None:
                    session.driver = self._build_external_driver(session, fg)
                elif hasattr(session.driver, "session"):
                    session.driver.session = fg
            except Exception as error:  # noqa: BLE001
                session.transcript.error(f"/effort: {describe_error(error)}")
                self.app.request_layout()
                return
        try:
            draft_title = self._normalized_draft_title(session.title)
            title_kw: dict[str, Any] = {"title": draft_title} if draft_title is not None else {}
            if argument:
                cleaned = argument.strip()
                cached_eff = cached_model_efforts(harness_id, model, session.workspace)
                if cached_eff is None and cleaned.lower() in CANONICAL_EFFORTS:
                    with contextlib.suppress(Exception):
                        if fg is not None:
                            cached_eff = await fg.efforts()
                        elif backend is not None and not backend.descriptor.capabilities.bound_effort:
                            cached_eff = await ForegroundSession.draft_efforts(
                                session.workspace,
                                harness_id,
                                model,
                                workspace_write=session.workspace_write,
                                collaboration_mode=session.collaboration_mode,
                            )
                ui_level = canonical_effort_name(cleaned)
                vendor_effort = cleaned
                clamped = False
                if cached_eff is not None and cached_eff.options:
                    adapted = adapt_effort_options(cached_eff)
                    lowered = cleaned.lower()
                    if (
                        cleaned in adapted.to_vendor
                        or lowered in adapted.to_vendor
                        or cleaned in adapted.to_canonical
                        or lowered in adapted.to_canonical
                        or lowered in CANONICAL_EFFORTS
                    ):
                        ui_level, vendor_effort, clamped = resolve_requested_effort(cleaned, adapted)
                previous = session.effort
                if fg is None:
                    fg = await ForegroundSession.create_with_effort(
                        session.workspace,
                        harness_id,
                        model,
                        vendor_effort,
                        workspace_write=session.workspace_write,
                        collaboration_mode=session.collaboration_mode,
                        **title_kw,
                    )
                    session.driver = self._build_external_driver(session, fg)
                    self._on_driver_session_bound(session.key, fg.id)
                else:
                    await fg.use_effort(vendor_effort)
                session.effort = ui_level
                if hasattr(session.driver, "effort"):
                    session.driver.effort = vendor_effort  # type: ignore[union-attr]
                clamp_note = f" (adapted from {cleaned})" if clamped else ""
                session.transcript.notice(
                    f"{title} confirmed reasoning effort {ui_level}{clamp_note} for the next turn."
                )
                if (
                    previous
                    and previous != ui_level
                    and previous in CANONICAL_EFFORTS
                    and ui_level in CANONICAL_EFFORTS
                ):
                    self.start_effort_animation(previous, ui_level)
                self.app.request_layout()
                self._invalidate_workbench()
                return

            if fg is None:
                if backend is not None and backend.descriptor.capabilities.bound_effort:
                    fg, levels = await ForegroundSession.bind_efforts(
                        session.workspace,
                        harness_id,
                        model,
                        workspace_write=session.workspace_write,
                        collaboration_mode=session.collaboration_mode,
                        **title_kw,
                    )
                    session.driver = self._build_external_driver(session, fg)
                    self._on_driver_session_bound(session.key, fg.id)
                else:
                    levels = await ForegroundSession.draft_efforts(
                        session.workspace,
                        harness_id,
                        model,
                        workspace_write=session.workspace_write,
                        collaboration_mode=session.collaboration_mode,
                    )
                raw_current = levels.current
            else:
                levels = await fg.efforts()
                raw_current = fg.saved_effort() or levels.current
            if not levels.options:
                session.transcript.notice(f"{title} does not offer reasoning effort for {model}.")
                self.app.request_layout()
                return

            adapted = adapt_effort_options(EffortOptions(levels.options, raw_current))

            def select(level: str) -> None:
                self.close_page()
                if self._workbench is not None and self._workbench.sessions.get(session.key) is session:
                    session.command_task = asyncio.ensure_future(self._workbench_external_effort(session, level))

            page = EffortPage(
                adapted.levels,
                adapted.current,
                notes=adapted.notes,
                on_select=select,
                on_cancel=self.close_page,
            )
            self.app.push_screen(Screen(bottom_panel(page, rows=12), name=PAGE_SCREEN, modal=True))
            self.app.request_layout()
        except Exception as error:  # noqa: BLE001
            session.transcript.error(f"/effort: {describe_error(error)}")
            self.app.request_layout()

    def _workbench_pick_external_model(self, session: TuiSessionState) -> bool:
        from .secondary_host import SecondaryCommandHost
        from .widgets import ModelPage

        harness_id = session.harness_id or ""
        start = getattr(self, "_start_model_discovery", None)
        if callable(start):
            start(retry=True)
        choices = tuple(c for c in self._draft_model_choices() if c.harness == harness_id)
        current = self._workbench_draft_choice(session)
        if current is not None and all(c.argument != current.argument for c in choices):
            choices = (current, *choices)
        if not choices:
            self.flash("No models available to select.", level="error")
            return False

        def choose_external(choice: ForegroundChoice) -> None:
            self.close_page()
            if session.is_working or session.is_attention:
                self._queue_secondary_external_model(session, choice.argument, f"/model {choice.argument}")
            else:
                self._workbench_set_model(session, choice.model)

        page = ModelPage(
            SecondaryCommandHost(cast(Any, self), session).client,
            on_select=lambda _m: self.close_page(),
            on_cancel=self.close_page,
            external=choices,
            on_external=choose_external,
            current=current,
            bound=not self._is_secondary_zero_turn_draft(session),
        )
        self.app.push_screen(Screen(bottom_panel(page, rows=14), name=PAGE_SCREEN, modal=True))
        return True

    def _queue_secondary_external_model(self, session: TuiSessionState, arg: str, raw: str) -> bool:
        """Validate and queue a mid-turn same-harness ``/model`` switch on a busy secondary external session."""
        from zettcode.plugin_api.commands import Command, CommandContext, CommandResult
        from zettcode.sdk.harnesses import external_backends

        harness_id = session.harness_id or ""
        backend = external_backends().get(harness_id)
        harness_title = backend.title if backend is not None else (harness_id or "external harness")
        cleaned = arg.strip()
        if ":" in cleaned:
            prefix, _, tail = cleaned.partition(":")
            if prefix != harness_id:
                self.flash(
                    f"This session is bound to {harness_title}; choose a {harness_title} model or use /new.",
                    level="error",
                )
                return False
            cleaned = tail.strip()
        same_choices = [c for c in self._draft_model_choices() if c.harness == harness_id]
        if same_choices and all(c.model != cleaned for c in same_choices) and cleaned != session.model:
            self.flash(
                f"Unknown or unavailable {harness_title} model {cleaned!r}; choose a {harness_title} model or use /new.",
                level="error",
            )
            return False
        if not cleaned or any(ch.isspace() for ch in cleaned):
            self.flash(f"Select a valid {harness_title} model.", level="error")
            return False

        async def _apply_after_turn(ctx: CommandContext) -> CommandResult:
            self._workbench_set_model(session, ctx.argument)
            pending_task = getattr(session, "_ext_model_task", None)
            if isinstance(pending_task, asyncio.Task) and not pending_task.done():
                with contextlib.suppress(Exception):
                    await pending_task
            return CommandResult(relayout=True)

        queued_cmd = Command("/model", "switch external model after turn", "app", _apply_after_turn)
        session.queued_commands = [item for item in session.queued_commands if getattr(item[0], "name", "") != "/model"]
        session.queued_commands.append((queued_cmd, cleaned, raw))
        self.flash(f"Queued /model {cleaned} to apply after this turn", level="info")
        return True

    def _queue_secondary_external_effort(self, session: TuiSessionState, arg: str, raw: str) -> bool:
        """Validate and queue a mid-turn ``/effort`` change on a busy secondary external session."""
        from zettcode.plugin_api.commands import Command, CommandContext, CommandResult
        from zettcode.sdk.external_effort import (
            CANONICAL_EFFORTS,
            adapt_effort_options,
            resolve_requested_effort,
            valid_effort_id,
        )
        from zettcode.sdk.harness_cache import cached_model_efforts, cached_model_supports_effort

        harness_id = session.harness_id or ""
        target_model = session.model or ""
        for q_cmd, q_arg, _ in session.queued_commands:
            if getattr(q_cmd, "name", "") == "/model" and q_arg:
                target_model = q_arg
        cleaned = arg.strip()
        if cached_model_supports_effort(harness_id, target_model, session.workspace) is False:
            self.flash(f"Reasoning effort is not supported for {target_model}.", level="error")
            return False
        cached_eff = cached_model_efforts(harness_id, target_model, session.workspace)
        if cached_eff is not None and cached_eff.options:
            try:
                resolve_requested_effort(cleaned, adapt_effort_options(cached_eff))
            except Exception as error:  # noqa: BLE001
                self.flash(describe_error(error), level="error")
                return False
        elif not valid_effort_id(cleaned) or cleaned.lower() not in CANONICAL_EFFORTS:
            self.flash(
                f"Unknown or unverified reasoning effort {cleaned!r}; wait for the turn to finish.",
                level="error",
            )
            return False

        async def _apply_after_turn(ctx: CommandContext) -> CommandResult:
            await self._workbench_external_effort(session, ctx.argument)
            return CommandResult(relayout=True)

        queued_cmd = Command("/effort", "switch external effort after turn", "app", _apply_after_turn)
        session.queued_commands = [
            item for item in session.queued_commands if getattr(item[0], "name", "") != "/effort"
        ]
        session.queued_commands.append((queued_cmd, cleaned, raw))
        self.flash(f"Queued /effort {cleaned} to apply after this turn", level="info")
        return True

    async def _workbench_patch_worker_settings(
        self,
        session: TuiSessionState,
        *,
        model: str | None = None,
        effort: str | None = None,
        permission: str | None = None,
        previous_model: str | None = None,
        previous_effort: str | None = None,
        previous_driver_model: str | None = None,
        previous_driver_effort: str | None = None,
    ) -> bool:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return True
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            if session.session_id != sid:
                return True
            payload: dict[str, Any] = {"session_id": sid}
            if model is not None:
                payload["model"] = model
            if effort is not None:
                payload["effort"] = effort
            if permission is not None:
                payload["permission"] = permission
            if len(payload) > 1:
                requested_model = model or session.model
                reply = await worker.request("PATCH", "/settings", payload)
                if session.session_id != sid:
                    return True
                body = reply.body if isinstance(reply.body, dict) else {}
                model_body = body.get("model")
                if isinstance(model_body, dict) and requested_model == session.model:
                    value = model_body.get("compact_percent")
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and requested_model:
                        session.compact_percents[requested_model] = float(value)
                if requested_model == session.model:
                    effective_effort = body.get("effort")
                    if isinstance(effective_effort, str) and effective_effort and effective_effort != session.effort:
                        previous_effective = session.effort or ""
                        session.effort = effective_effort
                        session.transcript.effort_changed(previous_effective, effective_effort)
                        from ..agent.session_driver import NativeServerDriver

                        if isinstance(session.driver, NativeServerDriver):
                            session.driver.effort = effective_effort
                            session.driver._synced_settings = None
            return True
        except Exception as error:  # noqa: BLE001 - surface error in flash
            from ..agent.session_driver import NativeServerDriver

            driver = session.driver if isinstance(session.driver, NativeServerDriver) else None
            if model is not None and session.model == model and previous_model is not None:
                session.model = previous_model
                if previous_effort is not None:
                    session.effort = previous_effort
                if driver is not None:
                    if previous_driver_model is not None:
                        driver.model = previous_driver_model
                    if previous_driver_effort is not None:
                        driver.effort = previous_driver_effort
                    driver._synced_settings = None
            elif effort is not None and session.effort == effort and previous_effort is not None:
                session.effort = previous_effort
                if driver is not None and previous_driver_effort is not None:
                    driver.effort = previous_driver_effort
                    driver._synced_settings = None
            self.flash(f"Could not update setting: {describe_error(error)}", level="error")
            return False

    async def _flush_pending_external_rename_async(self, session_id: str | None) -> bool:
        """Persist any title change staged while an external session held ``writer_lock``."""
        if not session_id:
            return False
        staged = self._pending_external_renames.pop(session_id, None)
        if staged is None:
            return False
        workspace, session_key, cleaned = staged
        from zettcode.sdk.errors import SessionLockedError
        from zettcode.sdk.external_session import rename_foreground_session

        try:
            await asyncio.to_thread(rename_foreground_session, workspace, session_id, cleaned)
        except SessionLockedError as error:
            self._pending_external_renames.setdefault(session_id, staged)
            self.flash(f"Could not save title: {describe_error(error)}", level="error")
            return False
        except Exception as error:  # noqa: BLE001
            self.flash(f"Could not save title: {describe_error(error)}", level="error")
            return False
        if self._workbench is not None and (sess := self._workbench.sessions.get(session_key)) is not None:
            sess.title = cleaned
            if self._workbench.active_session_key == session_key:
                self._session_title = cleaned
            self._invalidate_workbench()
        return True

    def _flush_pending_external_rename(self, session_id: str | None) -> None:
        """Schedule an async flush of any staged external title rename when invoked from sync cleanup."""
        if not session_id or session_id not in self._pending_external_renames:
            return
        asyncio.ensure_future(self._flush_pending_external_rename_async(session_id))

    def _workbench_rename_session(self, session_key: str, new_title: str) -> None:
        """Rename a session from the sidebar inline editor or ``/title`` and persist it."""
        workbench = self._ensure_workbench()
        session = workbench.sessions.get(session_key)
        if session is None:
            return
        cleaned = terminal_safe(new_title.strip())[:64]
        if not cleaned:
            return
        if session.title_task is not None and not session.title_task.done():
            session.title_task.cancel()
        session.title_task = None
        session.auto_title_pending = False
        session.auto_title_question = None
        session.auto_title_attempts = 0
        if session.runtime_kind == "external":
            sid = session.session_id or (
                self._foreground_session.id
                if session.is_primary_local and self._foreground_session is not None
                else None
            )
            if session.is_primary_local and sid:
                cancel_ext_title = getattr(self._foreground_harness, "cancel_external_title_task", None)
                if callable(cancel_ext_title):
                    cancel_ext_title(sid)
            external_busy = (
                (session.is_primary_local and self._turn_running) or session.is_working or session.is_attention
            )
            if sid and external_busy:
                self._pending_external_renames[sid] = (session.workspace, session.key, cleaned)
                session.title = cleaned
                if session.driver is not None and hasattr(session.driver, "title"):
                    session.driver.title = cleaned
                if workbench.active_session_key == session.key:
                    self._session_title = cleaned
                self.flash(f"renamed to {cleaned}", level="info")
                self._invalidate_workbench()
                return
            if sid:
                workspace = session.workspace

                async def _rename_external() -> None:
                    from zettcode.sdk.external_session import rename_foreground_session

                    try:
                        await asyncio.to_thread(rename_foreground_session, workspace, sid, cleaned)
                    except Exception as error:  # noqa: BLE001 - show inline save failure without mutating UI
                        self.flash(f"Could not save title: {describe_error(error)}", level="error")
                        return
                    session.title = cleaned
                    if session.driver is not None and hasattr(session.driver, "title"):
                        session.driver.title = cleaned
                    if workbench.active_session_key == session.key:
                        self._session_title = cleaned
                    self.flash(f"renamed to {cleaned}", level="info")
                    self._invalidate_workbench()

                session.title_task = asyncio.ensure_future(_rename_external())
                return
            session.title = cleaned
            if session.is_primary_local:
                self._foreground_draft_title = cleaned
            if session.driver is not None and hasattr(session.driver, "title"):
                session.driver.title = cleaned
            if workbench.active_session_key == session.key:
                self._session_title = cleaned
            self.flash(f"renamed to {cleaned}", level="info")
            self._invalidate_workbench()
            return
        session.title = cleaned
        if workbench.active_session_key == session.key:
            self._session_title = cleaned
        self.flash(f"renamed to {cleaned}", level="info")
        self._invalidate_workbench()
        if session.is_primary_local:
            rename = getattr(self, "rename_session", None)
            if callable(rename):

                async def _rename_primary() -> None:
                    try:
                        await rename(cleaned)
                    except Exception as error:  # noqa: BLE001 - show inline save failure
                        self.flash(f"Could not save title: {describe_error(error)}", level="error")

                asyncio.ensure_future(_rename_primary())
        elif session.runtime_kind == "native" and session.session_id:
            asyncio.ensure_future(self._workbench_rename_remote(session, cleaned))

    async def _workbench_rename_remote(self, session: TuiSessionState, title: str) -> None:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            if session.session_id != sid:
                return
            await worker.request("POST", "/sessions/current/rename", {"title": title, "session_id": sid})
        except Exception as error:  # noqa: BLE001
            self.flash(f"Could not save title: {describe_error(error)}", level="error")

    async def _workbench_apply_compact_percent(
        self,
        session: TuiSessionState,
        percent: float,
        *,
        model_key: str,
        model_id: str = "",
        seq: int,
        previous: float | None = None,
    ) -> None:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            if session.session_id != sid:
                return
            reply = await worker.request(
                "PATCH",
                "/settings",
                {"compact_percent": percent, "session_id": sid, "model": model_key},
            )
            body = reply.body if isinstance(reply.body, dict) else {}
            model_body = body.get("model")
            effective = percent
            response_name: str | None = None
            response_id: str | None = None
            if isinstance(model_body, dict):
                value = model_body.get("compact_percent")
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    effective = float(value)
                if isinstance(model_body.get("name"), str):
                    response_name = model_body["name"]
                if isinstance(model_body.get("model"), str):
                    response_id = model_body["model"]
            identified = response_name is not None or response_id is not None
            matches_target = (response_name is not None and response_name == model_key) or (
                response_id is not None and bool(model_id) and response_id == model_id
            )
            if identified and not matches_target:
                if session.compact_requests.get(model_key) == seq:
                    if previous is None:
                        session.compact_percents.pop(model_key, None)
                    else:
                        session.compact_percents[model_key] = previous
                self.flash(
                    f"Could not update compaction point: worker changed {response_name or response_id!r} instead of {model_key!r}",
                    level="error",
                )
                return
            if session.compact_requests.get(model_key) == seq:
                session.compact_percents[model_key] = effective
            unsaved = body.get("unsaved")
            if isinstance(unsaved, str) and unsaved:
                self.flash(f"Compaction set to {percent:g}% (not saved: {unsaved})", level="info")
            else:
                self.flash(f"Compaction threshold set to {percent:g}%", level="success")
        except Exception as error:  # noqa: BLE001
            if session.compact_requests.get(model_key) == seq:
                if previous is None:
                    session.compact_percents.pop(model_key, None)
                else:
                    session.compact_percents[model_key] = previous
            self.flash(f"Could not update compaction point: {describe_error(error)}", level="error")

    async def _workbench_external_side_question(self, session: TuiSessionState, question: str) -> None:
        """Stream an isolated ``/btw`` side question over a secondary external session's ``ExternalHistory``."""
        from time import monotonic

        from zettcode.sdk.external_session import ForegroundSession
        from zettcode.sdk.external_title import ask_external_side

        from .widgets.side_answer import SideAnswer

        prev = session.side_task
        if prev is not None and not prev.done() and prev is not asyncio.current_task():
            prev.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(prev, timeout=1.5)
        answer = SideAnswer(question=question)
        session.side_answer = answer
        if self._workbench is not None and self._workbench.active_session_key == session.key:
            self.side_answer_panel.set_answer(answer)

        def _sync_panel() -> None:
            if self.side_answer_panel.answer is answer:
                if self.side_answer_panel.body.markdown.text != answer.body:
                    self.side_answer_panel.body.set_text(answer.body)
                self.side_answer_panel.refresh()

        async def _stream_ext_side() -> None:
            context_lines: list[str] = []
            if session.session_id:
                with contextlib.suppress(Exception):
                    fg: Any = getattr(session.driver, "session", None)
                    if fg is None:
                        fg = await asyncio.to_thread(ForegroundSession.read, session.workspace, session.session_id)
                    if fg is not None:
                        page = await asyncio.to_thread(fg.history, limit=40)
                        for ev in page.events:
                            if ev.kind == "user" and isinstance(t := ev.payload.get("text"), str) and t.strip():
                                context_lines.append(f"User: {t.strip()[:600]}")
                            elif ev.kind == "assistant" and isinstance(t := ev.payload.get("text"), str) and t.strip():
                                context_lines.append(f"Assistant: {t.strip()[:600]}")
            sec_ws = session.workspace.expanduser().resolve()
            pri_ws = self.client.workspace.expanduser().resolve()
            if context_lines:
                joined = "\n".join(context_lines[-16:])
                prompt_text = (
                    f"Side question about the current external conversation in workspace {sec_ws} "
                    f"(resolve all file/search tool paths inside {sec_ws}):\n\n"
                    f"<conversation_excerpt>\n{joined}\n</conversation_excerpt>\n\n"
                    f"Question: {question}"
                )
            else:
                prompt_text = (
                    f"Side question in workspace {sec_ws} "
                    f"(resolve all file/search tool paths inside {sec_ws}):\n\n"
                    f"Question: {question}"
                )

            def _on_delta(text: str) -> None:
                if session.side_answer is not answer:
                    return
                answer.body += text
                answer.activity = "Writing answer"
                _sync_panel()

            def _on_activity(label: str) -> None:
                if session.side_answer is not answer:
                    return
                answer.activity = label
                _sync_panel()

            def _on_tool_start(call_id: str, name: str) -> None:
                answer.tools[call_id] = name

            def _on_tool_end(call_id: str) -> None:
                answer.tools.pop(call_id, None)

            try:
                answer.activity = "Waiting for model"
                _sync_panel()
                if sec_ws != pri_ws:
                    worker = await self._ensure_worker_pool().acquire(sec_ws)
                    async with contextlib.aclosing(
                        worker.ask_side_question_stream(prompt_text, ephemeral=True)
                    ) as stream:
                        async for event_name, payload in stream:
                            if session.side_answer is not answer:
                                answer.state = "stopped"
                                answer.activity = ""
                                break
                            kind = str(payload.get("type", event_name))
                            if kind == "text_delta":
                                text = str(payload.get("text", ""))
                                if text:
                                    _on_delta(text)
                            elif kind in ("tool_started", "server_tool_started"):
                                call_id = str(payload.get("call_id", ""))
                                tool_name = str(payload.get("name", "tool"))
                                _on_tool_start(call_id, tool_name)
                                _on_activity(f"Running {tool_name}")
                            elif kind in ("tool_finished", "server_tool_finished"):
                                call_id = str(payload.get("call_id", ""))
                                _on_tool_end(call_id)
                                _on_activity("Waiting for model")
                            elif kind == "reasoning_started":
                                _on_activity("Thinking")
                            elif kind == "reasoning_finished":
                                _on_activity("Waiting for model")
                            elif kind == "model_stopped":
                                answer.state = "stopped"
                                answer.activity = str(payload.get("message") or payload.get("reason") or "").replace(
                                    "_", " "
                                )
                                _sync_panel()
                            elif event_name == "result":
                                text = str(payload.get("text", ""))
                                if text and not answer.body:
                                    answer.body = text
                                answer.state = "answered"
                                answer.activity = ""
                                _sync_panel()
                            elif event_name == "cancelled":
                                answer.state = "stopped"
                                answer.activity = ""
                                _sync_panel()
                            elif event_name == "error":
                                answer.state = "failed"
                                answer.activity = ""
                                answer.body = str(payload.get("message", "Side question failed"))
                                _sync_panel()
                    if session.side_answer is answer and answer.state not in ("stopped", "failed"):
                        answer.state = "answered"
                        answer.activity = ""
                else:
                    reply = await ask_external_side(
                        self.client,
                        prompt_text,
                        on_delta=_on_delta,
                        on_activity=_on_activity,
                        on_tool_start=_on_tool_start,
                        on_tool_end=_on_tool_end,
                    )
                    if session.side_answer is answer:
                        if reply and answer.body != reply:
                            answer.body = reply
                        answer.state = "answered"
                        answer.activity = ""
            except asyncio.CancelledError:
                answer.state = "stopped"
                answer.activity = ""
                raise
            except Exception as error:  # noqa: BLE001
                answer.state = "failed"
                answer.activity = ""
                answer.body = describe_error(error)
            finally:
                answer.ended = monotonic()
                _sync_panel()
                if session.side_task is asyncio.current_task():
                    session.side_task = None

        task = asyncio.create_task(_stream_ext_side())
        session.side_task = task
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _workbench_side_question(self, session: TuiSessionState, question: str) -> None:
        """Stream a ``/btw`` side question into the shared :attr:`side_answer_panel`."""
        from time import monotonic

        from .widgets.side_answer import SideAnswer

        if not session.session_id:
            return
        # Cancel any prior side question on this session (both local task and server-side run).
        prev = session.side_task
        if prev is not None and not prev.done() and prev is not asyncio.current_task():
            prev.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(prev, timeout=1.5)
        answer = SideAnswer(question=question)
        session.side_answer = answer
        if self._workbench is not None and self._workbench.active_session_key == session.key:
            self.side_answer_panel.set_answer(answer)

        def _sync_panel() -> None:
            if self.side_answer_panel.answer is answer:
                if self.side_answer_panel.body.markdown.text != answer.body:
                    self.side_answer_panel.body.set_text(answer.body)
                self.side_answer_panel.refresh()

        async def _stream_side() -> None:
            sid = session.session_id or ""
            try:
                worker = await self._ensure_worker_pool().acquire(session.workspace)
                # Closing the stream cancels ONLY this /btw JSON-RPC request id via stdio cancel,
                # never sending a session-wide /runs/cancel that could kill an active main turn.
                async with contextlib.aclosing(worker.ask_side_question_stream(question, session_id=sid)) as stream:
                    async for event_name, payload in stream:
                        if session.side_answer is not answer:
                            answer.state = "stopped"
                            answer.activity = ""
                            answer.ended = monotonic()
                            _sync_panel()
                            break
                        kind = str(payload.get("type", event_name))
                        if kind == "text_delta":
                            text = str(payload.get("text", ""))
                            if text:
                                answer.body += text
                                answer.activity = "Writing answer"
                                _sync_panel()
                        elif kind in ("tool_started", "server_tool_started"):
                            call_id = str(payload.get("call_id", ""))
                            tool_name = str(payload.get("name", "tool"))
                            answer.tools[call_id] = tool_name
                            answer.activity = f"Running {tool_name}"
                            _sync_panel()
                        elif kind in ("tool_finished", "server_tool_finished"):
                            call_id = str(payload.get("call_id", ""))
                            answer.tools.pop(call_id, None)
                            answer.activity = "Waiting for model"
                            _sync_panel()
                        elif kind == "reasoning_started":
                            answer.activity = "Thinking"
                            _sync_panel()
                        elif kind == "reasoning_finished":
                            answer.activity = "Waiting for model"
                            _sync_panel()
                        elif kind == "model_stopped":
                            answer.state = "stopped"
                            answer.activity = str(payload.get("message") or payload.get("reason") or "").replace(
                                "_", " "
                            )
                            _sync_panel()
                        elif event_name == "result":
                            text = str(payload.get("text", ""))
                            if text and not answer.body:
                                answer.body = text
                            answer.state = "answered"
                            answer.activity = ""
                            answer.ended = monotonic()
                            _sync_panel()
                        elif event_name == "cancelled":
                            answer.state = "stopped"
                            answer.activity = ""
                            answer.ended = monotonic()
                            _sync_panel()
                        elif event_name == "error":
                            answer.state = "failed"
                            answer.activity = ""
                            answer.ended = monotonic()
                            answer.body = str(payload.get("message", "Side question failed"))
                            _sync_panel()
                if answer.ended is None:
                    answer.state = "answered"
                    answer.activity = ""
                    answer.ended = monotonic()
                    _sync_panel()
            except asyncio.CancelledError:
                answer.state = "stopped"
                answer.activity = ""
                answer.ended = monotonic()
                _sync_panel()
                raise
            except Exception as error:  # noqa: BLE001
                answer.state = "failed"
                answer.activity = ""
                answer.ended = monotonic()
                answer.body = describe_error(error)
                _sync_panel()
            finally:
                if session.side_task is asyncio.current_task():
                    session.side_task = None

        task = asyncio.create_task(_stream_side())
        session.side_task = task
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _workbench_export_external(self, session: TuiSessionState, raw_path: str) -> None:
        from zettcode.sdk.external_session import ForegroundSession

        sid = session.session_id
        if not sid:
            return
        try:
            fg = await asyncio.to_thread(ForegroundSession.read, session.workspace, sid)
            written = await asyncio.to_thread(fg.export_markdown, raw_path.strip() or None)
            session.transcript.notice(f"Exported conversation to {written}")
        except Exception as error:  # noqa: BLE001
            session.transcript.error(f"Could not export session: {describe_error(error)}")
        self.app.request_layout()
        self._invalidate_workbench()

    async def _workbench_export_remote(self, session: TuiSessionState, raw_path: str) -> None:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            query = urlencode({"session_id": sid})
            reply = await worker.request("GET", f"/sessions/current/export?{query}")
            html = reply.body if isinstance(reply.body, str) else ""
            if not html:
                self.flash("Export returned empty output.", level="error")
                return
            if raw_path:
                target = Path(raw_path).expanduser()
                if not target.is_absolute():
                    target = workspace / target
            else:
                target = workspace / f"zettcode-{sid[:8]}.html"
            target.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(target.write_text, html, "utf-8")
            session.transcript.notice(f"Exported conversation to {target}")
        except Exception as error:  # noqa: BLE001
            session.transcript.error(f"Could not export session: {describe_error(error)}")
        self.app.request_layout()
        self._invalidate_workbench()

    async def _workbench_fork_remote(self, session: TuiSessionState) -> str | None:
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            return None
        try:
            worker = await self._ensure_worker_pool().acquire(workspace)
            query = urlencode({"session_id": sid})
            reply = await worker.request("POST", f"/sessions/current/fork?{query}")
            body = reply.body if isinstance(reply.body, dict) else {}
            new_id = str(body.get("id", ""))
            if not new_id:
                self.flash("Fork failed: server did not return a session id.", level="error")
                return None
            from ..agent.workbench import TuiSessionState, native_session_bytes, native_session_key

            workbench = self._ensure_workbench()
            fork_key = native_session_key(new_id)
            title = str(body.get("title") or session.title or UNTITLED_SESSION)
            forked = TuiSessionState(
                key=fork_key,
                workspace=session.workspace,
                runtime_kind="native",
                session_id=new_id,
                model=session.model,
                effort=session.effort,
                mode=session.mode,
                bot_id=session.bot_id,
                title=title,
                status="unloaded",
                last_activity_at=self._now(),
                conversation_bytes=native_session_bytes(session.workspace, new_id, store=self._workbench_store()),
            )
            workbench.add_session(forked)
            self._request_activate(fork_key)
            self.flash(f"Forked into session {new_id[:8]}", level="success")
            return new_id
        except Exception as error:  # noqa: BLE001
            self.flash(f"Could not fork session: {describe_error(error)}", level="error")
            return None

    def _workbench_continue_remote(self, session: TuiSessionState) -> None:
        if session.runtime_kind != "native":
            self.flash("/continue is only supported for native ZettCode sessions.", level="info")
            return
        from ..agent.session_driver import NativeServerDriver

        if session.driver is None or not isinstance(session.driver, NativeServerDriver):
            session.driver = self._build_native_driver(session)
        driver = session.driver
        assert isinstance(driver, NativeServerDriver)
        session.status = "starting"
        session.turn_started_at = self._now()
        session.last_activity_at = session.turn_started_at
        session.activity_estimated = False
        self._busy = True
        self._activity = Activity.RUNNING
        self.app.scheduler.animate("activity", active=True)

        async def _resume() -> None:
            try:
                await driver.resume_turn()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                session.transcript.error(describe_error(error))
                self._on_driver_finished(session.key, False, "failed", None)

        session.run_task = asyncio.ensure_future(_resume())
        self._ensure_inbox_watch(session.workspace)
        self._invalidate_workbench()

    async def _workbench_compact_remote(self, session: TuiSessionState) -> None:
        if session.runtime_kind != "native":
            session.transcript.notice("/compact is available for native ZettCode sessions.")
            return
        if session.locked:
            session.transcript.error("Session is open in another ZettCode process (read-only).")
            return
        sid = session.session_id
        workspace = session.workspace
        if not sid:
            session.transcript.notice("Nothing to compact yet.")
            return
        session.transcript.start_compaction()
        session.status = "working"
        if self._workbench is not None and self._workbench.active_session_key == session.key:
            self._busy = True
            self._activity = Activity.RUNNING
            self._note = "/compact …"
            self.app.scheduler.animate("activity", active=True)
        self.app.request_layout()
        self._invalidate_workbench()
        completed = False
        try:
            await self.wait_for_frame()
            worker = await self._ensure_worker_pool().acquire(workspace)
            if (session.model or session.effort or session.permission) and callable(
                getattr(worker, "patch_settings", None)
            ):
                await worker.patch_settings(
                    session_id=sid,
                    model=session.model,
                    effort=session.effort,
                    permission=session.permission,
                )
            query = urlencode({"session_id": sid})
            reply = await worker.request("POST", f"/sessions/current/compact?{query}", timeout=None)
            body = reply.body if isinstance(reply.body, dict) else {}
            if body.get("applied"):
                summary = str(body.get("summary") or "").strip()
                if summary:
                    session.transcript.append_compaction(summary)
                session.transcript.complete_compaction()
                session.transcript.notice(
                    f"Compacted: compressed {body.get('compressed', 0)} messages, kept {body.get('kept', 0)}."
                )
                with contextlib.suppress(Exception):
                    current_fn = getattr(worker, "current_session", None)
                    info = await current_fn(sid) if callable(current_fn) else None
                    raw_usage = info.get("usage") if isinstance(info, dict) else None
                    if isinstance(raw_usage, dict):
                        from ..agent.session_driver import _usage_from_dict

                        session.usage = _usage_from_dict(raw_usage)
                        if self._workbench is not None and self._workbench.active_session_key == session.key:
                            self._usage = session.usage
            else:
                session.transcript.complete_compaction()
                session.transcript.notice(
                    "Nothing compacted — only turns before the latest turn can be summarized (when the summary is smaller)."
                )
            completed = True
        except asyncio.CancelledError:
            session.transcript.complete_compaction("Compacting stopped")
            raise
        except Exception as error:  # noqa: BLE001
            session.transcript.complete_compaction()
            session.transcript.error(f"/compact: {describe_error(error)}")
        finally:
            session.status = "idle"
            if self._workbench is not None and self._workbench.active_session_key == session.key:
                self._busy = False
                self._activity = Activity.READY
                self._note = None
                self.app.scheduler.animate("activity", active=False)
            self._settle_session_queues(session, completed=completed, turn=False)
            self.app.request_layout()
            self._invalidate_workbench()

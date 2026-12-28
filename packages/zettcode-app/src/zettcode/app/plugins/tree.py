"""The optional ``tree`` terminal plugin: exposes ``/tree`` (session ancestry browser)."""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING

from zettcode.plugin_api.commands import CommandContext, CommandResult
from zettcode.plugin_api.host import HOST_LINK, HostLink
from zettcode.plugin_api.plugin import TuiPlugin
from zettcode.wire import HARNESS_ZETTCODE

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext

    from ..ui.app import ZettCodeApp

__all__ = ["TreePlugin"]


def _resolve_shell(context: CommandContext, link: HostLink | None) -> ZettCodeApp:
    from ..ui.app import ZettCodeApp

    if link is not None and isinstance(link.host, ZettCodeApp):
        return link.host
    if isinstance(context.host, ZettCodeApp):
        return context.host
    raise RuntimeError("/tree requires the terminal shell")


class TreePlugin(TuiPlugin):
    """``/tree``: browse active and historical sessions by parent."""

    name = "tree"
    description = "Browse active and historical sessions by parent (/tree)"

    def activate(self, ctx: PluginContext) -> None:
        """Register ``/tree`` when running in a terminal."""
        if ctx.tui is None:
            return
        link = ctx.find(HOST_LINK, HostLink)
        cached_tree: dict[str | None, object] = {}

        async def tree(context: CommandContext) -> CommandResult:
            from zettcode.sdk.session_tree import SessionTree, TreeSession, TreeTelemetry, read_session_tree

            from ..ui.widgets.session_tree import SessionTreePage

            if context.argument:
                raise ValueError("Usage: /tree")
            shell = _resolve_shell(context, link)
            host = context.host
            config = shell.client.config

            def _wb_updated_at(wb: object, sid: str) -> float | None:
                if wb is None or getattr(wb, "session_id", None) != sid:
                    return None
                stamp = getattr(wb, "last_activity_at", 0.0)
                return stamp if isinstance(stamp, (int, float)) and stamp > 0 and math.isfinite(stamp) else None

            local = None
            if host is not None and getattr(host, "is_remote", False):
                remote_session = host.client.session
                current_id = remote_session.id or None
                if current_id is not None:
                    remote_model = host.client.active_model
                    active_wb = shell._workbench.active_session() if shell._workbench is not None else None
                    harness_name = (
                        (active_wb.harness_id or HARNESS_ZETTCODE)
                        if active_wb is not None and active_wb.runtime_kind == "external"
                        else HARNESS_ZETTCODE
                    )
                    ctx_tokens: int | None = None
                    ctx_window: int | None = None
                    if (
                        active_wb is not None
                        and active_wb.runtime_kind == "external"
                        and active_wb.external_usage is not None
                    ):
                        ctx_tokens = active_wb.external_usage.context
                        ctx_window = active_wb.external_usage.window
                    elif active_wb is not None and active_wb.usage.requests and active_wb.usage.context_tokens:
                        ctx_tokens = active_wb.usage.context_tokens
                        ctx_window = remote_model.context_window if remote_model is not None else None
                    local = TreeSession(
                        session_id=current_id,
                        workspace=str(host.client.workspace),
                        harness=harness_name,
                        active=not remote_session.locked,
                        telemetry=TreeTelemetry(
                            model=(
                                remote_model.name
                                if remote_model is not None
                                else (active_wb.model if active_wb is not None else None)
                            ),
                            effort=(host.client.effort or None) if remote_model is not None else None,
                            context_tokens=ctx_tokens,
                            context_window=ctx_window,
                        )
                        if not remote_session.locked
                        else TreeTelemetry(),
                        updated_at=None if remote_session.locked else _wb_updated_at(active_wb, current_id),
                    )
            elif shell.native_session_visible:
                session = shell.client.session
                current_id = session.id
                model = shell.model
                active_wb = shell._workbench.active_session() if shell._workbench is not None else None
                local = TreeSession(
                    session_id=current_id,
                    workspace=str(config.workspace),
                    harness=HARNESS_ZETTCODE,
                    active=not session.locked,
                    telemetry=TreeTelemetry(
                        model=model.name if model is not None else None,
                        effort=(shell.client.effort or None) if model is not None else None,
                        context_tokens=shell.client.measured_context_tokens,
                        context_window=model.context_window if model is not None else None,
                        session_cache=shell.client.session_cache,
                    )
                    if not session.locked
                    else TreeTelemetry(),
                    updated_at=None if session.locked else _wb_updated_at(active_wb, current_id),
                )
            elif (foreground := shell.foreground_session) is not None:
                current_id = foreground.id
                active_wb = shell._workbench.active_session() if shell._workbench is not None else None
                local = TreeSession(
                    session_id=current_id,
                    workspace=str(foreground.workspace),
                    harness=foreground.harness,
                    active=True,
                    telemetry=TreeTelemetry(model=foreground.model),
                    updated_at=_wb_updated_at(active_wb, current_id),
                )
            else:
                current_id = None  # An external draft does not yet have its own session ID.

            def _consume_exception(task: asyncio.Task[object]) -> None:
                if not task.cancelled():
                    task.exception()

            load_task: asyncio.Task[SessionTree] = asyncio.create_task(
                asyncio.to_thread(read_session_tree, store=config.store, current_id=current_id, local=local)
            )
            load_task.add_done_callback(_consume_exception)
            pending_task: asyncio.Task[SessionTree] | None = None
            turn_active = shell.task is not None and not shell.task.done()
            if turn_active and current_id not in cached_tree:
                snapshot: SessionTree = await load_task
                cached_tree[current_id] = snapshot
            else:
                done, _ = await asyncio.wait({load_task}, timeout=0.06)
                if load_task in done:
                    snapshot = load_task.result()
                    cached_tree[current_id] = snapshot
                else:
                    prior = cached_tree.get(current_id)
                    if isinstance(prior, SessionTree):
                        snapshot = prior
                    else:
                        snapshot = SessionTree(active=(), all=(), broker_error="Loading sessions\u2026")
                    pending_task = load_task
            # An approval or question may have arrived while the snapshot was being read. Do not cover it.
            screens = shell.app.screens
            if next(screen for screen in reversed(screens) if screen.interactive) is not screens.base:
                if pending_task is not None:
                    pending_task.cancel()
                shell.flash("Session tree not opened: another panel is open", level="info")
                return CommandResult()
            page = SessionTreePage(snapshot, on_cancel=shell.close_page)
            if pending_task is not None:

                async def _apply_tree() -> None:
                    try:
                        fresh = await pending_task
                    except asyncio.CancelledError:
                        return
                    except Exception as error:  # noqa: BLE001
                        page.set_tree(SessionTree(active=(), all=(), broker_error=f"Could not read sessions: {error}"))
                        return
                    cached_tree[current_id] = fresh
                    page.set_tree(fresh)

                page.attach_loader(asyncio.create_task(_apply_tree()), pending_task)
            return CommandResult(widget=page)

        ctx.tui.register_command(
            "tree",
            "browse active and historical sessions by parent: /tree opens a panel",
            tree,
            when_busy="now",
        )

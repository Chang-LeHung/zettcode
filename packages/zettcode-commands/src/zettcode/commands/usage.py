"""``/usage``: what this workspace and all workspaces have spent."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.engine.storage.layout import find_workspace
from zettcode.engine.storage.ledger import GlobalLedgerReader, LedgerReader
from zettcode.plugin_api.commands import CommandContext, CommandResult
from zettcode.plugin_api.plugin import TuiPlugin, require_tui
from zettcode.presenters import labels
from zettcode.sdk.translation import global_ledger_from, ledger_from, session_usage_for
from zettcode.sdk.types import GlobalUsage, WorkspaceUsage

from .usage_page import UsagePage

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext


class UsageCommand(TuiPlugin):
    """``/usage``: what this workspace and all workspaces have spent, by model, session, day and workspace.

    The numbers are read back from the stored conversations, so the page covers every
    session of the workspace (and, on demand, every owned workspace under the store root),
    not only the one open, and an hour from now it will still agree with the files. It only
    reads, so it may run beside a request.
    """

    name = "usage"
    description = "Token use by model, by session, by day and across workspaces"
    tips = ("/usage shows tokens, cache and timing for this workspace and all workspaces; /resume lists per session.",)

    def activate(self, ctx: PluginContext) -> None:
        """Register ``/usage``; the store keeps readers, so a second look re-reads only what changed."""
        config = ctx.config
        tui = require_tui(ctx)
        fallback_global_reader: GlobalLedgerReader | None = None
        #: One reader per workspace folder, kept across opens so its fold and index caches survive a second look.
        local_readers: dict[Path, LedgerReader] = {}

        def local_reader(folder: Path) -> LedgerReader:
            """Return the reader kept for ``folder``, made on its first use."""
            reader = local_readers.get(folder)
            if reader is None:
                reader = local_readers[folder] = LedgerReader.at(folder)
            return reader

        async def read_local(folder: Path) -> WorkspaceUsage:
            """Read one workspace folder's ledger on the reader it already has, off the event loop."""
            return ledger_from(await asyncio.to_thread(local_reader(folder).read))

        async def load_global() -> GlobalUsage:
            nonlocal fallback_global_reader
            service = ctx.agent.usage_ledger_service()
            if service is not None:
                return global_ledger_from(await service.global_ledger())
            if fallback_global_reader is None:
                fallback_global_reader = GlobalLedgerReader(config.store)
            return global_ledger_from(await asyncio.to_thread(fallback_global_reader.read))

        async def load_page_global(host: object) -> GlobalUsage:
            if getattr(host, "is_remote", False):
                remote = getattr(getattr(host, "client", None), "global_usage", None)
                if callable(remote):
                    return await remote()
            return await load_global()

        async def show(context: CommandContext) -> CommandResult:
            """Open the usage page for the active workspace, with global and workspace views on demand."""
            host = context.host
            if host is not None and getattr(host, "is_remote", False):
                active_workspace = host.client.workspace
                local_folder = find_workspace(config.store, active_workspace)
                if local_folder.is_dir():
                    usage = await read_local(local_folder)
                else:
                    usage = await host.client.usage_ledger()
            else:
                service = ctx.agent.usage_ledger_service()
                if service is not None:
                    usage = ledger_from(await service.ledger())
                else:
                    usage = await read_local(find_workspace(config.store, config.workspace))
                active_workspace = config.workspace

            active_path = Path(active_workspace).expanduser().resolve()
            client = getattr(host, "client", None) if host is not None else None
            fg_choice = getattr(host, "_foreground_choice", None) if host is not None else None
            if fg_choice is not None:
                fg_session = getattr(host, "_foreground_session", None)
                session_id = getattr(fg_session, "id", None)
                session_title = getattr(host, "session_title", None) or fg_choice.title
                fg_usage = getattr(host, "_foreground_usage", None)
                from zettcode.sdk.types import Usage

                live_usage = (
                    Usage(
                        input_tokens=getattr(fg_usage, "sent", None) or 0,
                        output_tokens=getattr(fg_usage, "made", None) or 0,
                        cache_read_tokens=(getattr(getattr(fg_usage, "cache", None), "read_tokens", 0) or 0),
                        seconds=getattr(fg_usage, "seconds", None) or 0.0,
                        requests=getattr(fg_usage, "requests", None) or 0,
                        cache_reported=getattr(fg_usage, "cache", None) is not None,
                    )
                    if fg_usage is not None
                    else None
                )
                model_name = getattr(host, "_foreground_model", None) or fg_choice.model
            else:
                session_obj = getattr(client, "session", None) if client is not None else None
                session_id = getattr(session_obj, "id", None)
                session_title = getattr(session_obj, "title", None) or ""
                live_usage = getattr(host, "usage", None) if host is not None else None
                if live_usage is None and client is not None:
                    live_usage = getattr(client, "usage", None)
                active_model = getattr(client, "model", None) if client is not None else None
                model_name = getattr(active_model, "name", "") if active_model is not None else ""
            current_session_usage = (
                session_usage_for(
                    usage,
                    session_id,
                    fallback_usage=live_usage,
                    model_name=model_name,
                    title=session_title,
                )
                if session_id
                else None
            )
            session_label = session_title or (session_id[:8] if isinstance(session_id, str) and session_id else "")

            arg = context.argument.strip().lower()
            scope = "workspace"
            tab = "Models"
            window = "all"
            preloaded_global: GlobalUsage | None = None
            if arg in ("", "models"):
                tab = "Models"
            elif arg in ("session", "current"):
                scope = "session"
                tab = "Models"
            elif arg == "sessions":
                tab = "Sessions"
            elif arg == "calendar":
                tab = "Calendar"
            elif arg in ("today", "7d", "30d"):
                window = arg
            elif arg in ("all", "global", "all-models"):
                scope = "global"
                tab = "All Models"
                preloaded_global = await load_page_global(host)
            elif arg in ("workspaces", "ws"):
                tab = "Workspaces"
                preloaded_global = await load_page_global(host)
            else:
                return CommandResult(
                    message="Usage: /usage [session|models|sessions|calendar|all|workspaces|today|7d|30d]"
                )

            return CommandResult(
                widget=UsagePage(
                    usage,
                    workspace=labels.compact_path(active_path, limit=None),
                    workspace_path=str(active_path),
                    session_ledger=current_session_usage,
                    session_label=session_label,
                    global_ledger=preloaded_global,
                    load_global=lambda: load_page_global(host),
                    scope=scope,
                    window=window,
                    tab=tab,
                )
            )

        tui.register_command(
            "usage",
            "token use by model, session and day: /usage opens a panel, or /usage [session|global]",
            show,
            when_busy="now",
        )

"""``/usage``: what this workspace and all workspaces have spent."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.app.plugins.groups import require_tui
from zettcode.engine.storage.layout import find_workspace
from zettcode.engine.storage.ledger import GlobalLedgerReader, LedgerReader
from zettcode.plugin_api import USAGE_LEDGER
from zettcode.plugin_api.commands import CommandContext, CommandResult
from zettcode.plugin_api.plugin import TuiPlugin
from zettcode.presenters import labels
from zettcode.sdk.translation import global_ledger_from, ledger_from
from zettcode.sdk.types import GlobalUsage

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
                    usage = ledger_from(await asyncio.to_thread(LedgerReader.at(local_folder).read))
                else:
                    usage = await host.client.usage_ledger()
            else:
                service = ctx.agent.usage_ledger_service()
                if service is None:
                    raise LookupError(f"No plugin provides the {USAGE_LEDGER!r} service")
                usage = ledger_from(await service.ledger())
                active_workspace = config.workspace

            active_path = Path(active_workspace).expanduser().resolve()
            arg = context.argument.strip().lower()
            scope = "workspace"
            tab = "Models"
            window = "all"
            preloaded_global: GlobalUsage | None = None
            if arg in ("", "models"):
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
                return CommandResult(message="Usage: /usage [models|sessions|calendar|all|workspaces|today|7d|30d]")

            return CommandResult(
                widget=UsagePage(
                    usage,
                    workspace=labels.compact_path(active_path, limit=None),
                    workspace_path=str(active_path),
                    global_ledger=preloaded_global,
                    load_global=lambda: load_page_global(host),
                    scope=scope,
                    window=window,
                    tab=tab,
                )
            )

        tui.register_command(
            "usage",
            "Token use by model, by session, by day and across workspaces",
            show,
            when_busy="now",
        )

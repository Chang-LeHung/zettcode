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
from zettcode.sdk.external_quotas import HarnessQuota, read_cached_quotas, refresh_external_quotas
from zettcode.sdk.external_usage_ledger import (
    has_external_usage,
    merge_external_global_usage,
    merge_external_workspace_usage,
)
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

        def _read_local_sync(folder: Path, workspace: Path) -> WorkspaceUsage:
            native_usage = ledger_from(local_reader(folder).read())
            return merge_external_workspace_usage(workspace, native_usage)

        async def read_local(folder: Path, workspace: Path) -> WorkspaceUsage:
            """Read one workspace folder's ledger on the reader it already has, off the event loop."""
            return await asyncio.to_thread(_read_local_sync, folder, workspace)

        def _read_global_sync(reader: GlobalLedgerReader) -> GlobalUsage:
            return merge_external_global_usage(global_ledger_from(reader.read()))

        async def load_global() -> GlobalUsage:
            nonlocal fallback_global_reader
            service = ctx.agent.usage_ledger_service()
            if service is not None:
                native_global = global_ledger_from(await service.global_ledger())
                if not has_external_usage():
                    return native_global
                return await asyncio.to_thread(merge_external_global_usage, native_global)
            if fallback_global_reader is None:
                fallback_global_reader = GlobalLedgerReader(config.store)
            return await asyncio.to_thread(_read_global_sync, fallback_global_reader)

        async def load_page_global(host: object) -> GlobalUsage:
            if getattr(host, "is_remote", False):
                remote = getattr(getattr(host, "client", None), "global_usage", None)
                if callable(remote):
                    remote_global = await remote()
                    if not has_external_usage():
                        return remote_global
                    return await asyncio.to_thread(merge_external_global_usage, remote_global)
            return await load_global()

        cached_local: dict[Path, WorkspaceUsage] = {}
        cached_global: dict[tuple[bool, str], GlobalUsage] = {}

        def _consume_exception(task: asyncio.Task[object]) -> None:
            if not task.cancelled():
                task.exception()

        async def load_page_global_cached(host: object, key: tuple[bool, str]) -> GlobalUsage:
            loaded = await load_page_global(host)
            cached_global[key] = loaded
            return loaded

        async def show(context: CommandContext) -> CommandResult:
            """Open the usage page immediately, streaming slow local/global ledger reads asynchronously."""
            host = context.host
            is_remote = bool(host is not None and getattr(host, "is_remote", False))
            if is_remote:
                assert host is not None
                active_workspace = host.client.workspace
                local_folder = find_workspace(config.store, active_workspace)

                async def _read_ws() -> WorkspaceUsage:
                    if local_folder.is_dir():
                        return await read_local(local_folder, Path(active_workspace))
                    remote_usage = await host.client.usage_ledger()
                    if not has_external_usage():
                        return remote_usage
                    return await asyncio.to_thread(merge_external_workspace_usage, Path(active_workspace), remote_usage)
            else:
                active_workspace = config.workspace

                async def _read_ws() -> WorkspaceUsage:
                    service = ctx.agent.usage_ledger_service()
                    if service is not None:
                        native_ws = ledger_from(await service.ledger())
                        if not has_external_usage():
                            return native_ws
                        return await asyncio.to_thread(
                            merge_external_workspace_usage, Path(config.workspace), native_ws
                        )
                    return await read_local(find_workspace(config.store, config.workspace), Path(config.workspace))

            active_path = Path(active_workspace).expanduser().resolve()
            global_key = (is_remote, str(active_path) if is_remote else str(config.store))
            local_task: asyncio.Task[WorkspaceUsage] = asyncio.create_task(_read_ws())
            local_task.add_done_callback(_consume_exception)
            pending_local: asyncio.Task[WorkspaceUsage] | None = None
            if active_path in cached_local:
                done_local, _ = await asyncio.wait({local_task}, timeout=0.06)
                if local_task in done_local:
                    usage = local_task.result()
                    cached_local[active_path] = usage
                else:
                    usage = cached_local[active_path]
                    pending_local = local_task
            else:
                usage = await local_task
                cached_local[active_path] = usage

            inflight_global: asyncio.Task[GlobalUsage] | None = None
            try:
                if host is not None:
                    snapshot_fn = getattr(host, "session_usage_snapshot", None)
                    if callable(snapshot_fn):
                        session_id, session_title, model_name, live_usage = snapshot_fn()
                    else:
                        session_obj = getattr(host.client, "session", None)
                        session_id = getattr(session_obj, "id", None)
                        session_title = getattr(session_obj, "title", None) or ""
                        live_usage = getattr(host, "usage", None)
                        if live_usage is None:
                            live_usage = getattr(host.client, "usage", None)
                        active_model = getattr(host.client, "model", None)
                        model_name = getattr(active_model, "name", "") if active_model is not None else ""
                else:
                    session_id, session_title, model_name, live_usage = None, "", "", None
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
                elif arg in ("all", "global", "all-models", "workspaces", "ws"):
                    if arg in ("all", "global", "all-models"):
                        scope = "global"
                        tab = "All Models"
                    else:
                        tab = "Workspaces"
                    inflight_global = asyncio.create_task(load_page_global_cached(host, global_key))
                    inflight_global.add_done_callback(_consume_exception)
                    done_global, _ = await asyncio.wait({inflight_global}, timeout=0.06)
                    if inflight_global in done_global:
                        preloaded_global = inflight_global.result()
                        inflight_global = None
                    else:
                        preloaded_global = cached_global.get(global_key)
                else:
                    if pending_local is not None:
                        pending_local.cancel()
                    return CommandResult(
                        message="Usage: /usage [session|models|sessions|calendar|all|workspaces|today|7d|30d]"
                    )
            except BaseException:
                if pending_local is not None:
                    pending_local.cancel()
                if inflight_global is not None:
                    inflight_global.cancel()
                raise

            # If preloaded_global is None, UsagePage's own loader consumes inflight_global on mount.
            # If preloaded_global came from cache while inflight_global is still running, attach a
            # background refresh task so the open page upgrades seamlessly when fresh data lands.
            page_global_task = inflight_global if preloaded_global is None else None
            refresh_global_task = inflight_global if preloaded_global is not None else None

            async def _load_global_for_page() -> GlobalUsage:
                nonlocal page_global_task
                if page_global_task is not None:
                    task, page_global_task = page_global_task, None
                    return await task
                return await load_page_global_cached(host, global_key)

            initial_quotas, quotas_fresh = read_cached_quotas(store=config.store)

            async def _load_quotas_for_page() -> tuple[HarnessQuota, ...]:
                return await refresh_external_quotas(active_path, store=config.store)

            page = UsagePage(
                usage,
                workspace=labels.compact_path(active_path, limit=None),
                workspace_path=str(active_path),
                session_ledger=current_session_usage,
                session_label=session_label,
                global_ledger=preloaded_global,
                load_global=_load_global_for_page,
                quotas=initial_quotas,
                load_quotas=None if quotas_fresh else _load_quotas_for_page,
                scope=scope,
                window=window,
                tab=tab,
            )
            bg_tasks: list[asyncio.Task[object]] = []
            if page_global_task is not None:
                bg_tasks.append(page_global_task)
            if pending_local is not None:

                async def _apply_local() -> None:
                    try:
                        fresh = await pending_local
                    except asyncio.CancelledError:
                        return
                    except Exception:  # noqa: BLE001
                        return
                    cached_local[active_path] = fresh
                    fresh_session = (
                        session_usage_for(
                            fresh,
                            session_id,
                            fallback_usage=live_usage,
                            model_name=model_name,
                            title=session_title,
                        )
                        if session_id
                        else None
                    )
                    page.set_ledger(fresh, session_ledger=fresh_session)

                bg_tasks.append(asyncio.create_task(_apply_local()))
                bg_tasks.append(pending_local)
            if refresh_global_task is not None:

                async def _apply_global() -> None:
                    try:
                        fresh_global = await refresh_global_task
                    except asyncio.CancelledError:
                        return
                    except Exception:  # noqa: BLE001
                        return
                    page.set_global_ledger(fresh_global)

                bg_tasks.append(asyncio.create_task(_apply_global()))
                bg_tasks.append(refresh_global_task)
            if bg_tasks:
                page.attach_bg_tasks(*bg_tasks)
            return CommandResult(widget=page)

        tui.register_command(
            "usage",
            "token use by model, session and day: /usage opens a panel, or /usage [session|global]",
            show,
            when_busy="now",
        )

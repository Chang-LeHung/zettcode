"""Terminal-side plugin ``bots-ui``: registers ``BotTasksPanel``, TUI ``/bot`` command, and left-sidebar ``BOTS`` wiring."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from zettcode.plugin_api import HOST_LINK, HostLink, PluginContext, TuiPlugin, bottom_panel
from zettcode.plugin_api.commands import CommandContext, CommandHost, CommandResult, Subcommand
from zettcode.sdk.bot_runner import BotCoordinator, TaskCancelWorktreeError
from zettcode.sdk.bots import BotRecord
from zettcode.sdk.errors import ZettCodeError
from zettcode.session_mode import MODE_GENERAL

from .editor import BotEditorDraft, BotEditorPage
from .panel import BotTasksPanel
from .plugin import (
    BOT_TASK_SUBCOMMANDS,
    bot_subcommand_mode_error,
    parse_bot_command_args,
    parse_dispatch_args,
    render_bots_markdown,
    render_tasks_markdown,
)
from .presenters import BotToolsPresenter
from .roles import BUILTIN_BOT_ROLES
from .runtime import get_bot_coordinator

logger = logging.getLogger("zettcode.bots.tui")

__all__ = ["BotsTuiPlugin"]

_SUBCOMMANDS = (
    Subcommand("list", "list registered Bots and their live task counts"),
    Subcommand("new", "create a new Bot and open its orchestrator session", needs_more=False),
    Subcommand("edit", "edit an existing Bot's role, permission, or concurrency"),
    Subcommand("open", "switch to a Bot's persistent orchestrator session", needs_more=True),
    *BOT_TASK_SUBCOMMANDS,
    Subcommand("delete", "stop running tasks and delete a Bot: /bot delete <bot_id>", needs_more=True),
)


def _host_store_root(host: Any, workspace: Path) -> Path | None:
    client = getattr(host, "client", None)
    if client is None or client.workspace.resolve() != workspace.resolve():
        # Let the coordinator resolve the target workspace's own configuration.
        return None
    persistence = getattr(getattr(getattr(client, "_agent", None), "runtime", None), "persistence", None)
    root = getattr(persistence, "root", None)
    return root if isinstance(root, Path) else None


def _bot_entries(coordinator: BotCoordinator) -> list[tuple[str, str, Path, str, str | None, int, int, bool]]:
    entries = []
    for bot in coordinator.list_bots(include_deleting=True):
        counts = coordinator.counts(bot.bot_id)
        display_name = f"{bot.name} (deleting)" if bot.deleting else bot.name
        entries.append(
            (
                bot.bot_id,
                display_name,
                bot.workspace,
                bot.role,
                bot.session_id,
                counts.running,
                counts.pending,
                bot.pinned,
            )
        )
    return entries


async def _sync_host_bots(host: Any, coordinator: BotCoordinator) -> None:
    sync = getattr(host, "sync_bot_entries", None)
    if sync is not None:
        sync(await asyncio.to_thread(_bot_entries, coordinator))


def _active_bot_id(host: CommandHost | None) -> str | None:
    if host is None:
        return None
    session = getattr(host.client, "session", None)
    return getattr(session, "bot_id", None)


def _host_notifier(deliver: Callable[[str, str], bool]) -> Callable[[BotRecord, str], Awaitable[None]]:
    """Return a wakeup notifier that hands text to one host's Bot conversation and fails when it is not ours."""

    async def _notify(bot: BotRecord, text: str) -> None:
        if not deliver(bot.bot_id, text):
            raise RuntimeError("the Bot session did not take the wakeup")

    return _notify


class BotsTuiPlugin(TuiPlugin):
    """Wires the right-hand ``BotTasksPanel``, interactive ``/bot`` management, and left sidebar ``BOTS`` actions."""

    name = "bots-ui"
    description = "Interactive Bot Tasks right sidebar, /bot command, and BOTS sidebar creation/editing"
    tips = ("/bot new creates an orchestrator Bot; Ctrl+X r toggles the right-hand Bot Tasks sidebar.",)

    def __init__(self, *, coordinator_provider: Callable[[], BotCoordinator] = get_bot_coordinator) -> None:
        self._coordinator_provider = coordinator_provider
        self._bg_tasks: set[asyncio.Task[object]] = set()
        self._host_buckets: dict[int, set[asyncio.Task[object]]] = {}
        self._panel: BotTasksPanel | None = None

    def _bucket_for(self, host: CommandHost | None) -> set[asyncio.Task[object]]:
        if host is None:
            return self._bg_tasks
        bucket = self._host_buckets.get(id(host))
        return bucket if bucket is not None else self._bg_tasks

    def _spawn_bg(self, coro: Any, *, bucket: set[asyncio.Task[object]] | None = None) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        target = bucket if bucket is not None else self._bg_tasks
        task = loop.create_task(coro)
        target.add(task)
        task.add_done_callback(target.discard)

    def activate(self, ctx: PluginContext) -> None:
        tui = ctx.tui
        if tui is None:
            return
        self._panel = BotTasksPanel(coordinator_provider=self._coordinator_provider)
        tui.register_right_panel(self._panel)
        tui.register_presenter(BotToolsPresenter())
        tui.register_command(
            "bot",
            "manage Bots: /bot [list|new|edit|open|delete]",
            self._handle_bot_command,
            when_busy="now",
            subcommands=_SUBCOMMANDS,
        )
        # Bot-session-only slash commands registered via the mode-scoped Bot command extension point.
        tui.register_bot_command(
            "tasks",
            "show Running / Pending / Completed / Failed / Cancelled tasks for this Bot",
            self._handle_bot_tasks_shortcut,
            when_busy="now",
        )
        tui.register_bot_command(
            "dispatch",
            "dispatch a worktree task from this Bot: /dispatch <title> :: <prompt>",
            self._handle_bot_dispatch_shortcut,
            when_busy="now",
        )
        tui.register_bot_command(
            "cancel",
            "cancel a running or pending task for this Bot: /cancel <task_id>",
            self._handle_bot_cancel_shortcut,
            when_busy="now",
        )

        link = ctx.find(HOST_LINK, HostLink)
        if link is not None:
            link.on_attach(self._attach_shell)

    def _attach_shell(self, host: CommandHost) -> None:
        coordinator = self._coordinator_provider()
        host_key = id(host)
        host_tasks: set[asyncio.Task[object]] = set()
        self._host_buckets[host_key] = host_tasks

        # Prime the in-memory worker map before this host starts accepting mail, so a reply from a worker that was
        # already running before a restart is intercepted as worker traffic instead of entering the Bot's relay queue.
        prime_task: asyncio.Task[object] | None = None

        async def _prime_worker_cache() -> None:
            with contextlib.suppress(OSError, ZettCodeError):
                await asyncio.to_thread(coordinator.prime_worker_cache)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # The shell is built off the loop (the CLI builds it in a worker thread): prime that thread now rather
            # than closing a coroutine, so the cache is ready before the first connection can accept mail.
            with contextlib.suppress(OSError, ZettCodeError):
                coordinator.prime_worker_cache()
        else:
            prime_task = asyncio.get_running_loop().create_task(_prime_worker_cache())
            host_tasks.add(prime_task)
            prime_task.add_done_callback(host_tasks.discard)
        # Only a host that holds the Bot conversation in this process can dispatch its tasks or wake it up; a
        # secondary session is hosted by its workspace's server process, which binds its own hooks.
        client_hook: Callable[[str], Any] | None = getattr(host, "bot_session_client", None)
        wakeup_hook: Callable[[str, str], bool] | None = getattr(host, "deliver_bot_wakeup", None)
        host_binds = client_hook is not None and wakeup_hook is not None
        if client_hook is not None and wakeup_hook is not None:
            coordinator.bind_host(
                bot_client=lambda bot: client_hook(bot.bot_id),
                notify_bot=_host_notifier(wakeup_hook),
            )
        add_cleanup = getattr(host, "add_workbench_cleanup", None)
        add_async_cleanup = getattr(host, "add_workbench_async_cleanup", None)
        add_startup = getattr(host, "add_workbench_startup", None)
        refresh_requested = False
        refreshing = False

        async def _refresh_bots() -> None:
            nonlocal refreshing, refresh_requested
            try:
                while refresh_requested and host_key in self._host_buckets:
                    refresh_requested = False
                    await _sync_host_bots(host, coordinator)
            except (OSError, ZettCodeError) as error:
                logger.warning("bots_ui.refresh_bots_failed", extra={"reason": str(error)})
            finally:
                refreshing = False

        def _request_refresh(_bot_id: str = "") -> None:
            nonlocal refreshing, refresh_requested
            if host_key not in self._host_buckets:
                return
            refresh_requested = True
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            if not refreshing:
                refreshing = True
                self._spawn_bg(_refresh_bots(), bucket=host_tasks)

        unsub = coordinator.subscribe(_request_refresh)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if add_startup is not None:
                add_startup(_request_refresh)
        else:
            _request_refresh()
        if add_cleanup is not None:
            add_cleanup(unsub)

            def _detach() -> None:
                self._host_buckets.pop(host_key, None)
                if host_binds:
                    coordinator.bind_host()
                if add_async_cleanup is None:
                    for task in tuple(host_tasks):
                        task.cancel()

            add_cleanup(_detach)

        if add_async_cleanup is not None:

            async def _async_teardown() -> None:
                self._host_buckets.pop(host_key, None)
                if host_tasks:
                    _, pending = await asyncio.wait(tuple(host_tasks), timeout=5.0)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)

            add_async_cleanup(_async_teardown)

        set_new = getattr(host, "set_on_new_bot", None)
        if set_new is not None:
            set_new(lambda: self._open_editor_modal(host, existing=None))

        set_edit = getattr(host, "set_on_edit_bot", None)
        if set_edit is not None:
            set_edit(lambda bot_id: self._open_edit_bot_modal(host, bot_id))
        if self._panel is not None:
            self._panel.set_on_edit_bot(lambda bot_id: self._open_edit_bot_modal(host, bot_id))
            self._panel.set_store_root_provider(lambda workspace: _host_store_root(host, workspace))
            # Switching to a Bot session through the ordinary session list mounts the panel without opening the
            # Bot; that is the moment to reconcile its ledger and start whatever waited for a host. Defer through
            # the startup hook when the shell is still constructing so messaging is live before the reconcile runs.

            def _resume_on_mount(bot_id: str) -> None:
                if add_startup is not None:
                    add_startup(lambda: self._resume_bot(bot_id, bucket=host_tasks))
                else:
                    self._resume_bot(bot_id, bucket=host_tasks)

            self._panel.set_on_mount(_resume_on_mount)

        set_delete = getattr(host, "set_on_delete_bot", None)
        if set_delete is not None:
            set_delete(lambda bot_id: self._confirm_delete_bot(host, bot_id, tasks_bucket=host_tasks))

        set_activate = getattr(host, "set_on_activate_bot", None)
        if set_activate is not None:
            set_activate(lambda bot_id: self._schedule_open_bot(host, bot_id, tasks_bucket=host_tasks))

        set_bound = getattr(host, "set_on_bot_session_bound", None)
        if set_bound is not None:

            def _on_bound(bot_id: str, session_id: str) -> None:
                if not session_id or session_id.startswith("draft:"):
                    return

                async def _bind() -> None:
                    with contextlib.suppress(ZettCodeError, OSError):
                        await asyncio.to_thread(coordinator.update_bot, bot_id, session_id=session_id)
                        await coordinator.reconcile(bot_id)
                        await coordinator.deliver_pending_wakeups(bot_id)

                self._spawn_bg(_bind(), bucket=host_tasks)

            set_bound(_on_bound)

        set_sess_deleted = getattr(host, "set_on_session_deleted", None)
        if set_sess_deleted is not None:

            def _on_session_deleted(session_id: str, workspace: Path) -> None:
                async def _unbind() -> None:
                    with contextlib.suppress(ZettCodeError, OSError):
                        await asyncio.to_thread(coordinator.unbind_session, workspace, session_id)

                self._spawn_bg(_unbind(), bucket=host_tasks)

            set_sess_deleted(_on_session_deleted)

        set_pin = getattr(host, "set_on_toggle_pin_bot", None)
        if set_pin is not None:

            def _on_pin(bot_id: str, pinned: bool) -> None:
                async def _pin() -> None:
                    with contextlib.suppress(ZettCodeError, OSError):
                        await asyncio.to_thread(coordinator.update_bot, bot_id, pinned=pinned)

                self._spawn_bg(_pin(), bucket=host_tasks)

            set_pin(_on_pin)

        add_interceptor = getattr(host, "add_relay_interceptor", None)
        if add_interceptor is not None:
            unsub_relay = add_interceptor(lambda sid, txt: self._intercept_worker_message(sid, txt, bucket=host_tasks))
            if add_cleanup is not None:
                add_cleanup(unsub_relay)

        # Schedule startup reconciliation after messaging starts for every hosted Bot that has work waiting:
        # queued or running tasks, buffered wakeups, a finished task whose result file is still on disk, or a
        # worker left to stop. The live listener repeats it when the broker connection comes up or reconnects.
        def _launch_startup_reconcile() -> None:
            if host_key not in self._host_buckets:
                return

            async def _startup_reconcile() -> None:
                try:
                    if prime_task is not None:
                        await asyncio.gather(prime_task, return_exceptions=True)
                    for bot in await asyncio.to_thread(coordinator.list_bots):
                        if not coordinator.hosted(bot):
                            continue
                        if await asyncio.to_thread(coordinator.needs_reconcile, bot.bot_id):
                            await coordinator.reconcile(bot.bot_id)
                        await coordinator.deliver_pending_wakeups(bot.bot_id)
                except Exception as error:  # noqa: BLE001
                    logger.warning("bots_ui.startup_reconcile_failed", extra={"reason": str(error)})

            self._spawn_bg(_startup_reconcile(), bucket=host_tasks)

        if add_startup is not None:
            add_startup(_launch_startup_reconcile)
        else:
            _launch_startup_reconcile()
        if host_binds:
            add_live = getattr(host, "add_messaging_live_listener", None)
            if add_live is not None:
                unsub_live = add_live(_launch_startup_reconcile)
                if add_cleanup is not None:
                    add_cleanup(unsub_live)

    def _intercept_worker_message(
        self,
        sender_id: str,
        text: str,
        *,
        bucket: set[asyncio.Task[object]] | None = None,
    ) -> bool:
        """Consume raw worktree daemon replies in O(1) before they enter the Bot's normal relay queue."""
        coordinator = self._coordinator_provider()
        if not coordinator.is_known_active_worker(sender_id):
            return False

        async def _run() -> None:
            try:
                await coordinator.handle_worker_message(sender_id, text)
            except Exception as error:  # noqa: BLE001
                logger.warning("bots_ui.worker_message_failed", extra={"sender_id": sender_id, "reason": str(error)})

        self._spawn_bg(_run(), bucket=bucket)
        return True

    def _resume_bot(self, bot_id: str, *, bucket: set[asyncio.Task[object]] | None = None) -> None:
        """Reconcile a Bot's ledger against its workers' results, start what waited, and deliver what waited for this host."""
        coordinator = self._coordinator_provider()

        async def _run() -> None:
            try:
                await coordinator.reconcile(bot_id)
                await coordinator.deliver_pending_wakeups(bot_id)
            except Exception as error:  # noqa: BLE001 - a resumed Bot must not take the shell down
                logger.warning("bots_ui.resume_bot_failed", extra={"bot_id": bot_id, "reason": str(error)})

        self._spawn_bg(_run(), bucket=bucket)

    def _schedule_open_bot(
        self,
        host: CommandHost,
        bot_id: str,
        *,
        tasks_bucket: set[asyncio.Task[object]] | None = None,
    ) -> None:
        async def _run() -> None:
            try:
                await self._activate_bot(host, bot_id)
            except Exception as error:  # noqa: BLE001 - surface open failures to the user cleanly
                flash = getattr(host, "flash", None)
                if flash is not None:
                    flash(f"Could not open Bot '{bot_id}': {error}", level="error")
                else:
                    logger.warning("bots_ui.open_bot_failed", extra={"bot_id": bot_id, "reason": str(error)})

        self._spawn_bg(_run(), bucket=tasks_bucket if tasks_bucket is not None else self._bucket_for(host))

    async def _activate_bot(self, host: CommandHost, bot_id: str) -> tuple[BotRecord, bool]:
        coordinator = self._coordinator_provider()
        bot = await asyncio.to_thread(coordinator.get_bot, bot_id)
        opener = getattr(host, "open_bot_session", None)
        if opener is None:
            return bot, False
        sid = await opener(bot.bot_id, workspace=bot.workspace, name=bot.name, session_id=bot.session_id)
        if sid and sid != bot.session_id and not sid.startswith("draft:"):
            bot = await asyncio.to_thread(coordinator.update_bot, bot.bot_id, session_id=sid)
        await _sync_host_bots(host, coordinator)
        self._resume_bot(bot.bot_id, bucket=self._bucket_for(host))
        return bot, True

    def _build_editor_widget(self, host: CommandHost, *, existing: BotRecord | None) -> BotEditorPage:
        coordinator = self._coordinator_provider()
        roles = getattr(host.client, "bot_roles", None) or BUILTIN_BOT_ROLES
        page_holder: list[BotEditorPage] = []
        app = getattr(host, "app", None)
        submit_pending = False

        def _close_submitted_page(screen: object) -> None:
            if app is None or app.screens.top is screen:
                host.close_page()

        async def _submit(draft: BotEditorDraft, screen: object) -> None:
            nonlocal submit_pending
            try:
                if existing is None:
                    created = await asyncio.to_thread(
                        coordinator.create_bot,
                        draft.name,
                        draft.workspace,
                        role=draft.role,
                        worker_permission=draft.worker_permission,
                        max_concurrency=draft.max_concurrency,
                        custom_prompt=draft.custom_prompt,
                    )
                    _close_submitted_page(screen)
                    self._schedule_open_bot(host, created.bot_id)
                else:
                    await asyncio.to_thread(
                        coordinator.update_bot,
                        existing.bot_id,
                        name=draft.name,
                        workspace=draft.workspace,
                        role=draft.role,
                        worker_permission=draft.worker_permission,
                        max_concurrency=draft.max_concurrency,
                        custom_prompt=draft.custom_prompt,
                        store_root=_host_store_root(host, existing.workspace),
                    )
                    _close_submitted_page(screen)
            except (ZettCodeError, OSError, ValueError) as error:
                page_holder[0].set_error(str(error))
            finally:
                submit_pending = False

        def _on_submit(draft: BotEditorDraft) -> None:
            nonlocal submit_pending
            if not submit_pending:
                submit_pending = True
                screen = app.screens.top if app is not None else None
                self._spawn_bg(_submit(draft, screen), bucket=self._bucket_for(host))

        page = BotEditorPage(
            default_workspace=host.client.workspace,
            roles=roles,
            existing=existing,
            on_submit=_on_submit,
            on_cancel=host.close_page,
        )
        page_holder.append(page)
        return page

    def _open_editor_modal(self, host: CommandHost, *, existing: BotRecord | None) -> None:
        from zettcode.tui import Screen

        app = getattr(host, "app", None)
        if app is None:
            return
        editor = self._build_editor_widget(host, existing=existing)
        app.push_screen(Screen(bottom_panel(editor, rows=16), name="page", modal=True))
        app.invalidate()

    def _open_edit_bot_modal(self, host: CommandHost, bot_id: str) -> None:
        coordinator = self._coordinator_provider()

        async def _open() -> None:
            bot = await asyncio.to_thread(coordinator.registry.find, bot_id)
            if bot is None:
                await _sync_host_bots(host, coordinator)
                flash = getattr(host, "flash", None)
                if flash is not None:
                    flash(f"Bot '{bot_id}' no longer exists", level="info")
                return
            self._open_editor_modal(host, existing=bot)

        self._spawn_bg(_open(), bucket=self._bucket_for(host))

    def _confirm_delete_bot(
        self,
        host: CommandHost,
        bot_id: str,
        *,
        tasks_bucket: set[asyncio.Task[object]] | None = None,
    ) -> None:
        self._spawn_bg(self._load_delete_dialog(host, bot_id, tasks_bucket=tasks_bucket), bucket=tasks_bucket)

    async def _load_delete_dialog(
        self,
        host: CommandHost,
        bot_id: str,
        *,
        tasks_bucket: set[asyncio.Task[object]] | None,
    ) -> None:
        from zettcode.tui import ConfirmAction, ConfirmDialog, Screen, centered

        coordinator = self._coordinator_provider()
        bot = await asyncio.to_thread(coordinator.registry.find, bot_id, include_deleting=True)
        if bot is None:
            await _sync_host_bots(host, coordinator)
            return
        is_busy = getattr(host, "is_bot_session_busy", None)
        if callable(is_busy) and is_busy(bot_id):
            flash = getattr(host, "flash", None)
            if flash is not None:
                flash(f"Wait for Bot '{bot.name}' to finish its active turn before deleting", level="info")
            return
        app = getattr(host, "app", None)
        if app is None:
            return
        tasks = await asyncio.to_thread(coordinator.tasks.list_tasks, bot_id)
        has_worktrees = any(t.worktree_path is not None for t in tasks)
        running = sum(task.status == "running" for task in tasks)
        pending = sum(task.status == "pending" for task in tasks)
        active_parts: list[str] = []
        if running:
            active_parts.append(f"{running} running")
        if pending:
            active_parts.append(f"{pending} pending")
        if active_parts:
            prompt = f"Delete Bot '{bot.name}', its session,\nand cancel {' and '.join(active_parts)} task(s)?"
        else:
            prompt = f"Delete Bot '{bot.name}', its session,\nand its task history?"

        def _do_delete(*, cleanup_worktrees: bool) -> None:
            host.close_page()
            self._spawn_bg(
                self._run_delete_bot(host, bot_id, cleanup_worktrees=cleanup_worktrees),
                bucket=tasks_bucket,
            )

        actions = [ConfirmAction("Delete Bot", lambda: _do_delete(cleanup_worktrees=False), tone="danger")]
        if has_worktrees:
            actions.append(
                ConfirmAction("Delete + worktrees", lambda: _do_delete(cleanup_worktrees=True), tone="danger")
            )
        actions.append(ConfirmAction("Cancel", host.close_page))

        dialog = ConfirmDialog(
            prompt,
            title="Delete Bot",
            tone="danger",
            actions=actions,
            on_cancel=host.close_page,
        )
        app.push_screen(Screen(centered(dialog, scrim=True), name="page", modal=True))
        app.invalidate()

    async def _run_delete_bot(self, host: CommandHost, bot_id: str, *, cleanup_worktrees: bool = False) -> None:
        coordinator = self._coordinator_provider()
        is_busy = getattr(host, "is_bot_session_busy", None)
        if callable(is_busy) and is_busy(bot_id):
            flash = getattr(host, "flash", None)
            if flash is not None:
                flash(f"Wait for Bot '{bot_id}' to finish its active turn before deleting", level="info")
            return
        try:
            deleted = await coordinator.delete_bot(bot_id, cleanup_worktrees=cleanup_worktrees)
        except (ZettCodeError, OSError) as error:
            await _sync_host_bots(host, coordinator)
            flash = getattr(host, "flash", None)
            if flash is not None:
                flash(f"Could not delete Bot '{bot_id}': {error}", level="error")
            else:
                logger.warning("bots_ui.delete_bot_failed", extra={"bot_id": bot_id, "reason": str(error)})
            return
        leave_error: str | None = None
        leave = getattr(host, "leave_deleted_bot_session", None)
        if callable(leave):
            try:
                result = await leave(bot_id, session_id=deleted.session_id, workspace=deleted.workspace)
                if isinstance(result, str) and result.strip():
                    leave_error = result.strip()
            except Exception as error:  # noqa: BLE001
                leave_error = str(error)
        await _sync_host_bots(host, coordinator)
        flash = getattr(host, "flash", None)
        if flash is not None:
            if leave_error:
                flash(f"Deleted Bot '{deleted.name}', but could not remove its session: {leave_error}", level="error")
            else:
                flash(f"Deleted Bot '{deleted.name}'", level="info")

    async def _handle_bot_command(self, context: CommandContext) -> CommandResult:
        coordinator = self._coordinator_provider()
        host = context.host
        workspace = host.client.workspace if host is not None else Path.cwd()

        try:
            sub, pos, opts = parse_bot_command_args(context.argument)
            mode = getattr(getattr(host.client, "session", None), "mode", MODE_GENERAL) if host else MODE_GENERAL
            if mode_error := bot_subcommand_mode_error(sub, mode):
                return CommandResult(notification=mode_error)
            if sub in ("list", "ls"):
                if host is not None:
                    await _sync_host_bots(host, coordinator)
                return CommandResult(message=await asyncio.to_thread(render_bots_markdown, coordinator))

            if sub == "new":
                name = opts.get("name") or " ".join(pos).strip()
                if not name:
                    if host is None:
                        return CommandResult(
                            notification="Usage: /bot new <name> [--role orchestrator] [--permission full] [--concurrency 5]"
                        )
                    editor = self._build_editor_widget(host, existing=None)
                    return CommandResult(widget=bottom_panel(editor, rows=16))
                ws = Path(opts["workspace"]).expanduser() if "workspace" in opts else workspace
                conc = int(opts["concurrency"]) if "concurrency" in opts else 5
                created = await asyncio.to_thread(
                    coordinator.create_bot,
                    name,
                    ws,
                    bot_id=opts.get("id") or opts.get("bot_id"),
                    role=opts.get("role", "orchestrator"),
                    worker_permission=opts.get("permission", "full"),
                    max_concurrency=conc,
                    custom_prompt=opts.get("prompt", ""),
                    base_branch=opts.get("base_branch"),
                )
                opened = False
                if host is not None:
                    created, opened = await self._activate_bot(host, created.bot_id)
                note = (
                    f"Created and opened Bot '{created.name}' ({created.bot_id})"
                    if opened
                    else f"Created Bot '{created.name}' ({created.bot_id})"
                )
                return CommandResult(
                    notification=note,
                    message=(
                        f"Created Bot **{created.name}** (`{created.bot_id}`) targeting `{created.workspace}` "
                        f"(role `{created.role}`, worker permission `{created.worker_permission}`, "
                        f"max concurrency `{created.max_concurrency}`)."
                    ),
                )

            if sub == "edit":
                bot_id = pos[0] if pos else (opts.get("bot_id") or _active_bot_id(host) or "")
                if not bot_id:
                    return CommandResult(
                        notification="Usage: /bot edit <bot_id> [--name ...] [--role ...] [--permission ...] [--concurrency ...]"
                    )
                existing = await asyncio.to_thread(coordinator.get_bot, bot_id)
                if not opts:
                    if host is None:
                        return CommandResult(notification="Pass options such as --role, --permission, or --concurrency")
                    editor = self._build_editor_widget(host, existing=existing)
                    return CommandResult(widget=bottom_panel(editor, rows=16))
                updates: dict[str, Any] = {}
                if "name" in opts:
                    updates["name"] = opts["name"]
                if "workspace" in opts:
                    updates["workspace"] = Path(opts["workspace"]).expanduser()
                if "role" in opts:
                    updates["role"] = opts["role"]
                if "permission" in opts:
                    updates["worker_permission"] = opts["permission"]
                if "concurrency" in opts:
                    updates["max_concurrency"] = int(opts["concurrency"])
                if "prompt" in opts:
                    updates["custom_prompt"] = opts["prompt"]
                if "base_branch" in opts:
                    updates["base_branch"] = opts["base_branch"]
                updated = await asyncio.to_thread(
                    coordinator.update_bot,
                    existing.bot_id,
                    store_root=_host_store_root(host, existing.workspace),
                    **updates,
                )
                if host is not None:
                    await _sync_host_bots(host, coordinator)
                return CommandResult(
                    notification=f"Updated Bot '{updated.name}' ({updated.bot_id})",
                )

            if sub == "open":
                bot_id = pos[0] if pos else opts.get("bot_id", "")
                if not bot_id:
                    return CommandResult(notification="Usage: /bot open <bot_id>")
                if host is None:
                    return CommandResult(notification="Cannot open a Bot session without a terminal host")
                bot, opened = await self._activate_bot(host, bot_id)
                if not opened:
                    return CommandResult(notification=f"Current host cannot switch to Bot '{bot.name}' ({bot.bot_id})")
                return CommandResult(notification=f"Switched to Bot '{bot.name}' ({bot.bot_id})")

            if sub == "tasks":
                bot_id = pos[0] if pos else (opts.get("bot_id") or _active_bot_id(host) or "")
                if not bot_id:
                    return CommandResult(notification="Usage: /bot tasks <bot_id>")
                return CommandResult(message=await asyncio.to_thread(render_tasks_markdown, coordinator, bot_id))

            if sub == "dispatch":
                bot_id = opts.get("bot_id") or _active_bot_id(host) or ""
                if not bot_id:
                    return CommandResult(notification="Switch to a Bot session or pass --bot-id <id>")
                title, prompt = parse_dispatch_args(pos)
                if not title or not prompt:
                    return CommandResult(notification="Usage: /bot dispatch [--bot-id <id>] <title> :: <prompt>")
                task = await coordinator.submit_task(
                    bot_id,
                    title,
                    prompt,
                    branch=opts.get("branch"),
                    base_ref=opts.get("base_branch") or opts.get("base_ref"),
                    permission=opts.get("permission"),
                )
                if host is not None:
                    await _sync_host_bots(host, coordinator)
                return CommandResult(
                    notification=f"Dispatched {task.task_id} [{task.status}]: {task.title}",
                )

            if sub == "cancel":
                active_id = _active_bot_id(host)
                if len(pos) >= 2:
                    bot_id, task_id = pos[0], pos[1]
                elif len(pos) == 1 and active_id:
                    bot_id, task_id = active_id, pos[0]
                else:
                    return CommandResult(notification="Usage: /bot cancel [bot_id] <task_id>")
                try:
                    task = await coordinator.cancel_task(bot_id, task_id)
                except TaskCancelWorktreeError as error:
                    if host is not None:
                        await _sync_host_bots(host, coordinator)
                    return CommandResult(
                        notification=(
                            f"Cancelled task {error.task.task_id}: {error.task.title} "
                            f"(warning: worktree cleanup failed: {error.worktree_error})"
                        )
                    )
                if host is not None:
                    await _sync_host_bots(host, coordinator)
                if task.status == "cancelled":
                    return CommandResult(notification=f"Cancelled task {task.task_id}: {task.title}")
                if task.is_terminal:
                    return CommandResult(
                        notification=f"Task {task.task_id} already finished ({task.status}): {task.title}"
                    )
                return CommandResult(
                    notification=f"Task {task.task_id} could not be cancelled (status: {task.status}): {task.title}"
                )

            if sub == "delete":
                bot_id = pos[0] if pos else (opts.get("bot_id") or _active_bot_id(host) or "")
                if not bot_id:
                    return CommandResult(notification="Usage: /bot delete <bot_id> [--cleanup-worktrees true]")
                if host is not None:
                    is_busy = getattr(host, "is_bot_session_busy", None)
                    if callable(is_busy) and is_busy(bot_id):
                        return CommandResult(
                            notification=f"Wait for Bot '{bot_id}' to finish its active turn before deleting"
                        )
                cleanup = opts.get("cleanup_worktrees", "").lower() in ("1", "true", "yes")
                deleted = await coordinator.delete_bot(bot_id, cleanup_worktrees=cleanup)
                leave_error: str | None = None
                if host is not None:
                    leave = getattr(host, "leave_deleted_bot_session", None)
                    if callable(leave):
                        try:
                            result = await leave(bot_id, session_id=deleted.session_id, workspace=deleted.workspace)
                            if isinstance(result, str) and result.strip():
                                leave_error = result.strip()
                        except Exception as error:  # noqa: BLE001
                            leave_error = str(error)
                    await _sync_host_bots(host, coordinator)
                if leave_error:
                    return CommandResult(
                        notification=(
                            f"Deleted Bot '{deleted.name}' ({deleted.bot_id}), "
                            f"but could not remove its session: {leave_error}"
                        )
                    )
                return CommandResult(notification=f"Deleted Bot '{deleted.name}' ({deleted.bot_id})")

            return CommandResult(
                notification="Usage: /bot [list | new | edit | open | tasks | dispatch | cancel | delete]"
            )
        except (ZettCodeError, OSError, ValueError) as error:
            return CommandResult(notification=str(error))

    async def _handle_bot_tasks_shortcut(self, context: CommandContext) -> CommandResult:
        arg = f"tasks {context.argument}".strip()
        return await self._handle_bot_command(CommandContext(argument=arg, ui=context.ui, host=context.host))

    async def _handle_bot_dispatch_shortcut(self, context: CommandContext) -> CommandResult:
        arg = f"dispatch {context.argument}".strip()
        return await self._handle_bot_command(CommandContext(argument=arg, ui=context.ui, host=context.host))

    async def _handle_bot_cancel_shortcut(self, context: CommandContext) -> CommandResult:
        arg = f"cancel {context.argument}".strip()
        return await self._handle_bot_command(CommandContext(argument=arg, ui=context.ui, host=context.host))

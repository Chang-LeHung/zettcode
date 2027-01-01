"""Terminal-side plugin ``bots-ui``: registers ``BotTasksPanel``, TUI ``/bot`` command, and left-sidebar ``BOTS`` wiring."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from zettcode.plugin_api import (
    HOST_LINK,
    HostLink,
    PluginContext,
    SidebarSectionContext,
    SidebarSectionItem,
    SidebarSectionProvider,
    TuiPlugin,
    bottom_panel,
    require_tui,
)
from zettcode.plugin_api.commands import CommandContext, CommandHost, CommandResult, Subcommand
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bots import DEFAULT_BOT_HARNESS, BotRecord
from zettcode.sdk.errors import ZettCodeError
from zettcode.session_mode import MODE_GENERAL

from .panel import BotTasksPanel
from .plugin import (
    BOT_TASK_SUBCOMMANDS,
    bot_subcommand_mode_error,
    parse_bot_command_args,
    parse_dispatch_args,
    render_bots_markdown,
    render_connections_markdown,
    render_tasks_markdown,
)
from .presenters import BotToolsPresenter
from .roles import BUILTIN_BOT_ROLES
from .runtime import get_bot_coordinator

if TYPE_CHECKING:
    from zettcode.im.bindings import BindingsStore

    from .connections_page import BotConnectionsPage
    from .editor import BotEditorDraft, BotEditorPage

logger = logging.getLogger("zettcode.bots.tui")

__all__ = ["BotsSidebarSectionProvider", "BotsTuiPlugin"]

_SUBCOMMANDS = (
    Subcommand("list", "list registered Bots and their task summaries"),
    Subcommand("new", "create a new Bot and open its orchestrator session", needs_more=False),
    Subcommand("edit", "edit an existing Bot's role, harness, permission, or advisory concurrency"),
    Subcommand("open", "switch to a Bot's persistent orchestrator session", needs_more=True),
    *BOT_TASK_SUBCOMMANDS,
    Subcommand("delete", "stop workers and delete a Bot: /bot delete <bot_id>", needs_more=True),
)


def _host_store_root(host: CommandHost | None, workspace: Path) -> Path | None:
    if host is None or host.client.workspace.resolve() != workspace.resolve():
        # Let the coordinator resolve the target workspace's own configuration.
        return None
    return host.session_store_root


def _bot_entries(coordinator: BotCoordinator) -> list[tuple[str, str, Path, str, str | None, int, int, bool]]:
    entries = []
    for bot in coordinator.list_bots(include_deleting=True):
        tasks = coordinator.tasks.list_tasks(bot.bot_id)
        running = sum(1 for task in tasks if task.status == "running")
        display_name = f"{bot.name} (deleting)" if bot.deleting else bot.name
        entries.append(
            (
                bot.bot_id,
                display_name,
                bot.workspace,
                bot.role,
                bot.session_id,
                running,
                0,
                bot.pinned,
            )
        )
    return entries


async def _sync_host_bots(host: CommandHost, coordinator: BotCoordinator) -> None:
    host.sync_bot_entries(await asyncio.to_thread(_bot_entries, coordinator))


def _active_bot_id(host: CommandHost | None) -> str | None:
    if host is None:
        return None
    return host.client.session.bot_id


class BotsSidebarSectionProvider(SidebarSectionProvider):
    """Left-sidebar ``BOTS`` section contributed by :class:`BotsTuiPlugin`."""

    id = "bots"
    title = "BOTS"
    priority = 10
    empty_action_label = "New bot"

    def __init__(
        self,
        *,
        coordinator_provider: Callable[[], BotCoordinator],
        on_activate: Callable[[CommandHost, str], None],
        on_new: Callable[[CommandHost], None],
        on_edit: Callable[[CommandHost, str], None],
        on_delete: Callable[[CommandHost, str], None],
        on_toggle_pin: Callable[[CommandHost, str], None],
    ) -> None:
        self._coordinator_provider = coordinator_provider
        self._on_activate_cb = on_activate
        self._on_new_cb = on_new
        self._on_edit_cb = on_edit
        self._on_delete_cb = on_delete
        self._on_toggle_pin_cb = on_toggle_pin

    @property
    def can_create(self) -> bool:
        return True

    @property
    def can_edit(self) -> bool:
        return True

    @property
    def can_delete(self) -> bool:
        return True

    @property
    def can_pin(self) -> bool:
        return True

    def items(self) -> Sequence[SidebarSectionItem]:
        coordinator = self._coordinator_provider()
        out: list[SidebarSectionItem] = []
        for bot in coordinator.list_bots(include_deleting=True):
            tasks = coordinator.tasks.list_tasks(bot.bot_id)
            running = sum(1 for task in tasks if task.status == "running")
            display_name = f"{bot.name} (deleting)" if bot.deleting else bot.name
            out.append(
                SidebarSectionItem(
                    id=bot.bot_id,
                    label=display_name,
                    badge=f"{running}" if running > 0 else "",
                    pinned=bot.pinned,
                    status="working" if running > 0 else "idle",
                    workspace=bot.workspace,
                )
            )
        return tuple(out)

    def on_activate(self, item_id: str, context: SidebarSectionContext) -> None:
        if context.host is not None:
            self._on_activate_cb(context.host, item_id)

    def on_new(self, context: SidebarSectionContext) -> None:
        if context.host is not None:
            self._on_new_cb(context.host)

    def on_edit(self, item_id: str, context: SidebarSectionContext) -> None:
        if context.host is not None:
            self._on_edit_cb(context.host, item_id)

    def on_delete(self, item_id: str, context: SidebarSectionContext) -> None:
        if context.host is not None:
            self._on_delete_cb(context.host, item_id)

    def on_toggle_pin(self, item_id: str, context: SidebarSectionContext) -> None:
        if context.host is not None:
            self._on_toggle_pin_cb(context.host, item_id)


class BotsTuiPlugin(TuiPlugin):
    """Wires the right-hand ``BotTasksPanel``, interactive ``/bot`` management, and left sidebar ``BOTS`` actions."""

    name = "bots-ui"
    description = "Interactive Bot Tasks right sidebar, /bot command, and BOTS sidebar creation/editing"
    tips = ("/bot new creates a Bot; /connect links external IM channels; Ctrl+X r toggles Bot Tasks.",)

    def __init__(
        self,
        *,
        coordinator_provider: Callable[[], BotCoordinator] = get_bot_coordinator,
        bindings_store_provider: Callable[[], BindingsStore] | None = None,
    ) -> None:
        self._coordinator_provider = coordinator_provider
        self._bindings_store_provider = bindings_store_provider
        self._bg_tasks: set[asyncio.Task[object]] = set()
        self._host_buckets: dict[int, set[asyncio.Task[object]]] = {}
        self._panel: BotTasksPanel | None = None

    def _get_bindings_store(self) -> BindingsStore:
        if self._bindings_store_provider is not None:
            return self._bindings_store_provider()
        from zettcode.im.bindings import BindingsStore

        return BindingsStore()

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
        if ctx.tui is None:
            return
        tui = require_tui(ctx)
        self._panel = BotTasksPanel(
            coordinator_provider=self._coordinator_provider,
            bindings_store_provider=self._get_bindings_store,
        )
        tui.register_right_panel(self._panel)
        tui.register_sidebar_section(
            BotsSidebarSectionProvider(
                coordinator_provider=self._coordinator_provider,
                on_activate=lambda host, bot_id: self._schedule_open_bot(host, bot_id),
                on_new=lambda host: self._open_editor_modal(host, existing=None),
                on_edit=lambda host, bot_id: self._open_edit_bot_modal(host, bot_id),
                on_delete=lambda host, bot_id: self._confirm_delete_bot(host, bot_id),
                on_toggle_pin=lambda host, bot_id: self._toggle_pin_bot(host, bot_id),
            )
        )
        tui.register_presenter(BotToolsPresenter())
        tui.register_command(
            "bot",
            "manage Bots: /bot [list|new|edit|open|delete]",
            self._handle_bot_command,
            when_busy="now",
            subcommands=_SUBCOMMANDS,
            external_visible=True,
        )
        # Bot-session-only slash commands registered via the mode-scoped Bot command extension point.
        tui.register_bot_command(
            "tasks",
            "show Running / Completed / Failed / Cancelled tasks for this Bot",
            self._handle_bot_tasks_shortcut,
            when_busy="now",
        )
        tui.register_command(
            "connect",
            "bind WeChat, WeCom, Feishu, DingTalk, Telegram, Slack, or Discord to this session or Bot: /connect [status | pair <code>]",
            self._handle_bot_connect_shortcut,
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
            "stop a task's worker and mark it cancelled for this Bot: /cancel <task_id>",
            self._handle_bot_cancel_shortcut,
            when_busy="now",
        )

        link = ctx.find(HOST_LINK, HostLink)
        if link is not None:
            link.on_attach(self._attach_shell)

    def _toggle_pin_bot(self, host: CommandHost, bot_id: str) -> None:
        coordinator = self._coordinator_provider()

        async def _pin() -> None:
            with contextlib.suppress(ZettCodeError, OSError):
                bot = await asyncio.to_thread(coordinator.registry.find, bot_id)
                if bot is not None:
                    await asyncio.to_thread(coordinator.update_bot, bot_id, pinned=not bot.pinned)
                    await _sync_host_bots(host, coordinator)

        self._spawn_bg(_pin(), bucket=self._bucket_for(host))

    def _attach_shell(self, host: CommandHost) -> None:
        coordinator = self._coordinator_provider()
        host_key = id(host)
        host_tasks: set[asyncio.Task[object]] = set()
        self._host_buckets[host_key] = host_tasks

        # Only a host that holds the Bot conversation in this process can dispatch its tasks; a secondary session is
        # hosted by its workspace's server process, which binds its own hooks.
        host_binds = not host.is_remote
        if host_binds:
            coordinator.bind_host(bot_client=lambda bot: host.bot_session_client(bot.bot_id))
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
        unsub_title = coordinator.subscribe_title(lambda _bot_id, sid, title: host.notify_session_title(sid, title))
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            host.add_workbench_startup(_request_refresh)
        else:
            _request_refresh()

        host.add_workbench_cleanup(unsub)
        host.add_workbench_cleanup(unsub_title)

        def _detach() -> None:
            self._host_buckets.pop(host_key, None)
            if host_binds:
                coordinator.bind_host()

        host.add_workbench_cleanup(_detach)

        async def _async_teardown() -> None:
            self._host_buckets.pop(host_key, None)
            if host_binds:
                coordinator.bind_host()
            if host_tasks:
                _, pending = await asyncio.wait(tuple(host_tasks), timeout=0.25)
                for task in pending:
                    task.cancel()
                if pending:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=0.25)

        host.add_workbench_async_cleanup(_async_teardown)

        host.set_on_new_bot(lambda: self._open_editor_modal(host, existing=None))
        host.set_on_edit_bot(lambda bot_id: self._open_edit_bot_modal(host, bot_id))
        if self._panel is not None:
            self._panel.set_on_edit_bot(lambda bot_id: self._open_edit_bot_modal(host, bot_id))
            self._panel.set_on_connect_bot(lambda bot_id: self._open_connect_bot_modal(host, bot_id))
            self._panel.set_store_root_provider(lambda workspace: _host_store_root(host, workspace))
            # A ledger write made by the workspace server process refreshes the task panel; re-sync the left
            # sidebar's BOTS running counts from the same refresh instead of waiting for a manual action.
            self._panel.set_on_tasks_changed(_request_refresh)

            def _sync_on_mount(_bot_id: str) -> None:
                async def _sync() -> None:
                    with contextlib.suppress(ZettCodeError, OSError):
                        await _sync_host_bots(host, coordinator)

                self._spawn_bg(_sync(), bucket=host_tasks)

            self._panel.set_on_mount(_sync_on_mount)

        host.set_on_delete_bot(lambda bot_id: self._confirm_delete_bot(host, bot_id, tasks_bucket=host_tasks))
        host.set_on_activate_bot(lambda bot_id: self._schedule_open_bot(host, bot_id, tasks_bucket=host_tasks))

        def _on_bound(bot_id: str, session_id: str) -> None:
            if not session_id or session_id.startswith("draft:"):
                return

            async def _bind() -> None:
                with contextlib.suppress(ZettCodeError, OSError):
                    await asyncio.to_thread(coordinator.update_bot, bot_id, session_id=session_id)
                    await _sync_host_bots(host, coordinator)

            self._spawn_bg(_bind(), bucket=host_tasks)

        host.set_on_bot_session_bound(_on_bound)

        def _on_session_deleted(session_id: str, workspace: Path) -> None:
            async def _unbind() -> None:
                with contextlib.suppress(ZettCodeError, OSError):
                    await asyncio.to_thread(coordinator.unbind_session, workspace, session_id)
                with contextlib.suppress(OSError, TimeoutError):
                    await asyncio.to_thread(self._get_bindings_store().delete_for_session, session_id)

            self._spawn_bg(_unbind(), bucket=host_tasks)

        host.set_on_session_deleted(_on_session_deleted)

        def _on_pin(bot_id: str, pinned: bool) -> None:
            async def _pin() -> None:
                with contextlib.suppress(ZettCodeError, OSError):
                    await asyncio.to_thread(coordinator.update_bot, bot_id, pinned=pinned)
                    await _sync_host_bots(host, coordinator)

            self._spawn_bg(_pin(), bucket=host_tasks)

        host.set_on_toggle_pin_bot(_on_pin)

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
                host.flash(f"Could not open Bot '{bot_id}': {error}", level="error")

        self._spawn_bg(_run(), bucket=tasks_bucket if tasks_bucket is not None else self._bucket_for(host))

    async def _activate_bot(self, host: CommandHost, bot_id: str) -> tuple[BotRecord, bool]:
        coordinator = self._coordinator_provider()
        bot = await asyncio.to_thread(coordinator.get_bot, bot_id)
        sid = await host.open_bot_session(bot.bot_id, workspace=bot.workspace, name=bot.name, session_id=bot.session_id)
        if sid is None:
            return bot, False
        if sid and sid != bot.session_id and not sid.startswith("draft:"):
            bot = await asyncio.to_thread(coordinator.update_bot, bot.bot_id, session_id=sid)
        await _sync_host_bots(host, coordinator)
        return bot, True

    def _build_editor_widget(self, host: CommandHost, *, existing: BotRecord | None) -> BotEditorPage:
        from .editor import BotEditorPage

        coordinator = self._coordinator_provider()
        roles = host.bot_roles or BUILTIN_BOT_ROLES
        page_holder: list[BotEditorPage] = []
        submit_pending = False

        async def _submit(draft: BotEditorDraft, modal_token: object | None) -> None:
            nonlocal submit_pending
            try:
                if existing is None:
                    created = await asyncio.to_thread(
                        coordinator.create_bot,
                        draft.name,
                        draft.workspace,
                        role=draft.role,
                        harness=draft.harness,
                        worker_permission=draft.worker_permission,
                        max_concurrency=draft.max_concurrency,
                        custom_prompt=draft.custom_prompt,
                    )
                    host.close_modal(modal_token)
                    self._schedule_open_bot(host, created.bot_id)
                else:
                    updates: dict[str, Any] = {
                        "name": draft.name,
                        "workspace": draft.workspace,
                        "role": draft.role,
                        "max_concurrency": draft.max_concurrency,
                        "custom_prompt": draft.custom_prompt,
                    }
                    if draft.harness != existing.harness:
                        updates["harness"] = draft.harness
                        updates["worker_permission"] = draft.worker_permission
                    elif draft.worker_permission != existing.worker_permission:
                        updates["worker_permission"] = draft.worker_permission
                    await asyncio.to_thread(
                        coordinator.update_bot,
                        existing.bot_id,
                        store_root=_host_store_root(host, existing.workspace),
                        **updates,
                    )
                    host.close_modal(modal_token)
            except (ZettCodeError, OSError, ValueError) as error:
                page_holder[0].set_error(str(error))
            finally:
                submit_pending = False

        def _on_submit(draft: BotEditorDraft) -> None:
            nonlocal submit_pending
            if not submit_pending:
                submit_pending = True
                self._spawn_bg(_submit(draft, host.top_modal), bucket=self._bucket_for(host))

        page = BotEditorPage(
            default_workspace=host.client.workspace,
            roles=roles,
            existing=existing,
            on_submit=_on_submit,
            on_cancel=host.close_page,
        )
        page_holder.append(page)
        return page

    @staticmethod
    def _editor_panel_rows(host: CommandHost) -> int:
        height = host.screen_height
        if height >= 26:
            return min(22, max(16, height - 6))
        return 16

    def _open_editor_modal(self, host: CommandHost, *, existing: BotRecord | None) -> None:
        editor = self._build_editor_widget(host, existing=existing)
        host.push_modal(bottom_panel(editor, rows=self._editor_panel_rows(host)))

    def _open_edit_bot_modal(self, host: CommandHost, bot_id: str) -> None:
        coordinator = self._coordinator_provider()

        async def _open() -> None:
            bot = await asyncio.to_thread(coordinator.registry.find, bot_id)
            if bot is None:
                await _sync_host_bots(host, coordinator)
                host.flash(f"Bot '{bot_id}' no longer exists", level="info")
                return
            self._open_editor_modal(host, existing=bot)

        self._spawn_bg(_open(), bucket=self._bucket_for(host))

    def _connections_panel_rows(self, host: CommandHost) -> int:
        height = host.screen_height
        if height >= 26:
            return min(24, max(18, height - 6))
        return 18

    def _build_connections_widget(
        self,
        host: CommandHost,
        bot: BotRecord,
        *,
        ensure_hosted: bool = True,
        target_kind: str = "bot",
        session_id: str = "",
    ) -> BotConnectionsPage:
        from zettcode.im.bindings import TARGET_SESSION

        from .connections_page import BotConnectionsPage

        if ensure_hosted and target_kind != TARGET_SESSION:
            host.ensure_bot_hosted(bot.bot_id)
        store = self._get_bindings_store()

        def _is_target_online() -> bool:
            if target_kind == TARGET_SESSION:
                return True
            return host.is_bot_session_online(bot.bot_id, bot.session_id)

        def _on_changed() -> None:
            if self._panel is not None:
                self._panel.refresh_channels()

        return BotConnectionsPage(
            bot=bot,
            store=store,
            on_close=host.close_page,
            on_changed=_on_changed,
            bot_online_checker=_is_target_online,
            target_kind=target_kind,
            session_id=session_id,
        )

    def _open_connect_bot_modal(self, host: CommandHost, bot_id: str) -> None:
        coordinator = self._coordinator_provider()

        async def _open() -> None:
            bot = await asyncio.to_thread(coordinator.registry.find, bot_id)
            if bot is None:
                await _sync_host_bots(host, coordinator)
                host.flash(f"Bot '{bot_id}' no longer exists", level="info")
                return
            # Ensure hosted on the loop thread, then hydrate BotConnectionsPage snapshot off-loop.
            host.ensure_bot_hosted(bot.bot_id)
            page = await asyncio.to_thread(self._build_connections_widget, host, bot, ensure_hosted=False)
            host.push_modal(bottom_panel(page, rows=self._connections_panel_rows(host)))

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
        from zettcode.tui import ConfirmAction, ConfirmDialog, centered

        coordinator = self._coordinator_provider()
        bot = await asyncio.to_thread(coordinator.registry.find, bot_id, include_deleting=True)
        if bot is None:
            await _sync_host_bots(host, coordinator)
            return
        if host.is_bot_session_busy(bot_id):
            host.flash(f"Wait for Bot '{bot.name}' to finish its active turn before deleting", level="info")
            return
        tasks = await asyncio.to_thread(coordinator.tasks.list_tasks, bot_id)
        has_worktrees = any(t.worktree_path is not None for t in tasks)
        running = sum(task.status == "running" for task in tasks)
        if running:
            prompt = f"Delete Bot '{bot.name}', its session,\nand stop {running} running task(s)?"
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
        host.push_modal(centered(dialog, scrim=True))

    async def _run_delete_bot(self, host: CommandHost, bot_id: str, *, cleanup_worktrees: bool = False) -> None:
        coordinator = self._coordinator_provider()
        if host.is_bot_session_busy(bot_id):
            host.flash(f"Wait for Bot '{bot_id}' to finish its active turn before deleting", level="info")
            return
        try:
            deleted = await coordinator.delete_bot(bot_id, cleanup_worktrees=cleanup_worktrees)
        except (ZettCodeError, OSError) as error:
            await _sync_host_bots(host, coordinator)
            host.flash(f"Could not delete Bot '{bot_id}': {error}", level="error")
            return
        with contextlib.suppress(OSError, TimeoutError):
            await asyncio.to_thread(self._get_bindings_store().delete_for_bot, bot_id)
        leave_error: str | None = None
        try:
            result = await host.leave_deleted_bot_session(
                bot_id, session_id=deleted.session_id, workspace=deleted.workspace
            )
            if isinstance(result, str) and result.strip():
                leave_error = result.strip()
        except Exception as error:  # noqa: BLE001
            leave_error = str(error)
        await _sync_host_bots(host, coordinator)
        if leave_error:
            host.flash(f"Deleted Bot '{deleted.name}', but could not remove its session: {leave_error}", level="error")
        else:
            host.flash(f"Deleted Bot '{deleted.name}'", level="info")

    async def _handle_bot_command(self, context: CommandContext) -> CommandResult:
        coordinator = self._coordinator_provider()
        host = context.host
        workspace = host.client.workspace if host is not None else Path.cwd()

        try:
            sub, pos, opts = parse_bot_command_args(context.argument)
            mode = host.client.session.mode if host is not None else MODE_GENERAL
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
                            notification=(
                                "Usage: /bot new <name> [--role orchestrator] [--harness zettcode] "
                                "[--permission full] [--concurrency 5]"
                            )
                        )
                    editor = self._build_editor_widget(host, existing=None)
                    return CommandResult(widget=bottom_panel(editor, rows=self._editor_panel_rows(host)))
                ws = Path(opts["workspace"]).expanduser() if "workspace" in opts else workspace
                conc = int(opts["concurrency"]) if "concurrency" in opts else 5
                created = await asyncio.to_thread(
                    coordinator.create_bot,
                    name,
                    ws,
                    bot_id=opts.get("id") or opts.get("bot_id"),
                    role=opts.get("role", "orchestrator"),
                    harness=opts.get("harness", DEFAULT_BOT_HARNESS),
                    worker_permission=opts.get("permission"),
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
                harness_bit = f", harness `{created.harness}`" if created.harness != DEFAULT_BOT_HARNESS else ""
                return CommandResult(
                    notification=note,
                    message=(
                        f"Created Bot **{created.name}** (`{created.bot_id}`) targeting `{created.workspace}` "
                        f"(role `{created.role}`{harness_bit}, worker permission `{created.worker_permission}`, "
                        f"max concurrency `{created.max_concurrency}`)."
                    ),
                )

            if sub == "edit":
                bot_id = pos[0] if pos else (opts.get("bot_id") or _active_bot_id(host) or "")
                if not bot_id:
                    return CommandResult(
                        notification=(
                            "Usage: /bot edit <bot_id> [--name ...] [--role ...] [--harness ...] "
                            "[--permission ...] [--concurrency ...]"
                        )
                    )
                existing = await asyncio.to_thread(coordinator.get_bot, bot_id)
                if not opts:
                    if host is None:
                        return CommandResult(
                            notification="Pass options such as --role, --harness, --permission, or --concurrency"
                        )
                    editor = self._build_editor_widget(host, existing=existing)
                    return CommandResult(widget=bottom_panel(editor, rows=self._editor_panel_rows(host)))
                updates: dict[str, Any] = {}
                if "name" in opts:
                    updates["name"] = opts["name"]
                if "workspace" in opts:
                    updates["workspace"] = Path(opts["workspace"]).expanduser()
                if "role" in opts:
                    updates["role"] = opts["role"]
                if "harness" in opts:
                    updates["harness"] = opts["harness"]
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

            if sub == "connect":
                from zettcode.im.bindings import TARGET_BOT, TARGET_SESSION, make_session_owner_id

                bot_id = opts.get("bot_id") or _active_bot_id(host) or ""
                store = self._get_bindings_store()
                if bot_id:
                    bot = await asyncio.to_thread(coordinator.get_bot, bot_id)
                    owner_id = bot.bot_id
                    owner_label = f"Bot '{bot.name}'"
                    target_kind = TARGET_BOT
                    session_id = bot.session_id or ""
                else:
                    if host is None:
                        return CommandResult(notification="Open a session or pass --bot-id <id> to manage connections.")
                    session = host.client.session
                    session_id = session.id or ""
                    if not session_id:
                        return CommandResult(notification="Current session has no session ID to bind IM channels.")
                    owner_id = make_session_owner_id(session_id)
                    title = session.title or f"Session {session_id[:8]}"
                    bot = BotRecord(bot_id=owner_id, name=str(title), workspace=workspace, session_id=session_id)
                    owner_label = f"Session '{bot.name}'"
                    target_kind = TARGET_SESSION

                if pos and pos[0].lower() == "status":
                    return CommandResult(
                        message=await asyncio.to_thread(
                            render_connections_markdown,
                            coordinator,
                            owner_id,
                            store=store,
                            target_name=bot.name if target_kind == TARGET_SESSION else None,
                        )
                    )
                if pos and pos[0].lower() == "pair":
                    if len(pos) < 2 or pos[1].lower() == "list":
                        return CommandResult(
                            message=await asyncio.to_thread(
                                render_connections_markdown,
                                coordinator,
                                owner_id,
                                store=store,
                                target_name=bot.name if target_kind == TARGET_SESSION else None,
                            )
                        )
                    approved = await asyncio.to_thread(store.approve_pairing_code, pos[1], bot_id=owner_id)
                    if approved is None:
                        return CommandResult(notification=f"No active pairing code matching {pos[1]!r}")
                    binding, sender = approved
                    if self._panel is not None:
                        self._panel.refresh_channels()
                    who = f"{sender.user_name} ({sender.user_id})" if sender.user_name else sender.user_id
                    return CommandResult(notification=f"Approved {who} on {binding.platform} for {owner_label}")
                if host is None:
                    return CommandResult(
                        message=await asyncio.to_thread(
                            render_connections_markdown,
                            coordinator,
                            owner_id,
                            store=store,
                            target_name=bot.name if target_kind == TARGET_SESSION else None,
                        )
                    )
                if target_kind == TARGET_BOT:
                    host.ensure_bot_hosted(bot.bot_id)
                page = await asyncio.to_thread(
                    self._build_connections_widget,
                    host,
                    bot,
                    ensure_hosted=False,
                    target_kind=target_kind,
                    session_id=session_id,
                )
                return CommandResult(widget=bottom_panel(page, rows=self._connections_panel_rows(host)))

            if sub == "dispatch":
                bot_id = opts.get("bot_id") or _active_bot_id(host) or ""
                if not bot_id:
                    return CommandResult(notification="Switch to a Bot session or pass --bot-id <id>")
                title, prompt = parse_dispatch_args(pos)
                if not title or not prompt:
                    return CommandResult(notification="Usage: /bot dispatch [--bot-id <id>] <title> :: <prompt>")
                task = await coordinator.dispatch_task(
                    bot_id,
                    title,
                    prompt,
                    branch=opts.get("branch"),
                    base_ref=opts.get("base_branch") or opts.get("base_ref"),
                    permission=opts.get("permission"),
                    model=opts.get("model"),
                    effort=opts.get("effort"),
                    harness=opts.get("harness"),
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
                cleanup = opts.get("cleanup_worktree", opts.get("cleanup_worktrees", "")).lower() in (
                    "1",
                    "true",
                    "yes",
                )
                task = await coordinator.cancel_task(bot_id, task_id, cleanup_worktree=cleanup)
                if host is not None:
                    await _sync_host_bots(host, coordinator)
                return CommandResult(notification=f"Cancelled task {task.task_id}: {task.title}")

            if sub == "delete":
                bot_id = pos[0] if pos else (opts.get("bot_id") or _active_bot_id(host) or "")
                if not bot_id:
                    return CommandResult(notification="Usage: /bot delete <bot_id> [--cleanup-worktrees true]")
                if host is not None and host.is_bot_session_busy(bot_id):
                    return CommandResult(
                        notification=f"Wait for Bot '{bot_id}' to finish its active turn before deleting"
                    )
                cleanup = opts.get("cleanup_worktrees", "").lower() in ("1", "true", "yes")
                deleted = await coordinator.delete_bot(bot_id, cleanup_worktrees=cleanup)
                with contextlib.suppress(OSError, TimeoutError):
                    await asyncio.to_thread(self._get_bindings_store().delete_for_bot, bot_id)
                leave_error: str | None = None
                if host is not None:
                    try:
                        result = await host.leave_deleted_bot_session(
                            bot_id, session_id=deleted.session_id, workspace=deleted.workspace
                        )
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
                notification="Usage: /bot [list | new | edit | open | tasks | connect | dispatch | cancel | delete]"
            )
        except (ZettCodeError, OSError, ValueError) as error:
            return CommandResult(notification=str(error))

    async def _handle_bot_tasks_shortcut(self, context: CommandContext) -> CommandResult:
        arg = f"tasks {context.argument}".strip()
        return await self._handle_bot_command(CommandContext(argument=arg, ui=context.ui, host=context.host))

    async def _handle_bot_connect_shortcut(self, context: CommandContext) -> CommandResult:
        arg = f"connect {context.argument}".strip()
        return await self._handle_bot_command(CommandContext(argument=arg, ui=context.ui, host=context.host))

    async def _handle_bot_dispatch_shortcut(self, context: CommandContext) -> CommandResult:
        arg = f"dispatch {context.argument}".strip()
        return await self._handle_bot_command(CommandContext(argument=arg, ui=context.ui, host=context.host))

    async def _handle_bot_cancel_shortcut(self, context: CommandContext) -> CommandResult:
        arg = f"cancel {context.argument}".strip()
        return await self._handle_bot_command(CommandContext(argument=arg, ui=context.ui, host=context.host))

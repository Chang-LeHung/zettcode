"""Terminal-side plugin ``bots-ui``: registers ``BotTasksPanel``, TUI ``/bot`` command, and left-sidebar ``BOTS`` wiring."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from zettcode.plugin_api import HOST_LINK, HostLink, PluginContext, TuiPlugin, bottom_panel
from zettcode.plugin_api.commands import CommandContext, CommandHost, CommandResult, Subcommand
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bots import BotRecord
from zettcode.sdk.errors import ZettCodeError

from .editor import BotEditorDraft, BotEditorPage
from .panel import BotTasksPanel
from .plugin import parse_bot_command_args, parse_dispatch_args, render_bots_markdown, render_tasks_markdown
from .roles import BUILTIN_BOT_ROLES
from .runtime import get_bot_coordinator

logger = logging.getLogger("zettcode.bots.tui")

__all__ = ["BotsTuiPlugin"]

_SUBCOMMANDS = (
    Subcommand("list", "list registered Bots and their live task counts"),
    Subcommand("new", "create a new Bot and open its orchestrator session", needs_more=False),
    Subcommand("edit", "edit an existing Bot's role, permission, or concurrency"),
    Subcommand("open", "switch to a Bot's persistent orchestrator session", needs_more=True),
    Subcommand("tasks", "show Running / Pending / Completed tasks for a Bot"),
    Subcommand("dispatch", "manually dispatch a worktree task: /bot dispatch <title> :: <prompt>", needs_more=True),
    Subcommand("cancel", "cancel a running or pending task: /bot cancel <task_id>", needs_more=True),
    Subcommand("delete", "stop running tasks and delete a Bot: /bot delete <bot_id>", needs_more=True),
)


def _sync_host_bots(host: Any, coordinator: BotCoordinator) -> None:
    sync = getattr(host, "sync_bot_entries", None)
    if sync is None:
        return
    entries = []
    for bot in coordinator.list_bots():
        counts = coordinator.counts(bot.bot_id)
        entries.append(
            (
                bot.bot_id,
                bot.name,
                bot.workspace,
                bot.role,
                bot.session_id,
                counts.running,
                counts.pending,
                bot.pinned,
            )
        )
    sync(entries)


def _active_bot_id(host: CommandHost | None) -> str | None:
    if host is None:
        return None
    session = getattr(host.client, "session", None)
    return getattr(session, "bot_id", None)


class BotsTuiPlugin(TuiPlugin):
    """Wires the right-hand ``BotTasksPanel``, interactive ``/bot`` management, and left sidebar ``BOTS`` actions."""

    name = "bots-ui"
    description = "Interactive Bot Tasks right sidebar, /bot command, and BOTS sidebar creation/editing"
    tips = ("/bot new creates an orchestrator Bot; Ctrl+X r toggles the right-hand Bot Tasks sidebar.",)

    def __init__(self, *, coordinator_provider: Callable[[], BotCoordinator] = get_bot_coordinator) -> None:
        self._coordinator_provider = coordinator_provider
        self._bg_tasks: set[asyncio.Task[object]] = set()

    def _spawn_bg(self, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def activate(self, ctx: PluginContext) -> None:
        tui = ctx.tui
        if tui is None:
            return
        tui.register_right_panel(BotTasksPanel(coordinator_provider=self._coordinator_provider))
        tui.register_command(
            "bot",
            "manage Bots and worktree tasks: /bot [list|new|edit|open|tasks|dispatch|cancel|delete]",
            self._handle_bot_command,
            when_busy="now",
            subcommands=_SUBCOMMANDS,
        )

        link = ctx.find(HOST_LINK, HostLink)
        if link is not None:
            link.on_attach(self._attach_shell)

    def _attach_shell(self, host: CommandHost) -> None:
        coordinator = self._coordinator_provider()
        _sync_host_bots(host, coordinator)
        unsub = coordinator.subscribe(lambda _bot_id: _sync_host_bots(host, coordinator))
        add_cleanup = getattr(host, "add_workbench_cleanup", None)
        if add_cleanup is not None:
            add_cleanup(unsub)

        set_new = getattr(host, "set_on_new_bot", None)
        if set_new is not None:
            set_new(lambda: self._open_editor_modal(host, existing=None))

        set_activate = getattr(host, "set_on_activate_bot", None)
        if set_activate is not None:
            set_activate(lambda bot_id: self._schedule_open_bot(host, bot_id))

        set_pin = getattr(host, "set_on_toggle_pin_bot", None)
        if set_pin is not None:

            def _on_pin(bot_id: str, pinned: bool) -> None:
                with contextlib.suppress(ZettCodeError, OSError):
                    coordinator.update_bot(bot_id, pinned=pinned)

            set_pin(_on_pin)

        add_interceptor = getattr(host, "add_relay_interceptor", None)
        if add_interceptor is not None:
            unsub_relay = add_interceptor(self._intercept_worker_message)
            if add_cleanup is not None:
                add_cleanup(unsub_relay)

        # Schedule startup reconciliation if any persisted Bot has active or queued work.
        if any(
            (counts := coordinator.counts(b.bot_id)).running > 0 or counts.pending > 0 for b in coordinator.list_bots()
        ):

            async def _startup_reconcile() -> None:
                try:
                    await coordinator.reconcile_all()
                except Exception as error:  # noqa: BLE001
                    logger.warning("bots_ui.startup_reconcile_failed", extra={"reason": str(error)})

            self._spawn_bg(_startup_reconcile())

    def _intercept_worker_message(self, sender_id: str, text: str) -> bool:
        """Consume raw worktree daemon replies in O(1) before they enter the Bot's normal relay queue."""
        coordinator = self._coordinator_provider()
        if not coordinator.is_active_worker(sender_id):
            return False

        async def _run() -> None:
            try:
                await coordinator.handle_worker_message(sender_id, text)
            except Exception as error:  # noqa: BLE001
                logger.warning("bots_ui.worker_message_failed", extra={"sender_id": sender_id, "reason": str(error)})

        self._spawn_bg(_run())
        return True

    def _schedule_open_bot(self, host: CommandHost, bot_id: str) -> None:
        async def _run() -> None:
            try:
                await self._activate_bot(host, bot_id)
            except Exception as error:  # noqa: BLE001 - surface open failures to the user cleanly
                flash = getattr(host, "flash", None)
                if flash is not None:
                    flash(f"Could not open Bot '{bot_id}': {error}", level="error")
                else:
                    logger.warning("bots_ui.open_bot_failed", extra={"bot_id": bot_id, "reason": str(error)})

        self._spawn_bg(_run())

    async def _activate_bot(self, host: CommandHost, bot_id: str) -> tuple[BotRecord, bool]:
        coordinator = self._coordinator_provider()
        bot = coordinator.get_bot(bot_id)
        opener = getattr(host, "open_bot_session", None)
        if opener is None:
            return bot, False
        sid = await opener(bot.bot_id, workspace=bot.workspace, name=bot.name, session_id=bot.session_id)
        if sid and sid != bot.session_id and not sid.startswith("draft:"):
            bot = coordinator.update_bot(bot.bot_id, session_id=sid)
        _sync_host_bots(host, coordinator)
        return bot, True

    def _build_editor_widget(self, host: CommandHost, *, existing: BotRecord | None) -> BotEditorPage:
        coordinator = self._coordinator_provider()
        roles = getattr(host.client, "bot_roles", None) or BUILTIN_BOT_ROLES
        page_holder: list[BotEditorPage] = []

        def _on_submit(draft: BotEditorDraft) -> None:
            try:
                if existing is None:
                    created = coordinator.create_bot(
                        draft.name,
                        draft.workspace,
                        role=draft.role,
                        worker_permission=draft.worker_permission,
                        max_concurrency=draft.max_concurrency,
                        custom_prompt=draft.custom_prompt,
                    )
                    host.close_page()
                    _sync_host_bots(host, coordinator)
                    self._schedule_open_bot(host, created.bot_id)
                else:
                    coordinator.update_bot(
                        existing.bot_id,
                        name=draft.name,
                        workspace=draft.workspace,
                        role=draft.role,
                        worker_permission=draft.worker_permission,
                        max_concurrency=draft.max_concurrency,
                        custom_prompt=draft.custom_prompt,
                    )
                    host.close_page()
                    _sync_host_bots(host, coordinator)
            except (ZettCodeError, OSError, ValueError) as error:
                if page_holder:
                    page_holder[0].set_error(str(error))
                else:
                    flash = getattr(host, "flash", None)
                    if flash is not None:
                        flash(str(error), level="error")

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

    async def _handle_bot_command(self, context: CommandContext) -> CommandResult:
        coordinator = self._coordinator_provider()
        host = context.host
        sub, pos, opts = parse_bot_command_args(context.argument)
        workspace = host.client.workspace if host is not None else Path.cwd()

        try:
            if sub in ("list", "ls"):
                if host is not None:
                    _sync_host_bots(host, coordinator)
                return CommandResult(message=render_bots_markdown(coordinator))

            if sub == "new":
                name = opts.get("name") or " ".join(pos).strip()
                if not name:
                    if host is None:
                        return CommandResult(
                            notification="Usage: /bot new <name> [--role orchestrator] [--permission full] [--concurrency 3]"
                        )
                    editor = self._build_editor_widget(host, existing=None)
                    return CommandResult(widget=bottom_panel(editor, rows=16))
                ws = Path(opts["workspace"]).expanduser() if "workspace" in opts else workspace
                conc = int(opts["concurrency"]) if "concurrency" in opts else 3
                created = coordinator.create_bot(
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
                existing = coordinator.get_bot(bot_id)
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
                updated = coordinator.update_bot(existing.bot_id, **updates)
                if host is not None:
                    _sync_host_bots(host, coordinator)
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
                return CommandResult(message=render_tasks_markdown(coordinator, bot_id))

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
                    _sync_host_bots(host, coordinator)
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
                task = await coordinator.cancel_task(bot_id, task_id)
                if host is not None:
                    _sync_host_bots(host, coordinator)
                return CommandResult(notification=f"Cancelled task {task.task_id}: {task.title}")

            if sub == "delete":
                bot_id = pos[0] if pos else (opts.get("bot_id") or _active_bot_id(host) or "")
                if not bot_id:
                    return CommandResult(notification="Usage: /bot delete <bot_id> [--cleanup-worktrees true]")
                cleanup = opts.get("cleanup_worktrees", "").lower() in ("1", "true", "yes")
                deleted = await coordinator.delete_bot(bot_id, cleanup_worktrees=cleanup)
                if host is not None:
                    _sync_host_bots(host, coordinator)
                return CommandResult(notification=f"Deleted Bot '{deleted.name}' ({deleted.bot_id})")

            return CommandResult(
                notification="Usage: /bot [list | new | edit | open | tasks | dispatch | cancel | delete]"
            )
        except (ZettCodeError, ValueError) as error:
            return CommandResult(notification=str(error))

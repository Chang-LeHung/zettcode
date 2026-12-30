"""Agent-side plugin ``bots``: registers built-in :class:`BotRole` presets, mode-gated orchestration, and headless ``/bot``."""

from __future__ import annotations

import asyncio
import contextlib
import re
import shlex
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.engine.plugins.commands import PlainCommandContext, TextCommandResult
from zettcode.engine.plugins.context import PluginContext
from zettcode.engine.plugins.plugin import Plugin
from zettcode.engine.service_contracts import SESSION_STORE, SessionStoreService
from zettcode.plugin_api.subcommand import Subcommand
from zettcode.sdk.errors import ZettCodeError
from zettcode.session_mode import MODE_BOT, BotRole

from .roles import BUILTIN_BOT_ROLES
from .runtime import get_bot_coordinator

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.im.bindings import BindingsStore
    from zettcode.sdk.bot_runner import BotCoordinator

DEFAULT_BOT_HARNESS = "zettcode"

__all__ = [
    "BotsAgentPlugin",
    "parse_bot_command_args",
    "parse_dispatch_args",
    "render_bots_markdown",
    "render_connections_markdown",
    "render_tasks_markdown",
]


BOT_TASK_SUBCOMMANDS = (
    Subcommand("tasks", "show Running / Completed / Failed / Cancelled tasks", modes=(MODE_BOT,)),
    Subcommand(
        "connect",
        "manage external IM connections (WeChat, WeCom, Feishu, DingTalk, Telegram, Slack, Discord) for this session or Bot",
    ),
    Subcommand(
        "dispatch",
        "manually dispatch a worktree task: /bot dispatch <title> :: <prompt>",
        needs_more=True,
        modes=(MODE_BOT,),
    ),
    Subcommand(
        "cancel",
        "stop a task's worker and mark it cancelled: /bot cancel <task_id>",
        needs_more=True,
        modes=(MODE_BOT,),
    ),
)


def bot_subcommand_mode_error(name: str, mode: str) -> str | None:
    for command in BOT_TASK_SUBCOMMANDS:
        if command.name == name and not command.matches_mode(mode):
            return f"/bot {name} is only available in {'/'.join(command.modes)} sessions."
    return None


def render_bots_markdown(coordinator: BotCoordinator) -> str:
    """Format registered Bots and their stored task status rollup as Markdown."""
    bots = coordinator.list_bots()
    if not bots:
        return "No Bots registered yet. Create one with `/bot new <name>`."
    lines = ["### Bots", ""]
    for bot in bots:
        tasks = coordinator.list_tasks(bot.bot_id)
        counts = {status: sum(1 for task in tasks if task.status == status) for status in _BOT_TASK_STATUSES}
        summary = ", ".join(f"{counts[status]} {status}" for status in _BOT_TASK_STATUSES if counts[status])
        summary_text = f" — {summary}" if summary else ""
        pin = "★ " if bot.pinned else ""
        harness_bit = f"harness `{bot.harness}`, " if bot.harness != DEFAULT_BOT_HARNESS else ""
        lines.append(
            f"- {pin}**{bot.name}** (`{bot.bot_id}`) — role `{bot.role}`, workspace `{bot.workspace}`, "
            f"{harness_bit}perm `{bot.worker_permission}`, concurrency `{bot.max_concurrency}` (advisory){summary_text}"
        )
    return "\n".join(lines)


_BOT_TASK_STATUSES = ("running", "completed", "failed", "cancelled")
_BOT_TASK_HEADINGS = {
    "running": "Running",
    "completed": "Completed",
    "failed": "Failed",
    "cancelled": "Cancelled",
}


def render_connections_markdown(
    coordinator: BotCoordinator,
    bot_id: str,
    *,
    store: BindingsStore | None = None,
    target_name: str | None = None,
) -> str:
    """Format a Bot's or general session's linked external IM channels and pending pairing codes as Markdown."""
    from zettcode.im.adapter import PLATFORM_META
    from zettcode.im.bindings import BindingsStore as _BindingsStore
    from zettcode.im.hub import hub_running

    if target_name is not None:
        owner_id = bot_id
        heading_name = target_name
    else:
        bot = coordinator.get_bot(bot_id)
        owner_id = bot.bot_id
        heading_name = bot.name
    target = store or _BindingsStore()
    bindings = target.list_for_bot(owner_id)
    alive = hub_running(target)
    snap = target.read_status() if alive else None
    lines = [
        f"### External Connections for {heading_name} (`{owner_id}`)",
        "",
        f"- **IM Hub**: {'running' if alive else 'stopped'}",
        "",
    ]
    if not bindings:
        lines.append(
            "_No external channels linked yet. Run `/connect` in the terminal to bind WeChat, WeCom, Feishu, DingTalk, Telegram, Slack, or Discord._"
        )
        return "\n".join(lines)
    for item in bindings:
        meta = PLATFORM_META.get(item.platform)
        title = meta.title if meta is not None else item.platform
        live = snap.bindings.get(item.binding_id) if snap is not None else None
        state = live.state if live is not None else ("disabled" if not item.enabled else "stopped")
        acct = f" (`{item.account_name}`)" if item.account_name else ""
        err = f" — error: {live.error}" if (live is not None and live.error) else ""
        lines.append(f"- **{title}**{acct} [{state}] — policy `{item.dm_policy}`, {len(item.allow)} allowed{err}")
        for pair in item.active_pending_pairs():
            who = f"{pair.user_name} ({pair.user_id})" if pair.user_name else pair.user_id
            lines.append(f"  - Pending pairing `{pair.code}` from {who} (approve with `/connect pair {pair.code}`)")
    return "\n".join(lines)


def render_tasks_markdown(coordinator: BotCoordinator, bot_id: str) -> str:
    """Format a Bot's worktree tasks grouped by stored status as Markdown."""
    bot = coordinator.get_bot(bot_id)
    tasks = coordinator.list_tasks(bot_id)
    lines = [f"### Tasks for {bot.name} (`{bot.bot_id}`)", ""]
    if not tasks:
        lines.append("_No tasks yet._")
        return "\n".join(lines)
    for status in _BOT_TASK_STATUSES:
        group = [task for task in tasks if task.status == status]
        if not group:
            continue
        lines.append(f"**{_BOT_TASK_HEADINGS[status]}**")
        for task in group:
            parts = [f"- `{task.task_id}` [{task.status}] {task.title}"]
            model_bits = " · ".join(part for part in (task.model, task.effort) if part)
            if model_bits:
                parts.append(f" — {model_bits}")
            if task.branch:
                parts.append(f" — branch `{task.branch}`")
            note = task.note.strip()
            if note:
                parts.append(" — " + " ".join(note.split()))
            lines.append("".join(parts))
        lines.append("")
    return "\n".join(lines).rstrip()


#: A backslash escapes only whitespace, a quote or another backslash; anywhere else it is an ordinary character, so
#: that a Windows path typed as ``C:\work\repo`` survives tokenizing with its separators.
_LITERAL_BACKSLASH = re.compile(r"""\\(?![\s"'\\])""")


def parse_bot_command_args(raw: str) -> tuple[str, list[str], dict[str, str]]:
    """Split ``/bot <subcommand> [positionals...] [--key value ...]`` cleanly.

    For ``dispatch``, option parsing stops at ``::`` (as well as ``--`` for all subcommands) so flags inside the
    task prompt (e.g. ``pytest --cov`` or ``git diff --stat``) are preserved verbatim.

    Raises:
        ValueError: When a ``--key`` option is missing its value.
    """
    try:
        tokens = shlex.split(_LITERAL_BACKSLASH.sub(r"\\\\", raw))
    except ValueError as error:
        raise ValueError(f"Could not parse arguments: {error}") from error
    if not tokens:
        return "list", [], {}
    sub = tokens[0].lower()
    positionals: list[str] = []
    options: dict[str, str] = {}
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            positionals.extend(tokens[idx + 1 :])
            break
        if sub == "dispatch" and tok == "::":
            positionals.extend(tokens[idx:])
            break
        if sub == "dispatch" and "::" in tok and not tok.startswith("--"):
            positionals.extend(tokens[idx:])
            break
        if tok.startswith("--") and len(tok) > 2:
            key = tok[2:].replace("-", "_")
            if "=" in key:
                opt_k, opt_v = key.split("=", 1)
                if not opt_k:
                    raise ValueError(f"Invalid option: {tok!r}")
                options[opt_k] = opt_v
                idx += 1
            elif idx + 1 < len(tokens) and tokens[idx + 1] != "::" and not tokens[idx + 1].startswith("--"):
                options[key] = tokens[idx + 1]
                idx += 2
            else:
                raise ValueError(f"Option {tok} requires a value")
        else:
            positionals.append(tok)
            idx += 1
    return sub, positionals, options


def parse_dispatch_args(positionals: list[str]) -> tuple[str, str]:
    """Extract ``(title, prompt)`` from already-option-stripped positional tokens for ``/bot dispatch``."""
    if not positionals:
        return "", ""
    if "::" in positionals:
        sep = positionals.index("::")
        title = " ".join(positionals[:sep]).strip()
        prompt = " ".join(positionals[sep + 1 :]).strip()
        return title, prompt
    joined = " ".join(positionals).strip()
    if "::" in joined:
        left, right = joined.split("::", 1)
        return left.strip(), right.strip()
    return joined, joined


_CLEANUP_SUBSCRIBED: weakref.WeakSet[BotCoordinator] = weakref.WeakSet()


class BotsAgentPlugin(Plugin[PluginContext]):
    """Registers built-in Bot roles, mode-gated worktree task tools, and headless ``/bot``."""

    name = "bots"
    description = "Bot role templates and mode-gated worktree task orchestration tools"

    def __init__(self, *, bindings_store_provider: Callable[[], BindingsStore] | None = None) -> None:
        self._bindings_store_provider = bindings_store_provider or self._default_bindings_store

    @staticmethod
    def _default_bindings_store() -> BindingsStore:
        from zettcode.im.bindings import BindingsStore as _BindingsStore

        return _BindingsStore()

    def activate(self, ctx: PluginContext) -> None:
        # Hosts may supply their own coordinator during plugin construction.
        coordinator = get_bot_coordinator()
        self._coordinator = coordinator

        if coordinator not in _CLEANUP_SUBSCRIBED:
            _CLEANUP_SUBSCRIBED.add(coordinator)
            store_provider = self._bindings_store_provider

            def _cleanup_deleted_bot_bindings(bot_id: str) -> None:
                if not bot_id:
                    return
                store = store_provider()
                if not store.bindings_path.exists():
                    return
                if coordinator.registry.find(bot_id, include_deleting=True) is None:
                    with contextlib.suppress(OSError, TimeoutError):
                        store.delete_for_bot(bot_id)

            coordinator.subscribe(_cleanup_deleted_bot_bindings)
        for role in BUILTIN_BOT_ROLES:
            ctx.agent.register_bot_role(role)

        roles_by_name: dict[str, BotRole] = {}

        def _lookup_role(name: str) -> BotRole | None:
            for item in ctx.agent.bot_roles:
                roles_by_name[item.name] = item
            return roles_by_name.get(name)

        from .extension import BotOrchestratorExtension

        ctx.agent.register_extension(
            BotOrchestratorExtension(
                coordinator_provider=lambda: self._coordinator,
                role_lookup=_lookup_role,
                session_store=ctx.find(SESSION_STORE, SessionStoreService),  # type: ignore[type-abstract]
            )
        )

        # Only register the plain fallback `/bot` and Bot-scoped commands when no TUI plugin registry is present;
        # in the terminal, `BotsTuiPlugin` owns them with interactive modals and sidebar syncing.
        if getattr(ctx, "tui", None) is None:
            ctx.commands.register(
                "/bot",
                "manage Bots: /bot [list|new|edit|delete]",
                self._plain_bot_command,
                when_busy="now",
            )
            ctx.commands.register_bot_command(
                "/tasks",
                "show Running / Completed / Failed / Cancelled tasks for a Bot",
                self._plain_tasks_shortcut,
                when_busy="now",
            )
            ctx.commands.register(
                "/connect",
                "manage external IM connections for this session or Bot: /connect [status | pair <code|list>]",
                self._plain_connect_shortcut,
                when_busy="now",
            )
            ctx.commands.register_bot_command(
                "/cancel",
                "stop a task's worker and mark it cancelled: /cancel <bot_id> <task_id>",
                self._plain_cancel_shortcut,
                when_busy="now",
            )

    async def _plain_tasks_shortcut(self, context: PlainCommandContext) -> TextCommandResult:
        arg = f"tasks {context.argument}".strip()
        return await self._plain_bot_command(
            PlainCommandContext(
                argument=arg, level=context.level, host=context.host, mode=context.mode, bot_id=context.bot_id
            )
        )

    async def _plain_connect_shortcut(self, context: PlainCommandContext) -> TextCommandResult:
        arg = f"connect {context.argument}".strip()
        return await self._plain_bot_command(
            PlainCommandContext(
                argument=arg, level=context.level, host=context.host, mode=context.mode, bot_id=context.bot_id
            )
        )

    async def _plain_cancel_shortcut(self, context: PlainCommandContext) -> TextCommandResult:
        arg = f"cancel {context.argument}".strip()
        return await self._plain_bot_command(
            PlainCommandContext(
                argument=arg, level=context.level, host=context.host, mode=context.mode, bot_id=context.bot_id
            )
        )

    async def _plain_bot_command(self, context: PlainCommandContext) -> TextCommandResult:
        coordinator = self._coordinator
        workspace = context.host.workspace if context.host is not None else Path.cwd()
        try:
            sub, pos, opts = parse_bot_command_args(context.argument)
            if mode_error := bot_subcommand_mode_error(sub, context.mode):
                return TextCommandResult(notification=mode_error)
            if sub in ("list", "ls"):
                return TextCommandResult(message=await asyncio.to_thread(render_bots_markdown, coordinator))
            if sub == "new":
                name = opts.get("name") or " ".join(pos).strip()
                if not name:
                    return TextCommandResult(
                        notification=(
                            "Usage: /bot new <name> [--role orchestrator] [--harness zettcode] "
                            "[--permission full] [--concurrency 5]"
                        )
                    )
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
                harness_bit = f", harness `{created.harness}`" if created.harness != DEFAULT_BOT_HARNESS else ""
                return TextCommandResult(
                    message=f"Created Bot **{created.name}** (`{created.bot_id}`) on `{created.workspace}` "
                    f"(role `{created.role}`{harness_bit}, worker permission `{created.worker_permission}`, "
                    f"max concurrency `{created.max_concurrency}`)."
                )
            if sub == "tasks":
                bot_id = pos[0] if pos else (opts.get("bot_id") or context.bot_id or "")
                if not bot_id:
                    return TextCommandResult(notification="Usage: /bot tasks <bot_id>")
                return TextCommandResult(message=await asyncio.to_thread(render_tasks_markdown, coordinator, bot_id))
            if sub == "connect":
                from zettcode.im.bindings import make_session_owner_id

                bot_id = opts.get("bot_id") or context.bot_id or ""
                target_name: str | None = None
                if bot_id:
                    owner_id = bot_id
                    owner_label = f"Bot '{bot_id}'"
                else:
                    sid = getattr(context.host, "session_id", "") or ""
                    if not sid:
                        return TextCommandResult(notification="Open a session or pass --bot-id <id> to run /connect.")
                    owner_id = make_session_owner_id(sid)
                    target_name = f"Session {sid[:8]}"
                    owner_label = target_name
                store = self._bindings_store_provider()
                if pos and pos[0].lower() == "pair" and len(pos) >= 2 and pos[1].lower() != "list":
                    approved = await asyncio.to_thread(store.approve_pairing_code, pos[1], bot_id=owner_id)
                    if approved is None:
                        return TextCommandResult(notification=f"No active pairing code matching {pos[1]!r}")
                    binding, sender = approved
                    who = f"{sender.user_name} ({sender.user_id})" if sender.user_name else sender.user_id
                    return TextCommandResult(notification=f"Approved {who} on {binding.platform} for {owner_label}")
                return TextCommandResult(
                    message=await asyncio.to_thread(
                        render_connections_markdown, coordinator, owner_id, store=store, target_name=target_name
                    )
                )
            if sub == "dispatch":
                bot_id = opts.get("bot_id") or context.bot_id or ""
                if not bot_id:
                    return TextCommandResult(notification="Usage: /bot dispatch [--bot-id <id>] <title> :: <prompt>")
                title, prompt = parse_dispatch_args(pos)
                if not title or not prompt:
                    return TextCommandResult(notification="Usage: /bot dispatch [--bot-id <id>] <title> :: <prompt>")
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
                return TextCommandResult(message=f"Dispatched `{task.task_id}` [{task.status}]: {task.title}")
            if sub == "cancel":
                if len(pos) >= 2:
                    bot_id, task_id = pos[0], pos[1]
                elif len(pos) == 1 and (opts.get("bot_id") or context.bot_id):
                    bot_id, task_id = (opts.get("bot_id") or context.bot_id or ""), pos[0]
                else:
                    return TextCommandResult(notification="Usage: /bot cancel [bot_id] <task_id>")
                task = await coordinator.cancel_task(bot_id, task_id)
                return TextCommandResult(message=f"Cancelled task `{task.task_id}` ({task.title}).")
            if sub == "delete":
                if not pos:
                    return TextCommandResult(notification="Usage: /bot delete <bot_id>")
                deleted = await coordinator.delete_bot(pos[0])
                with contextlib.suppress(OSError, TimeoutError):
                    await asyncio.to_thread(self._bindings_store_provider().delete_for_bot, deleted.bot_id)
                return TextCommandResult(message=f"Deleted Bot **{deleted.name}** (`{deleted.bot_id}`).")
            return TextCommandResult(
                notification=(
                    "Subcommands: /bot [list | new <name> | tasks <bot_id> | connect | dispatch <title> :: <prompt> | "
                    "cancel <bot_id> <task_id> | delete <bot_id>]"
                )
            )
        except (ZettCodeError, OSError, ValueError) as error:
            return TextCommandResult(notification=str(error))

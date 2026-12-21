"""Agent-side plugin ``bots``: registers built-in :class:`BotRole` presets, mode-gated orchestration, and headless ``/bot``."""

from __future__ import annotations

import shlex
from pathlib import Path

from zettcode.engine.plugins.commands import PlainCommandContext, TextCommandResult
from zettcode.engine.plugins.context import PluginContext
from zettcode.engine.plugins.plugin import Plugin
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.errors import ZettCodeError
from zettcode.session_mode import BotRole

from .extension import BotOrchestratorExtension
from .roles import BUILTIN_BOT_ROLES
from .runtime import get_bot_coordinator

__all__ = [
    "BotsAgentPlugin",
    "parse_bot_command_args",
    "parse_dispatch_args",
    "render_bots_markdown",
    "render_tasks_markdown",
]


def render_bots_markdown(coordinator: BotCoordinator) -> str:
    """Format registered Bots and their live task counts as Markdown."""
    bots = coordinator.list_bots()
    if not bots:
        return "No Bots registered yet. Create one with `/bot new <name>`."
    lines = ["### Bots", ""]
    for bot in bots:
        counts = coordinator.counts(bot.bot_id)
        pin = "★ " if bot.pinned else ""
        lines.append(
            f"- {pin}**{bot.name}** (`{bot.bot_id}`) — role `{bot.role}`, workspace `{bot.workspace}`, "
            f"perm `{bot.worker_permission}`, concurrency `{bot.max_concurrency}` "
            f"({counts.running} running, {counts.pending} pending, {counts.completed} completed)"
        )
    return "\n".join(lines)


def render_tasks_markdown(coordinator: BotCoordinator, bot_id: str) -> str:
    """Format Running / Pending / Completed tasks for one Bot as Markdown."""
    bot = coordinator.get_bot(bot_id)
    tasks = coordinator.list_tasks(bot_id)
    counts = coordinator.counts(bot_id)
    lines = [
        f"### Tasks for {bot.name} (`{bot.bot_id}`)",
        f"Running: {counts.running}/{bot.max_concurrency} · Pending: {counts.pending} · "
        f"Completed: {counts.completed} · Failed: {counts.failed} · Cancelled: {counts.cancelled}",
        "",
    ]
    if not tasks:
        lines.append("_No tasks queued yet._")
        return "\n".join(lines)
    for heading, statuses in (
        ("Running", ("running",)),
        ("Pending", ("pending",)),
        ("Completed", ("completed", "failed", "cancelled")),
    ):
        group = [t for t in tasks if t.status in statuses]
        if not group:
            continue
        lines.append(f"**{heading}**")
        for task in group:
            branch = f" (`{task.branch}`)" if task.branch else ""
            note = task.summary or task.error
            suffix = f" — {note}" if note else ""
            lines.append(f"- `{task.task_id}` [{task.status}] {task.title}{branch}{suffix}")
        lines.append("")
    return "\n".join(lines).rstrip()


def parse_bot_command_args(raw: str) -> tuple[str, list[str], dict[str, str]]:
    """Split ``/bot <subcommand> [positionals...] [--key value ...]`` cleanly.

    Raises:
        ValueError: When a ``--key`` option is missing its value.
    """
    try:
        tokens = shlex.split(raw)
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
        if tok.startswith("--") and len(tok) > 2:
            key = tok[2:].replace("-", "_")
            if "=" in key:
                opt_k, opt_v = key.split("=", 1)
                if not opt_k:
                    raise ValueError(f"Invalid option: {tok!r}")
                options[opt_k] = opt_v
                idx += 1
            elif idx + 1 < len(tokens) and not tokens[idx + 1].startswith("--"):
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


class BotsAgentPlugin(Plugin[PluginContext]):
    """Registers built-in Bot roles, mode-gated worktree task tools, and headless ``/bot``."""

    name = "bots"
    description = "Bot role templates and mode-gated worktree task orchestration tools"

    def activate(self, ctx: PluginContext) -> None:
        for role in BUILTIN_BOT_ROLES:
            ctx.agent.register_bot_role(role)

        roles_by_name: dict[str, BotRole] = {}

        def _lookup_role(name: str) -> BotRole | None:
            for item in ctx.agent.bot_roles:
                roles_by_name[item.name] = item
            return roles_by_name.get(name)

        ctx.agent.register_extension(BotOrchestratorExtension(role_lookup=_lookup_role))

        # Only register the plain fallback `/bot` command when no TUI plugin registry is present;
        # in the terminal, `BotsTuiPlugin` owns `/bot` with interactive modals and sidebar syncing.
        if getattr(ctx, "tui", None) is None:
            ctx.commands.register(
                "/bot",
                "manage Bots and worktree tasks: /bot [list|new|edit|tasks|cancel|delete]",
                self._plain_bot_command,
                when_busy="now",
            )

    async def _plain_bot_command(self, context: PlainCommandContext) -> TextCommandResult:
        coordinator = get_bot_coordinator()
        sub, pos, opts = parse_bot_command_args(context.argument)
        workspace = context.host.workspace if context.host is not None else Path.cwd()
        try:
            if sub in ("list", "ls"):
                return TextCommandResult(message=render_bots_markdown(coordinator))
            if sub == "new":
                name = opts.get("name") or " ".join(pos).strip()
                if not name:
                    return TextCommandResult(
                        notification="Usage: /bot new <name> [--role orchestrator] [--permission full] [--concurrency 3]"
                    )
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
                return TextCommandResult(
                    message=f"Created Bot **{created.name}** (`{created.bot_id}`) on `{created.workspace}` "
                    f"(role `{created.role}`, worker permission `{created.worker_permission}`, "
                    f"max concurrency `{created.max_concurrency}`)."
                )
            if sub == "tasks":
                bot_id = pos[0] if pos else opts.get("bot_id", "")
                if not bot_id:
                    return TextCommandResult(notification="Usage: /bot tasks <bot_id>")
                return TextCommandResult(message=render_tasks_markdown(coordinator, bot_id))
            if sub == "cancel":
                if len(pos) < 2:
                    return TextCommandResult(notification="Usage: /bot cancel <bot_id> <task_id>")
                task = await coordinator.cancel_task(pos[0], pos[1])
                return TextCommandResult(message=f"Cancelled task `{task.task_id}` ({task.title}).")
            if sub == "delete":
                if not pos:
                    return TextCommandResult(notification="Usage: /bot delete <bot_id>")
                deleted = await coordinator.delete_bot(pos[0])
                return TextCommandResult(message=f"Deleted Bot **{deleted.name}** (`{deleted.bot_id}`).")
            return TextCommandResult(
                notification="Subcommands: /bot [list | new <name> | tasks <bot_id> | cancel <bot_id> <task_id> | delete <bot_id>]"
            )
        except (ZettCodeError, ValueError) as error:
            return TextCommandResult(notification=str(error))

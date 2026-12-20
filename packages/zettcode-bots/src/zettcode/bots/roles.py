"""Built-in :class:`~zettcode.session_mode.BotRole` presets contributed by ``zettcode-bots``."""

from __future__ import annotations

from zettcode.session_mode import BotRole

__all__ = [
    "BUILTIN_BOT_ROLES",
    "ORCHESTRATOR_ROLE",
    "REVIEWER_ROLE",
    "find_builtin_role",
]

ORCHESTRATOR_ROLE = BotRole(
    name="orchestrator",
    title="Orchestrator",
    description="Breaks goals into scoped tasks and delegates implementation to isolated git worktree daemons",
    system_prompt=(
        "You are operating as a Bot Orchestrator. Your primary responsibility is planning, breaking work into "
        "clean, independent, verifiable units, and delegating execution to isolated git worktree daemons via "
        "`bot_dispatch_task` — NOT performing large code edits directly in the user's primary checkout.\n"
        "\n"
        "Operating guidelines:\n"
        "1. Read files or inspect git state when needed to design a clear plan, then dispatch scoped tasks with "
        "`bot_dispatch_task(title, prompt, depends_on=..., branch=...)`.\n"
        "2. Use `depends_on` when one task builds on another; independent tasks run concurrently in separate git "
        "worktrees up to your configured concurrency limit.\n"
        "3. Track progress with `bot_list_tasks` and inspect completed/failed details with `bot_get_task`; use "
        "`bot_cancel_task` to stop superseded or runaway work.\n"
        "4. When worktree daemon completion wakeups arrive, review their summaries, branch names, and verification "
        "results, dispatch follow-up fixes if needed, and report concise progress to the user."
    ),
    default_worker_permission="full",
    default_max_concurrency=3,
)

REVIEWER_ROLE = BotRole(
    name="reviewer",
    title="Reviewer",
    description="Dispatches parallel read-only audit and verification tasks across git worktrees",
    system_prompt=(
        "You are operating as a Review Bot. Break audits, security reviews, and test verifications into focused "
        "tasks and delegate them to worktree daemons using `bot_dispatch_task`. Synthesize findings clearly, cite "
        "file paths and line numbers, and prioritize actionable issues."
    ),
    default_worker_permission="safe",
    default_max_concurrency=2,
)

BUILTIN_BOT_ROLES: tuple[BotRole, ...] = (ORCHESTRATOR_ROLE, REVIEWER_ROLE)


def find_builtin_role(name: str | None) -> BotRole | None:
    """Return a built-in :class:`BotRole` by slug, or ``None`` if unknown."""
    if not name:
        return None
    cleaned = name.strip().lower()
    for role in BUILTIN_BOT_ROLES:
        if role.name == cleaned:
            return role
    return None

"""``/harness`` for a process with no screen: workspace harness management, ``gen``, ``use``, ``unload``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from zettcode.engine.extensions.harness_switch import HarnessSwitch
from zettcode.engine.plugins.commands import PlainCommandContext, TextCommandResult, TurnCommandResult
from zettcode.engine.plugins.services import HARNESS

from . import library
from .brief import (
    LOCKED,
    MAX_DESCRIPTION,
    MAX_SHOWN,
    SUBCOMMANDS,
    brief_for,
    parse_gen_argument,
    split_argument,
)
from .selection import HARNESS_CHOICES, HarnessChoices

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.engine.plugins.context import PluginContext


def _shown(description: str) -> str:
    asked = description.strip().replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    line = f"/harness gen {asked}" if asked else "/harness gen"
    return line if len(line) <= MAX_SHOWN else f"{line[: MAX_SHOWN - 1]}\u2026"


def _usage(switch: HarnessSwitch, tried: str = "") -> str:
    state = "on" if switch.on else "off"
    said = f"`/harness {tried}` is not a word `/harness` takes.\n\n" if tried else ""
    return (
        f"{said}The just-in-time harness plugin is **{state}**.\n\n"
        "- `/harness new <name> [description]` — create a workspace harness and load it in this session\n"
        "- `/harness gen [--name <name>] [description]` — build tools in the active (or new) workspace harness\n"
        "- `/harness use <name>` — switch this session to a workspace or library harness (`--none`: unload)\n"
        "- `/harness unload` (or `/harness reset`) — unload the active harness for this session and release its lock\n"
        "- `/harness default [<name>|--none]` — view, set, or clear this workspace's default harness\n"
        "- `/harness rename <old> <new>` — rename a workspace harness\n"
        "- `/harness delete <name>` — delete a workspace harness\n"
        "- `/harness save <name>` — save the active workspace harness into the global library\n"
        "- `/harness fork <source> <new-name>` — copy a workspace or library harness into this workspace"
    )


def register_plain(ctx: PluginContext) -> None:
    """Register the plain ``/harness`` command for non-TUI front ends."""
    switch = ctx.service(HARNESS, HarnessSwitch)
    choices = ctx.find(HARNESS_CHOICES, HarnessChoices)

    def run(context: PlainCommandContext) -> TextCommandResult | TurnCommandResult:
        word, rest = split_argument(context.argument)
        session_id = getattr(context.host, "session_id", "") if context.host is not None else ""
        if word == "gen" and context.host is not None and context.host.locked:
            return TextCommandResult(message=LOCKED)
        if not word:
            return TextCommandResult(message=_usage(switch))
        if word == "new":
            if not session_id:
                return TextCommandResult(
                    message="`/harness new` needs an active session, and this front end has none to name."
                )
            return TextCommandResult(
                message=library.new_harness(ctx.config, choices, session_id, rest, harness_on=switch.on)
            )
        if word == "gen":
            if not session_id:
                return TextCommandResult(
                    message="`/harness gen` needs an active session, and this front end has none to name."
                )
            requested_name, description = parse_gen_argument(rest)
            _, error = library.prepare_for_gen(ctx.config, choices, session_id, requested_name)
            if error is not None:
                return TextCommandResult(message=error)
            switch.on = True
            asked = description.strip()
            notification = ""
            if len(asked) > MAX_DESCRIPTION:
                lost = len(asked) - MAX_DESCRIPTION
                notification = (
                    f"Your description was cut at {MAX_DESCRIPTION} characters: the last {lost} "
                    f"{'character was' if lost == 1 else 'characters were'} not sent."
                )
            return TurnCommandResult(prompt=brief_for(description), shown=_shown(rest), notification=notification)
        if word in {"unload", "reset"}:
            if rest:
                return TextCommandResult(message=f"`/harness {word}` takes nothing after it.\n\n{_usage(switch)}")
            if not session_id:
                return TextCommandResult(
                    message=f"`/harness {word}` needs an active session, and this front end has none to name."
                )
            return TextCommandResult(message=library.unload_harness(choices, session_id, harness_on=switch.on))
        if word == "use":
            return TextCommandResult(
                message=library.use(ctx.config, choices, rest, harness_on=switch.on, session_id=session_id)
            )
        if word == "default":
            return TextCommandResult(message=library.default_harness(ctx.config, choices, rest, harness_on=switch.on))
        if word == "rename":
            return TextCommandResult(message=library.rename_harness(ctx.config, choices, session_id, rest))
        if word == "delete":
            return TextCommandResult(message=library.delete_harness(ctx.config, choices, session_id, rest))
        if word == "save":
            if not session_id:
                return TextCommandResult(
                    message="`/harness save` needs a session, and this front end has none to name."
                )
            return TextCommandResult(message=library.save(ctx.config, choices, session_id, rest))
        if word == "fork":
            return TextCommandResult(message=library.fork(ctx.config, choices, session_id, rest))
        return TextCommandResult(message=_usage(switch, tried=word))

    ctx.commands.register(
        "/harness",
        "workspace JIT harnesses: new, gen, use, unload, default, rename, delete, save, fork",
        run,
        when_busy="refuse",
        subcommands=SUBCOMMANDS,
    )

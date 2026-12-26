"""The terminal's ``/help`` command and its usage notes from loaded plugins."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from zettcode.plugin_api.commands import CommandResult
from zettcode.plugin_api.help import HELP, HelpService
from zettcode.plugin_api.plugin import TuiPlugin
from zettcode.tui import OPTION, SEPARATOR

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from zettcode.plugin_api import Command, CommandContext, PluginContext

KEY_HELP = "\n".join(
    (
        f"- **Input**: `Enter` send {SEPARATOR} `Shift-Enter` / `Alt-Enter` newline {SEPARATOR} `Ctrl-C` stop or clear",
        f"- **Transcript**: `Ctrl-T` thinking {SEPARATOR} `Ctrl-O` fold tools {SEPARATOR} `PgUp`/`PgDn` scroll "
        f"{SEPARATOR} `{OPTION.capitalize()}-\u2191/\u2193` jump to a message {SEPARATOR} `Ctrl-L` redraw {SEPARATOR} `Ctrl-D` exit",
        f"- **While busy**: `Enter` asks whether to steer or follow up; `{OPTION.capitalize()}-\u2191/\u2193` select a follow-up "
        f"{SEPARATOR} `\u2191/\u2193` move highlight {SEPARATOR} `{OPTION.capitalize()}-\u2191/\u2193` reorder "
        f"{SEPARATOR} `Enter` edit {SEPARATOR} `Del` remove {SEPARATOR} `Esc` done",
        f"- **Sidebar**: `Shift-Tab` focus {SEPARATOR} `Ctrl-\\` toggle (Click fold/open, Click [+] new, Drag edge resize) "
        f"{SEPARATOR} `Ctrl-X k` quick switch {SEPARATOR} `Ctrl-X n` new {SEPARATOR} `Ctrl-X !` next alert "
        f"{SEPARATOR} `Ctrl-X [/]` prev/next",
        f"- **Sidebar focus**: `\u2191/\u2193` move {SEPARATOR} `\u2190/\u2192` fold/open {SEPARATOR} `c` fold workspace "
        f"{SEPARATOR} `a` fold all {SEPARATOR} `i` rename {SEPARATOR} `Enter` open {SEPARATOR} `n` new "
        f"{SEPARATOR} `p` pin {SEPARATOR} `x` hide {SEPARATOR} `[/]` size",
        "- **Customize**: run `/keybinds` to inspect or customize keyboard shortcuts.",
    )
)


def help_text(commands: Sequence[Command], notes: Mapping[str, Sequence[str]] | None = None) -> str:
    """Render the current command table, with any accepted notes under their commands."""
    rows = ["**Commands**"]
    for command in commands:
        rows.append(f"- `{command.name}` — {command.description} (`{command.type}`)")
        if notes:
            for note in notes.get(command.name, ()):
                rows.extend(("", *(f"  {line}" if line else "" for line in note.splitlines())))
    return "\n".join([*rows, "", "**Keys**", KEY_HELP])


class _HelpNotes(HelpService):
    def __init__(self) -> None:
        self.notes: dict[str, list[str]] = defaultdict(list)

    def add(self, ctx: PluginContext, command: str, text: str) -> None:
        if ctx.tui is None:
            raise ValueError("Help notes require a terminal plugin context")
        ctx.tui.register_help(command, text)

    def merge(self, notes: tuple[tuple[str, str], ...]) -> None:
        for command, text in notes:
            if text not in self.notes[command]:
                self.notes[command].append(text)


class HelpCommand(TuiPlugin):
    """The available slash commands, their usage notes, and the terminal's keys."""

    name = HELP
    description = "Command help and keyboard shortcuts"

    def activate(self, ctx: PluginContext) -> None:
        """Expose the help service and register a command safe beside a running request."""
        if ctx.tui is None:
            return
        service = _HelpNotes()
        ctx.provide(HELP, service)

        async def help_command(context: CommandContext) -> CommandResult:
            return CommandResult(message=help_text(context.require_host().commands, service.notes))

        ctx.tui.register_command("help", "show the commands and the keys", help_command, when_busy="now")

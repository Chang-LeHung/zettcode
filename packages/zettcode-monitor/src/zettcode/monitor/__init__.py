"""``/monitor``: record each model call of a session, and export the record as an HTML report.

A terminal gets a panel with the recording and image switches and the export action; a process with no screen gets the
same name and the words ``on``/``off``/``images on|off``/``export``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.plugin_api import (
    CommandContext,
    CommandHost,
    CommandResult,
    CommandUi,
    PlainCommandContext,
    PluginContext,
    Subcommand,
    TextCommandResult,
    TuiPlugin,
)

from .recorder import MonitorExtension, default_root
from .report import render_report, write_report

if TYPE_CHECKING:
    from zettcode.plugin_api import Widget

#: The one place the version is written; ``pyproject.toml`` reads it from here.
__version__ = "0.7.0"

__all__ = ["MonitorExtension", "MonitorPlugin", "__version__", "render_report"]


def _calls(count: int) -> str:
    return f"{count} call{'' if count == 1 else 's'}"


#: The words the screenless `/monitor` takes. `images` needs the word after it; the others say everything.
SUBCOMMANDS: tuple[Subcommand, ...] = (
    Subcommand("on", "record each model call"),
    Subcommand("off", "stop recording"),
    Subcommand("images", "include pictures in the report", needs_more=True),
    Subcommand("export", "write the report into the workspace"),
)


class MonitorPlugin(TuiPlugin):
    """Registers the recorder as an agent extension and the ``/monitor`` command.

    A terminal gets the panel; a process with no screen gets the same name as a plain command, with the switches and
    the export as words. Both read the one extension, so a recording started in one front end is there for the other.
    """

    name = "monitor"
    description = "Every model call, exported as HTML"

    def __init__(self, root: Path | None = None) -> None:
        self.extension = MonitorExtension(root if root is not None else default_root())

    def activate(self, ctx: PluginContext) -> None:
        ctx.agent.register_extension(self.extension)
        if ctx.tui is None:
            ctx.commands.register(
                "/monitor",
                "record every model call: /monitor [on|off|images on|off|export]",
                self.plain_monitor,
                when_busy="now",
                subcommands=SUBCOMMANDS,
            )
            return
        ctx.tui.register_command(
            "monitor",
            "record every model call: opens a panel with recording, images and export",
            self.monitor,
            when_busy="now",
        )

    def export(self, session_id: str, workspace: Path) -> tuple[int, Path]:
        """Write the report of a session into the workspace; return how many calls it holds and where it went.

        Raises:
            ValueError: Nothing has been recorded yet.
        """
        calls = self.extension.calls(session_id)
        if not calls:
            raise ValueError("Nothing recorded yet. Turn recording on, then send a request.")
        target = workspace / f"zettcode-monitor-{session_id[:8]}.html"
        page = render_report(session_id, calls, workspace=str(workspace))
        return len(calls), write_report(target, page)

    async def plain_monitor(self, context: PlainCommandContext) -> TextCommandResult:
        """``/monitor`` with no screen: report, switch recording or images, or export the report."""
        host = context.host
        if host is None:
            return TextCommandResult(notification="This front end cannot do that; run it in the terminal or server.")
        session_id = host.session_id
        workspace = host.workspace
        word, _, rest = context.argument.strip().partition(" ")
        word = word.lower()
        if not word:
            return TextCommandResult(
                message=(
                    f"Monitor is **{'on' if self.extension.enabled(session_id) else 'off'}**; images are "
                    f"**{'on' if self.extension.images(session_id) else 'off'}**; "
                    f"{_calls(self.extension.count(session_id))} recorded.\n\n"
                    "- `/monitor on|off` — record model calls\n"
                    "- `/monitor images on|off` — include pictures in the report\n"
                    "- `/monitor export` — write the report into the workspace"
                )
            )
        if word in {"on", "off"}:
            self.extension.set_enabled(session_id, word == "on")
            return TextCommandResult(notification=f"Monitor recording is {word}.")
        if word == "images":
            choice = rest.strip().lower()
            if choice not in {"on", "off"}:
                return TextCommandResult(notification="Use /monitor images on or /monitor images off.")
            self.extension.set_images(session_id, choice == "on")
            return TextCommandResult(notification=f"Monitor images are {choice}.")
        if word == "export":
            try:
                count, written = await asyncio.to_thread(self.export, session_id, workspace)
            except ValueError as error:
                return TextCommandResult(notification=str(error))
            return TextCommandResult(
                message=f"Exported {_calls(count)} to `{written}`.",
                notification="Monitor exported",
            )
        return TextCommandResult(notification="Use /monitor on|off|images on|off|export.")

    async def monitor(self, context: CommandContext) -> CommandResult:
        """Open the panel; whatever follows the command is ignored."""
        host = context.require_host()
        session_id = host.agent.session_id
        if not session_id:
            raise ValueError("Send a message first before enabling /monitor for this session.")
        return CommandResult(widget=self.panel(host, context.ui, session_id, Path(host.agent.workspace)))

    def panel(self, host: CommandHost, ui: CommandUi, session_id: str, workspace: Path) -> Widget:
        """Return the bottom panel for one session, its switches where the session's state has them now."""
        from zettcode.plugin_api import bottom_panel

        from .panel import ROWS, MonitorPage

        def export() -> str:
            count, written = self.export(session_id, workspace)
            return f"Exported {_calls(count)} to {written}"

        def apply(recording: bool, images: bool) -> None:
            self.extension.set_enabled(session_id, recording)
            self.extension.set_images(session_id, images)

        def done(said: str, exported: bool) -> None:
            # An export names a path worth keeping in the conversation; a saved setting is a passing remark.
            ui.notice(said) if exported else ui.notify(said)

        page = MonitorPage(
            recording=self.extension.enabled(session_id),
            images=self.extension.images(session_id),
            count=lambda: self.extension.count(session_id),
            on_apply=apply,
            on_export=export,
            on_close=host.close_page,
            on_done=done,
        )
        return bottom_panel(page, rows=ROWS)

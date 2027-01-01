"""The slash commands that act on the application, written as ordinary plugins.

``/resume``, ``/model`` and the rest used to be methods of the shell. They are plugins now, for
the reason the shell's rows and the agent's extensions are: the shell asks the loaded plugins for what to show and
does not know which of it is its own, and a plugin that wants a command of this kind finds the way already laid.

A command that acts on the application is handed the shell through the context it runs with
(:meth:`~zettcode.plugin_api.commands.CommandContext.require_host`), typed as the narrow
:class:`~zettcode.plugin_api.commands.CommandHost` and not as the shell itself, so a plugin of anybody's can do what these
do without importing it. The words a command's completion menu offers are asked for before any command runs, so they
read the shell through :class:`~zettcode.plugin_api.host.HostLink` instead, which the shell attaches itself to.

What stays in the shell is what cannot be written against that interface yet: the commands that preview as they are
walked (``/theme``, ``/pet``) and the panels that edit a form of their own (``/config``, ``/statusline``,
``/self-compact``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from zettcode.config import ZettCodeConfig
from zettcode.engine.plugins import PluginEntry, applied, catalog
from zettcode.engine.plugins import set_many as switch_plugins
from zettcode.engine.plugins.context import PluginContext
from zettcode.paths import DEFAULT_COMMAND_HISTORY
from zettcode.plugin_api.commands import (
    CommandContext,
    CommandHost,
    CommandResult,
    Subcommand,
    subcommand_words,
)
from zettcode.plugin_api.host import HOST_LINK, HostLink
from zettcode.plugin_api.panels import bottom_panel
from zettcode.plugin_api.plugin import TuiPlugin, require_tui
from zettcode.sdk.errors import COMMAND_ERRORS
from zettcode.tui import Widget

#: Rows the picker panels take from the bottom of the screen: the title, the list, and the footer hint. The
#: handler owns the number; nothing in the framework reads it.
PICKER_ROWS = 14

#: Rows the ``/resume`` panel asks for: the picker, plus the two the boxed search field costs, so a screen tall
#: enough for them shows as many sessions as any other picker. A shorter screen caps the panel to its height, and
#: the list gives those two rows up with the box rather than being cut.
RESUME_ROWS = PICKER_ROWS + 2

#: Sessions the ``/resume`` panel lists.
RESUME_LIMIT = 20

#: One-line note per shell-permission level, shown next to its name in the menu. They say what happens to a command,
#: because the names alone do not: `safe` in particular is a promise about what a command can do, not about what it
#: can read.
PERMISSION_NOTES = {
    "deny": "no shell commands run; the model is told and carries on without",
    "ask": "each command waits for your answer (the default)",
    "safe": "every command runs in a sandbox: writes only the workspace and /tmp, no network",
    "full": "every command runs with your own access, without asking",
}

#: One-line note per reasoning level, shown next to its name in the menu.
EFFORT_NOTES = {
    "off": "no deliberate reasoning",
    "minimal": "a token of thought, fastest",
    "low": "quick answers",
    "medium": "the default balance",
    "high": "more thought on hard problems",
    "xhigh": "a long think on hard problems",
    "max": "the highest budget the provider takes",
    "ultra": "above max; a provider maps it down when it must",
}


def _panel(page: Widget, *, rows: int = PICKER_ROWS) -> Widget:
    """Wrap one picker in the bottom panel these commands share."""
    return bottom_panel(page, rows=rows)


def _switched(written: dict[str, bool]) -> str:
    """Return the switches a panel wrote, as one line: ``a, b will be off; c will be on``."""
    on = [name for name, enabled in written.items() if enabled]
    off = [name for name, enabled in written.items() if not enabled]
    return "; ".join(f"{', '.join(names)} will be {state}" for names, state in ((on, "on"), (off, "off")) if names)


# -- the session ----------------------------------------------------------------------------------


class SessionCommands(TuiPlugin):
    """``/resume``, ``/continue``, ``/fork``, ``/rewind`` and ``/title``: sessions and their branches."""

    name = "session-commands"
    description = "resume, continue, fork, rewind and title"
    tips = (
        "/resume opens an earlier session; /fork starts a new one; /rewind selects a message to branch or edit.",
        "/title names this session; /export writes it to a standalone HTML file.",
        "Press Esc to stop a request; /continue picks it up again where it left off.",
    )

    def activate(self, ctx: PluginContext) -> None:
        """Register the session commands."""
        tui = require_tui(ctx)
        tui.register_command("resume", "resume a session: /resume opens a panel, or /resume <id>", self.resume)
        tui.register_command("continue", "carry on a request that was cut short", self.continue_)
        tui.register_command("fork", "carry this conversation into a new session", self.fork)
        tui.register_command("rewind", "branch or edit a past message: /rewind opens a panel", self.rewind)
        tui.register_command("title", "name this session: /title <name>", self.title, when_busy="now")

    async def resume(self, context: CommandContext) -> CommandResult:
        """Open the stored sessions with what each holds, or resume the one named in the argument.

        The shell opens the chosen session; the SDK reads both stores and supplies totals for the native rows.
        A store whose totals cannot be read still lists its sessions, only without the figures.
        """
        host = context.require_host()
        if context.argument:
            await host.resume_session(context.argument, allow_foreground=True)
            return CommandResult(notification=f"resumed session {context.argument[:8]}", relayout=True)
        from zettcode.sdk.external_session import ForegroundSessionInfo, list_foreground_sessions
        from zettcode.sdk.harnesses import external_backends

        from .sessions_page import SessionsPage

        def read_external() -> list[ForegroundSessionInfo]:
            rows = list_foreground_sessions(host.client.workspace, limit=RESUME_LIMIT)
            if rows:
                external_backends()  # Warm the label catalog off the UI loop, without opening an adapter.
            return rows

        native, external = await asyncio.gather(
            host.client.sessions.list(limit=RESUME_LIMIT),
            asyncio.to_thread(read_external),
        )
        sessions = sorted([*native, *external], key=lambda session: session.updated_at, reverse=True)[:RESUME_LIMIT]
        if not sessions:
            return CommandResult(message="No persisted sessions.")

        def _consume_exception(task: asyncio.Task[object]) -> None:
            if not task.cancelled():
                task.exception()

        native_ids = [session.id for session in sessions if not isinstance(session, ForegroundSessionInfo)]
        stats: dict[str, object] | None = {} if not native_ids else None
        pending_stats: asyncio.Task[object] | None = None
        if native_ids:
            stats_task: asyncio.Task[object] = asyncio.create_task(host.client.session_stats(native_ids))
            stats_task.add_done_callback(_consume_exception)
            done, _ = await asyncio.wait({stats_task}, timeout=0.06)
            if stats_task in done:
                try:
                    found = stats_task.result()
                    stats = {item.id: item for item in found}  # type: ignore[attr-defined]
                except Exception as error:  # noqa: BLE001 - the figures are a courtesy; a list without them is still a list
                    context.ui.notice(f"Session totals unavailable: {error}")
                    stats = None
            else:
                stats = None
                pending_stats = stats_task
        page = SessionsPage(
            sessions,
            stats=stats,  # type: ignore[arg-type]
            on_select=lambda session_id: host.select_session(session_id, allow_foreground=True),
            on_cancel=host.close_page,
        )
        if pending_stats is not None:

            async def _fill_stats() -> None:
                try:
                    found_later = await pending_stats
                except asyncio.CancelledError:
                    return
                except Exception as error:  # noqa: BLE001
                    if not page._closed:
                        context.ui.notice(f"Session totals unavailable: {error}")
                    return
                page.set_stats({item.id: item for item in found_later})  # type: ignore[attr-defined]

            page.attach_stats_loader(asyncio.create_task(_fill_stats()), pending_stats)
        return CommandResult(widget=_panel(page, rows=RESUME_ROWS))

    async def continue_(self, context: CommandContext) -> CommandResult:
        """Carry on the request that was interrupted \u2014 stopped, cut off, failed \u2014 from where it stopped.

        ``/resume`` opens an earlier *session*; this picks up the *request* that did not finish in this one. Having
        nothing to continue is not an error: the reader is told why (the last request finished; the model declined
        and would again; the context window is full), which is the useful part of asking.
        """
        host = context.require_host()
        host.agent.require_session()
        await host.run_continue()
        return CommandResult()

    async def fork(self, context: CommandContext) -> CommandResult:
        """Copy what this conversation carries into a new session and continue there.

        The copy lands in a session of its own so the reader can take a different direction without losing the
        conversation that got them here, which stays where it is: nothing about the session being left is written.
        """
        # The line the fork leaves in the conversation is the report: it names the session, and both commands that
        # reopen it. A toast above the composer would be the same news twice, in less detail.
        await context.require_host().fork_session()
        return CommandResult(relayout=True)

    async def rewind(self, context: CommandContext) -> CommandResult:
        """Select an earlier position within the same stored tree, keeping old branches."""
        host = context.require_host()
        if context.argument:
            return CommandResult(message="Use /rewind without arguments to open the prompt picker.")
        from .rewind import RewindPage, is_rewind_prompt

        session = host.client.session
        recent = await session.nodes_page()
        nodes = [node for node in recent.nodes if is_rewind_prompt(node)]
        # Never scan the entire history just to open the picker. An empty filtered
        # page may still have a cursor; Up can continue from it after opening.
        for _ in range(2):
            if recent.cursor is None or nodes:
                break
            recent = await session.nodes_page(cursor=recent.cursor)
            nodes[0:0] = [node for node in recent.nodes if is_rewind_prompt(node)]
        if recent.cursor is None and not nodes:
            return CommandResult(message="No user prompts to rewind to.")

        async def earlier(cursor):
            return await session.nodes_page(cursor=cursor)

        def select(message_id: str) -> None:
            from .rewind import select_prompt

            if host.client.session.id == session.id:
                host.run_operation("rewind", lambda: select_prompt(host, session, message_id))
            else:
                host.close_page()

        page = RewindPage(nodes, cursor=recent.cursor, load_more=earlier, on_select=select, on_cancel=host.close_page)
        return CommandResult(widget=_panel(page))

    async def title(self, context: CommandContext) -> CommandResult:
        """Rename the active session, or report the name it already has.

        The name lives in the session metadata beside the title the agent summarizes, so `/resume` shows it and a
        later automatic naming step leaves it alone.
        """
        host = context.require_host()
        if not context.argument:
            current = host.session_title
            if current is None:
                return CommandResult(message="This session has no title yet. Use `/title <name>`.")
            return CommandResult(message=f"Title: **{current}**")
        try:
            renamed = await host.rename_session(context.argument)
        except COMMAND_ERRORS as error:
            return CommandResult(message=str(error))
        return CommandResult(notification=f"renamed to {renamed}", relayout=True)


# -- the model ------------------------------------------------------------------------------------


def model_words(host: CommandHost | None) -> tuple[Subcommand, ...]:
    """Offer the configured models by the name ``/model`` accepts.

    A name two entries share is left out (``/model`` refuses it as ambiguous). A name with a space in it stays: the
    command takes everything after it as the name, so ``/model DeepSeek V4.1 Flash`` runs, and a plugin's model is
    named that way as often as not — leaving it out hid it from the menu while the picker showed it. The line beside
    it says where the model came from and which protocol it speaks, because two entries can share a model id and
    the name alone tells neither. Before there is a shell there is nothing to offer.
    """
    if host is None:
        return ()
    models = host.client.models
    shown = [model.display_model or model.model for model in models]
    return tuple(
        Subcommand(
            name,
            f"using ZettCode harness · {'plugin ' + model.provider if model.provider is not None else 'file'} "
            f"· {model.api} · {model.model}",
        )
        for name, model in zip(shown, models, strict=True)
        if shown.count(name) == 1
    )


def permission_words(host: CommandHost | None) -> tuple[Subcommand, ...]:
    """Offer the four levels strictest first, each with what it does to a command and a mark on the one in force."""
    if host is None:
        return ()
    return subcommand_words(host.client.permissions, PERMISSION_NOTES, host.client.permission)


class ModelCommands(TuiPlugin):
    """``/model``, ``/effort`` and ``/permission``: what the next request runs on and how far it may go."""

    name = "model-commands"
    description = "model, effort and permission"
    tips = (
        "/effort <level> sets how much the model reasons before it answers.",
        "/permission changes how much of the shell may run without asking, even in the middle of a request.",
        "/model changes the model for the next request, and /config adds or removes models.",
        "zettcode --full skips every shell question and the sandbox for that run; /permission can change it later.",
    )

    def activate(self, ctx: PluginContext) -> None:
        """Register the commands; the ones that are a choice among words read the shell for those words."""
        tui = require_tui(ctx)
        # A container built by hand has no link to follow; the menus then offer no words, and the commands still run.
        link = ctx.find(HOST_LINK, HostLink) or HostLink()
        tui.register_command(
            "model",
            "choose a model: /model opens a panel, or /model <name>",
            self.model,
            when_busy="now",
            subcommands=lambda: model_words(link.host),
        )
        tui.register_command(
            "effort",
            "how much the model reasons: /effort opens a panel, or /effort <level>",
            self.effort,
            when_busy="now",
        )
        tui.register_command(
            "permission",
            "how much of the shell may run unasked: /permission safe",
            self.permission,
            when_busy="now",
            subcommands=lambda: permission_words(link.host),
        )

    async def model(self, context: CommandContext) -> CommandResult:
        """Open the model picker, or switch directly to a named model.

        The picker is a widget, so the command needs the shell: the agent owns the models, the shell owns the
        widget that chooses between them. A machine with nothing to pick has no model at all, so the command points
        at the one that adds the first entry instead of opening an empty list.

        It runs beside a request rather than waiting for it: the request in flight was handed its provider when it
        started and is not sent again, so the model under it does not change, and everything that runs after it —
        the next turn, a side question, a compaction — is built from the one chosen here. Choosing a model also
        moves the point the conversation is compacted at, because that is the new model's window, and a compaction
        the new window asks for sooner is a request of its own, not a change to the one running.
        """
        host = context.require_host()
        if host.client.active_model is None and not host.client.models:
            return CommandResult(message="No model is configured yet \u2014 `/config` adds the first one.")
        if context.argument:
            host.change_model(context.argument)
            return CommandResult(relayout=True)
        from zettcode.plugin_api.model_page import ModelPage

        page = ModelPage(host.client, on_select=host.select_model, on_cancel=host.close_page)
        return CommandResult(widget=_panel(page))

    async def effort(self, context: CommandContext) -> CommandResult:
        """Switch straight to a named level, or open the panel with a knob on a rail.

        The levels are the runtime's own, so the panel lists what the provider adapters can actually send rather
        than a hand-written list. The arrow keys only slide the knob; Enter applies the level under it, which is
        when the header plays its gauge and the transcript says so. Escape applies nothing. A machine with no
        model has no levels to list — the panel would be a rail with nothing on it — so the command says where the
        model goes instead.
        """
        host = context.require_host()
        if host.client.active_model is None:
            if host.client.models:
                message = "No model is chosen yet \u2014 `/model` picks one; `/effort` sets the level it reasons at."
            else:
                message = (
                    "No model is configured yet \u2014 `/config` adds one; `/effort` sets the level it reasons at."
                )
            return CommandResult(message=message)
        if context.argument:
            try:
                host.change_effort(context.argument)
            except ValueError as error:
                return CommandResult(message=str(error))
            return CommandResult(relayout=True)

        from zettcode.plugin_api.effort_page import EFFORT_ROWS, EffortPage

        def select(level: str) -> None:
            # The page goes first so the header's gauge is visible to the reader while it plays.
            host.close_page()
            try:
                host.change_effort(level)
            except ValueError as error:
                host.transcript.error(str(error))

        page = EffortPage(
            host.client.efforts,
            host.client.effort,
            notes=EFFORT_NOTES,
            on_select=select,
            on_cancel=host.close_page,
        )
        return CommandResult(widget=bottom_panel(page, rows=EFFORT_ROWS))

    async def permission(self, context: CommandContext) -> CommandResult:
        """Set a named level straight away, or open the menu of the levels.

        The menu lists the four levels strictest first, and each says what happens to a command rather than what
        the level is called. The level governs the shell tool only; the file and MCP tools are not behind a prompt
        in this application, so nobody should read ``deny`` as a read-only mode for the workspace.
        """
        host = context.require_host()
        if context.argument:
            try:
                host.change_permission(context.argument)
            except ValueError as error:
                return CommandResult(message=str(error))
            return CommandResult(relayout=True)
        host.offer("/permission")
        return CommandResult()


# -- asking, and leaving ----------------------------------------------------------------------------


class SideQuestion(TuiPlugin):
    """``/btw``: a question that does not join the conversation."""

    name = "side-question-command"
    description = "btw"
    tips = ("/btw <question> is answered on the side and never joins the conversation.",)

    def activate(self, ctx: PluginContext) -> None:
        """Register ``/btw`` so it can start beside a reply in flight."""
        tui = require_tui(ctx)
        tui.register_command(
            "btw",
            "ask something that will not join the conversation: /btw <question>",
            self.btw,
            # How a reader asks about what is on screen while it is still arriving.
            when_busy="now",
            background=True,
            external_visible=True,
        )

    async def btw(self, context: CommandContext) -> CommandResult:
        """Start an answer in the side panel without taking the conversation's turn slot."""
        host = context.require_host()
        ext_snap = getattr(host, "external_context_snapshot", None)
        if not (callable(ext_snap) and ext_snap() is not None):
            host.agent.require_session()
        await host.run_side_question(context.argument, draft=context.draft)
        return CommandResult()


class BashCommand(TuiPlugin):
    """``/bash``: a full-screen command line over the workspace.

    ``/bash`` opens it empty and ``/bash <command>`` opens it already running that command. It is the reader's
    own shell run by the reader's own hand, so it asks no permission and shows nothing to the model; what it prints
    stays on its screen and is gone when the page closes.

    Args:
        history_file: Where the commands typed in the panel are kept; ``~/.zettcode/command_history`` by default.
    """

    name = "bash-command"
    description = "a shell panel"
    tips = (
        "/bash opens a full-screen command line: your shell's history, Tab completion, and coloured output.",
        "In /bash, Tab completes git subcommands and branches, and Ctrl-C stops a running command.",
    )

    def __init__(self, history_file: Path | None = None) -> None:
        self.history_file = history_file

    def activate(self, ctx: PluginContext) -> None:
        """Register ``/bash``; it neither reads nor writes the session, so it may open beside a request."""
        tui = require_tui(ctx)
        tui.register_command(
            "bash",
            "run commands in a full-screen shell: /bash opens a panel, or /bash <command>",
            self.bash,
            when_busy="now",
        )

    async def bash(self, context: CommandContext) -> CommandResult:
        """Open the panel in the workspace, with the history of the reader's shells for Up and Tab."""
        from .bash_page import BashPage
        from .commandline import CommandHistory, CommandRunner

        host = context.require_host()
        history = CommandHistory(self.history_file or DEFAULT_COMMAND_HISTORY)
        # A shell history can be megabytes; reading it is not the event loop's to wait for.
        entries = await asyncio.to_thread(history.load)
        runner = CommandRunner(host.client.workspace)
        page = BashPage(runner, history, entries, on_close=host.close_page, initial=context.argument)
        return CommandResult(widget=page)


class PluginCommand(TuiPlugin):
    """``/plugins``: what loaded, what failed, and which plugins the next start will leave out."""

    name = "plugins-command"
    description = "plugin news and switches"
    tips = (
        "A plugin is a Python package: install it and ZettCode gains its commands, tools, themes or pets.",
        "zettcode plugin install owner/repo adds a plugin; restart ZettCode to load it.",
        'Memory is off by default; [plugins] enable = ["memory"] turns it on.',
    )

    def activate(self, ctx: PluginContext) -> None:
        """Register ``/plugins``."""
        tui = require_tui(ctx)

        async def handler(context: CommandContext) -> CommandResult:
            return await self.plugins(context)

        tui.register_command(
            "plugins",
            "switch plugins on or off: /plugins opens a panel, or /plugins [disable|enable] <name>",
            handler,
            when_busy="now",
        )

    async def plugins(self, context: CommandContext) -> CommandResult:
        """Open the page of switches, or record one switch the next start will honour.

        Without an argument this is a page: every plugin there is, numbered, with the rows a reader can switch first
        and the fixed ones after them; typing narrows it to a name, a distribution or what a plugin adds. Enter writes
        every change down in one go and Escape writes nothing, because the switch is not a setting this session reads
        again — what it decides is what the *next* start does.

        The settings are read from the runtime now rather than from the activation: a switch this session already wrote
        is a new configuration object, and a page that opened with the old one would show the switch where it was.
        """
        config = context.require_host().agent.runtime.config
        argument = context.argument.strip()
        if not argument:
            entries = await asyncio.to_thread(catalog, config, context.require_host().agent.runtime.plugins)
            return CommandResult(widget=self._page(context, config, entries=entries))

        verb, _, name = argument.partition(" ")
        name = name.strip()
        if verb not in ("disable", "enable") or not name:
            raise ValueError("Usage: /plugins [disable|enable] <name>")
        written, problems = self._write(context, config, {name: verb == "enable"})
        if problems:
            raise ValueError(problems[0])
        state = "off" if verb == "disable" else "on"
        return CommandResult(
            notification=f"{name} will be {state} from the next start",
            message=f"`{name}` is {state} for the next start; this session keeps the plugins it loaded.",
        )

    def _page(
        self,
        context: CommandContext,
        config: ZettCodeConfig,
        *,
        entries: tuple[PluginEntry, ...] | None = None,
    ) -> Widget:
        """Return the page of switches, which writes what it can and closes itself when Enter is pressed."""
        from .plugins_page import PluginRow, PluginsPage

        resolved = entries if entries is not None else catalog(config, context.require_host().agent.runtime.plugins)

        def apply(changes: dict[str, bool]) -> None:
            host = context.require_host()
            if not changes:
                host.close_page()
                return
            written, problems = self._write(context, config, changes)
            for problem in problems:
                host.transcript.error(problem)
            if problems:
                return
            host.close_page()
            said = _switched(written)
            if said:
                host.transcript.notice(f"{said} from the next start; this session keeps the plugins it loaded.")

        return PluginsPage(
            [
                PluginRow(
                    entry.name,
                    entry.origin,
                    entry.required,
                    entry.enabled,
                    entry.failure,
                    entry.setting,
                    entry.switchable,
                    entry.why,
                    entry.note,
                    entry.description,
                )
                for entry in resolved
            ],
            on_apply=apply,
            on_cancel=context.require_host().close_page,
        )

    def _write(
        self, context: CommandContext, config: ZettCodeConfig, changes: dict[str, bool]
    ) -> tuple[dict[str, bool], list[str]]:
        """Write every switch down; return the ones written and the message for each that could not be.

        A plugin compiled into the program is switched by a configuration key, and the running configuration takes the
        new value too, so the next `/plugins` shows what was chosen even though this process keeps what it loaded.
        """
        runtime = context.require_host().agent.runtime
        try:
            written, keys, problems = switch_plugins(config, changes, bundle=runtime.plugins)
        except ValueError as error:
            # The configuration file could not be written.
            return {}, [str(error)]
        for setting, enabled in keys:
            runtime.config = applied(runtime.config, setting, enabled)
        from zettcode.engine.plugins.switches import applied_installed

        by_setting = {plugin.origin or plugin.name for plugin in runtime.plugins.plugins if plugin.setting is not None}
        # A setting plugin turned on may also have had a disable line cleared; turned off, only its key is written.
        installed = {name: enabled for name, enabled in written.items() if name not in by_setting or enabled}
        if installed:
            # A plugin that is off until `[plugins] enable` names it is turned on by a line, not by the absence of
            # one; the running settings object follows what the file says.
            runtime.config = applied_installed(
                runtime.config, installed, by_default=set(runtime.plugins.default_off) & set(installed)
            )
        return written, problems


class ShellControl(TuiPlugin):
    """``/clear``, ``/quit`` and ``/exit``."""

    name = "shell-control"
    description = "clear and quit"

    def activate(self, ctx: PluginContext) -> None:
        """Register the three commands; leaving does not wait for the answer."""
        tui = require_tui(ctx)
        tui.register_command("clear", "clear the transcript", self.clear)
        tui.register_command("quit", "exit", self.quit, when_busy="now")
        tui.register_command("exit", "exit, same as /quit", self.quit, when_busy="now")

    async def clear(self, context: CommandContext) -> CommandResult:
        """Clear visible conversation entries."""
        context.require_host().transcript.clear()
        return CommandResult()

    async def quit(self, context: CommandContext) -> CommandResult:
        """Exit the terminal application."""
        context.require_host().quit()
        return CommandResult()

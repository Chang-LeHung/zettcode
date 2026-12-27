"""The shell's own slash commands: the ones that preview as they are walked or edit a form of their own.

They live outside :class:`~zettcode.app.ui.app.ZettCodeApp` so that class stays
the wiring \u2014 widget tree, keymap, pages \u2014 rather than the command set. Every
handler is a method here, returns a
:class:`~zettcode.plugin_api.commands.CommandResult`, and never paints directly: the
shell applies the result (see ``ZettCodeApp._apply_result``).

The commands that only need the shell's narrow public surface (``/resume``, ``/model``, ``/context`` and the rest)
are built-in plugins instead, in :mod:`zettcode.commands.handlers`. What stays here is what cannot be written
against that surface yet: ``/theme`` and ``/pet`` call the shell's previews as the menu is walked, and ``/config``
and ``/statusline`` open panels that edit state the shell owns; self-compaction is a `/plugins` switch now.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from zettcode.config_edit import ConfigEditError
from zettcode.keybinds import KEYBIND_SPECS, KEYBIND_SPECS_BY_ACTION, format_keybind
from zettcode.plugin_api.commands import (
    BusyPolicy,
    Command,
    CommandContext,
    CommandProvider,
    CommandResult,
    Subcommand,
    subcommand_words,
)
from zettcode.presenters.statusline import NAMES, Part
from zettcode.wire import HARNESS_ZETTCODE

from .foreground import codex_workspace_write_supported
from .widgets import (
    KeybindsPage,
    PetPage,
    StatuslinePage,
    bottom_panel,
    keybinds_rows,
    pet_rows,
    statusline_rows,
)

#: One-line description per built-in palette, shown next to its name.
THEME_NOTES = {
    "dark": "green-leaning palette for dark terminals",
    "light": "green-leaning palette for light terminals",
}

#: What ``/config`` takes first, as its description lists them.
CONFIG_WORDS = (
    Subcommand("add", "add a model: its protocol, then what it needs", needs_more=True),
    Subcommand("remove", "remove a model by number or name", needs_more=True),
    Subcommand("list", "show the models in the file"),
)


def _missing_file(error: BaseException) -> bool:
    """Return whether a failed write failed because there is no file yet, however deeply the error was wrapped.

    The file editor raises ``ConfigEditError("… does not exist") from`` the ``FileNotFoundError``, and the SDK
    wraps that again in ``ConfigurationError``, so the cause is the only reliable part of the answer. Note what
    this cannot tell apart: a *read* of a missing file inside a directory that cannot be written also raises
    ``FileNotFoundError``, so the machine is promised a file that ``/config`` will then fail to write — with its
    own error, which is the one place that knows why.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, FileNotFoundError):
            return True
        current = current.__cause__ or current.__context__
    return False


if TYPE_CHECKING:  # pragma: no cover - only needed for the annotation
    from .app import ZettCodeApp


class ShellCommands(CommandProvider):
    """The commands the shell keeps for itself.

    It is one provider among several: the shell merges it with the built-in plugins' commands, the agent's and the
    installed plugins' through a registry, so every source of commands is the same shape and the first to claim a
    name wins.
    """

    def __init__(self, shell: ZettCodeApp) -> None:
        """Keep the shell the handlers act on; ``shell.app`` is its ``TuiApp``."""
        self.shell = shell

    @property
    def items(self) -> Sequence[Command]:
        """Return the shell's own commands, in the order ``/help`` lists them."""
        return (
            # ``when_busy="now"`` below is for what only looks at the session or sets something the
            # running request does not read again. What it touches while a request runs - the
            # transcript it writes into, the session, the window its compaction is sized to - stays
            # refused: /config edits, the plugins' /clear, /resume and /fork, and the agent's /new.
            # /compact and /export wait in the queue.
            Command(
                "/config",
                "add, change or remove models: /config opens a panel, or /config [add|remove|list]",
                "app",
                self.config,
                when_busy=self._config_busy_policy,
                subcommands=CONFIG_WORDS,
            ),
            Command(
                "/theme",
                "choose the palette: /theme <name> (the menu previews each)",
                "app",
                self.theme,
                when_busy="now",
                subcommands=self.theme_words,
                preview=self.shell.preview_theme,
            ),
            Command(
                "/pet",
                "choose the pet: /pet opens a panel, /pet <name> picks one",
                "app",
                self.pet,
                when_busy="now",
            ),
            Command(
                "/codex",
                "show or set the sandbox and collaboration mode before binding a Codex session",
                "app",
                self.codex,
                subcommands=self.codex_words,
            ),
            Command(
                "/inbox",
                "read and handle local inbox items: /inbox opens a panel",
                "app",
                self.inbox,
                when_busy="now",
            ),
            Command(
                "/tree",
                "browse active and historical sessions by parent: /tree opens a panel",
                "app",
                self.tree,
                when_busy="now",
            ),
            Command(
                "/statusline",
                "choose which parts of the header and status line show: /statusline opens a panel",
                "app",
                self.statusline,
                when_busy="now",
            ),
            Command(
                "/sidebar",
                "toggle the workspace sidebar or right panel: /sidebar [left | right]",
                "app",
                self.sidebar,
                when_busy="now",
                subcommands=lambda: (
                    Subcommand("left", "toggle the left workspace and bots sidebar"),
                    Subcommand("right", "toggle the right panel"),
                ),
            ),
            Command(
                "/keybinds",
                "inspect or customize shortcuts: /keybinds opens a panel, or /keybinds [<action> <key> | reset]",
                "app",
                self.keybinds,
                when_busy="now",
                subcommands=self.keybind_words,
            ),
        )

    def codex_words(self) -> tuple[Subcommand, ...]:
        """Offer sandbox and collaboration choices only for an unbound Codex draft."""
        shell = self.shell
        wb = getattr(shell, "_workbench", None)
        active = wb.active_session() if wb is not None else None
        if active is not None and not active.is_primary_local:
            if active.runtime_kind != "external" or active.harness_id != "codex" or active.session_id is not None:
                return ()
        elif (
            shell._foreground_choice is None or shell._foreground_choice.harness != "codex" or not shell._harness_draft
        ):
            return ()
        write_supported = codex_workspace_write_supported()
        words = [Subcommand("read-only", "use the read-only sandbox" if write_supported else "use read-only (default)")]
        if write_supported:
            words.append(Subcommand("workspace-write", "allow workspace writes; approve escalations for me (default)"))
        words.append(Subcommand("default", "use Default collaboration (no native questions)"))
        words.append(Subcommand("plan", "use Plan collaboration with local questions"))
        return tuple(words)

    async def codex(self, context: CommandContext) -> CommandResult:
        """Inspect the Codex binding, or change modes before it is created."""
        shell = self.shell
        wb = getattr(shell, "_workbench", None)
        active = wb.active_session() if wb is not None else None
        word = context.argument
        if active is not None and not active.is_primary_local:
            if active.runtime_kind != "external" or active.harness_id != "codex":
                raise ValueError("Select a Codex model with /model first.")
            if word:
                if active.session_id is not None:
                    raise ValueError("The Codex sandbox and collaboration mode are fixed for this session. Use /new.")
                if word in ("read-only", "workspace-write"):
                    if word == "workspace-write" and not codex_workspace_write_supported():
                        raise ValueError("Codex workspace-write requires a supported POSIX sandbox.")
                    active.workspace_write = word == "workspace-write"
                    active.driver = None
                elif word in ("default", "plan"):
                    active.collaboration_mode = "plan" if word == "plan" else "default"
                    active.driver = None
                else:
                    raise ValueError("Usage: /codex [read-only|workspace-write|default|plan]")
            sandbox = "workspace-write" if active.workspace_write else "read-only"
            return CommandResult(message=f"Codex: {sandbox} · {active.collaboration_mode.title()}", relayout=True)
        choice = shell._foreground_choice
        if choice is None or choice.harness != "codex":
            raise ValueError("Select a Codex model with /model first.")
        if word:
            if not shell._harness_draft:
                raise ValueError("The Codex sandbox and collaboration mode are fixed for this session. Use /new.")
            if word in ("read-only", "workspace-write"):
                if word == "workspace-write" and not codex_workspace_write_supported():
                    raise ValueError("Codex workspace-write requires a supported POSIX sandbox.")
                shell._foreground_workspace_write = word == "workspace-write"
                if word == "read-only":
                    retry, shell._foreground_retry_text = shell._foreground_retry_text, None
                    if retry is not None and not shell.composer.text:
                        shell.composer.set_text(retry)
            elif word in ("default", "plan"):
                shell._foreground_collaboration = "plan" if word == "plan" else "default"
            else:
                raise ValueError("Usage: /codex [read-only|workspace-write|default|plan]")
        sandbox = "workspace-write" if shell._foreground_workspace_write else "read-only"
        return CommandResult(message=f"Codex: {sandbox} · {shell._foreground_collaboration.title()}", relayout=True)

    def _offer(self, command: str) -> CommandResult:
        """Put the command and a space in the draft, which opens the menu of the words it takes.

        A command that is a choice among a few fixed words has no page of its own: the menu is the choice,
        so typing the bare command only moves the reader to it.
        """
        self.shell.offer(command)
        return CommandResult()

    def theme_words(self) -> tuple[Subcommand, ...]:
        """Offer every palette by name: the built-in ones, then the plugins' and the reader's own, with their notes."""
        catalog = self.shell.agent.themes
        notes = {**THEME_NOTES, **catalog.notes()}
        return subcommand_words(catalog.names(), notes, self.shell.app.theme.name)

    @staticmethod
    def _config_busy_policy(argument: str) -> BusyPolicy:
        return "now" if argument.partition(" ")[0] == "list" else "refuse"

    async def config(self, context: CommandContext) -> CommandResult:
        """Open the model list, or act on it from one line.

        With nothing after it the command opens the panel, which asks one question at a time and
        is the way to type a token without it being echoed. The words after it do the same job
        on one line: ``add`` takes whatever of a model's settings the line gives, and asks for the
        rest; ``remove`` takes a number or a name; ``list`` only shows. A refusal \u2014 a bad address, a
        file that cannot be edited \u2014 is the command's error and nothing is written.
        """
        word, _, rest = context.argument.partition(" ")
        shell = self.shell
        if not word:
            return CommandResult(widget=shell.config_page())
        if word == "list":
            return CommandResult(message=shell.config_listing())
        if word == "add":
            done = shell.config_add_from_line(rest)
            return CommandResult(notification=done, relayout=True) if done else CommandResult()
        if word == "remove":
            return CommandResult(notification=shell.config_remove_from_line(rest), relayout=True)
        raise ValueError("Usage: /config [add [--model ID] ... | remove <number|name> | list]")

    async def theme(self, context: CommandContext) -> CommandResult:
        """Switch straight to a named palette and remember it, or open the menu of them.

        The choice is written to ``[ui] theme`` in the config file so the next start opens in it. A file that
        cannot take the line does not undo the switch: the palette is on, and the reader is told it will not be
        there next time and why.
        """
        if not context.argument:
            return self._offer("/theme")
        name = context.argument.strip()
        self.shell.apply_theme(name)
        try:
            self.shell.agent.remember_theme(name)
        except ConfigEditError as error:
            self._unkept(f"theme {name}", error, applied=True)
            return CommandResult(relayout=True)
        return CommandResult(relayout=True, notification=f"theme {name} \u2014 remembered for next time")

    async def pet(self, context: CommandContext) -> CommandResult:
        """Open the panel of pets, or switch straight to a named one; either way the choice is remembered.

        The panel lists the pets with the marked one shown beside the list and over the conversation; Enter
        chooses and Escape puts the old one back. The choice is written to ``[ui] pet`` in the config file so the
        next start opens with it. A file that cannot take the line does not undo the switch: the pet is there,
        and the reader is told it will not be next time and why. A pet that is switched off in ``/statusline`` is
        still chosen, and the reader is told why nothing appeared. With no pet offered at all, either way, the reader
        is told that and why, instead of being shown a panel with nothing in it or an "unknown pet" for a name that
        could never exist.
        """
        shell = self.shell
        if not shell.agent.pets.names():
            # No plugin offers a pet: there is nothing to choose from, and a panel of no rows has nowhere for the mark
            # to stand. What the reader can do depends on why, so the config says which of the two it is.
            if shell.agent.pets_switched_off:
                return CommandResult(
                    message="The pets plugin is left out: remove `pets` from [plugins] disable, or set "
                    "[plugins] enabled = true, in the configuration file."
                )
            return CommandResult(message="No pets are installed. They come with the program: reinstall zettcode.")
        if not context.argument:

            def choose(name: str) -> None:
                shell.close_page()
                try:
                    shell.apply_pet(name)
                    shell.agent.remember_pet(name)
                except ConfigEditError as error:
                    # Before ValueError: the file editor's refusal is a ValueError too, and it is the one a
                    # machine with no file yet should hear about without the word "failure".
                    self._unkept(f"pet {name}", error, applied=True)
                    return
                except ValueError as error:
                    shell.transcript.error(str(error))
                    return
                shell.transcript.notice(self._pet_chosen(name))

            def cancel() -> None:
                shell.preview_pet(None)
                shell.close_page()

            catalog = shell.agent.pets
            page = PetPage(catalog, shell.pet.pet.name, on_move=shell.preview_pet, on_select=choose, on_cancel=cancel)
            return CommandResult(widget=bottom_panel(page, rows=pet_rows(len(catalog.names()), shell.app.height)))
        name = context.argument.strip()
        shell.apply_pet(name)
        try:
            shell.agent.remember_pet(name)
        except ConfigEditError as error:
            self._unkept(f"pet {name}", error, applied=True)
            return CommandResult(relayout=True)
        return CommandResult(relayout=True, notification=self._pet_chosen(name))

    def _pet_chosen(self, name: str) -> str:
        """Say which pet was chosen, and why nothing shows if the reader has switched the pet off."""
        if "pet" in self.shell.agent.statusline_hidden:
            return f"pet {name} \u2014 remembered, but the pet is hidden: /statusline show pet"
        return f"pet {name} \u2014 remembered for next time"

    def _unwritten_config(self, what: str, error: Exception, *, applied: bool) -> str | None:
        """Return the sentence for a setting the missing file could not keep, or ``None`` when it is another failure.

        A machine that has never been set up has no config file at all, and none of the commands that write one
        line creates it: a file holding a palette and no models is worse than none, and ``/config`` is what writes
        it. So on that machine the line names what brings the file rather than reporting a missing file as a
        failure, and the branch is chosen on *why* the write failed — a file that is not there, however deeply the
        error was wrapped — rather than on what the path looks like now.

        Args:
            what: The setting, as a noun phrase the sentence can start with ("theme nord", "the status line").
            error: What the write raised; anything not caused by a missing file is the caller's failure to report.
            applied: Whether the change is in force for this run. ``/theme`` and ``/pet`` apply before they write,
                so they are on now; the compaction default and the status line write first and are not, and their
                sentence must not claim a change the run does not have. ``/config`` writes the models, not this
                setting, so what it brings is the file the setting can be saved into.
        """
        if self.shell.model is not None or not _missing_file(error):
            return None
        path = self.shell.client.config_file
        if applied:
            return f"{what} is on for this run; it is kept for next time once `/config` writes {path}"
        return f"{what} is not saved; `/config` writes {path}, and it can be set again then"

    def _unkept(self, what: str, error: Exception, *, applied: bool) -> None:
        """Say what became of a setting the file could not keep: a notice on a fresh machine, else the failure.

        The failure follows ``applied`` for the same reason the fresh branch does: "will not be remembered" says
        the change is in force and only its memory failed, which is untrue of the pair that writes first.
        """
        unwritten = self._unwritten_config(what, error, applied=applied)
        if unwritten is not None:
            self.shell.transcript.notice(unwritten)
        elif applied:
            self.shell.transcript.error(f"{what} will not be remembered: {error}")
        else:
            self.shell.transcript.error(f"{what} is not saved: {error}")

    def _or_reason(self, what: str, error: Exception, *, applied: bool) -> str:
        """The sentence a command reports a failed setting with: the fresh machine's, or what became of it."""
        unwritten = self._unwritten_config(what, error, applied=applied)
        if unwritten is not None:
            return unwritten
        return f"{what} will not be remembered: {error}" if applied else f"{what} is not saved: {error}"

    async def inbox(self, context: CommandContext) -> CommandResult:
        """Open the operator inbox without sending its contents to the conversation."""
        if context.argument:
            raise ValueError("Usage: /inbox")
        return CommandResult(widget=await self.shell.operator_inbox_page())

    async def tree(self, context: CommandContext) -> CommandResult:
        """Open a read-only ancestry snapshot for the visible conversation."""
        import asyncio
        import math

        from zettcode.sdk.session_tree import TreeSession, TreeTelemetry, read_session_tree

        from .widgets.session_tree import SessionTreePage

        if context.argument:
            raise ValueError("Usage: /tree")
        shell = self.shell
        host = context.host
        config = shell.client.config

        def _wb_updated_at(wb: object, sid: str) -> float | None:
            if wb is None or getattr(wb, "session_id", None) != sid:
                return None
            stamp = getattr(wb, "last_activity_at", 0.0)
            return stamp if isinstance(stamp, (int, float)) and stamp > 0 and math.isfinite(stamp) else None

        local = None
        if host is not None and getattr(host, "is_remote", False):
            remote_session = host.client.session
            current_id = remote_session.id or None
            if current_id is not None:
                remote_model = host.client.active_model
                active_wb = shell._workbench.active_session() if shell._workbench is not None else None
                harness_name = (
                    (active_wb.harness_id or HARNESS_ZETTCODE)
                    if active_wb is not None and active_wb.runtime_kind == "external"
                    else HARNESS_ZETTCODE
                )
                ctx_tokens: int | None = None
                ctx_window: int | None = None
                if (
                    active_wb is not None
                    and active_wb.runtime_kind == "external"
                    and active_wb.external_usage is not None
                ):
                    ctx_tokens = active_wb.external_usage.context
                    ctx_window = active_wb.external_usage.window
                elif active_wb is not None and active_wb.usage.requests and active_wb.usage.context_tokens:
                    ctx_tokens = active_wb.usage.context_tokens
                    ctx_window = remote_model.context_window if remote_model is not None else None
                local = TreeSession(
                    session_id=current_id,
                    workspace=str(host.client.workspace),
                    harness=harness_name,
                    active=not remote_session.locked,
                    telemetry=TreeTelemetry(
                        model=(
                            remote_model.name
                            if remote_model is not None
                            else (active_wb.model if active_wb is not None else None)
                        ),
                        effort=(host.client.effort or None) if remote_model is not None else None,
                        context_tokens=ctx_tokens,
                        context_window=ctx_window,
                    )
                    if not remote_session.locked
                    else TreeTelemetry(),
                    updated_at=None if remote_session.locked else _wb_updated_at(active_wb, current_id),
                )
        elif shell.native_session_visible:
            session = shell.client.session
            current_id = session.id
            model = shell.model
            active_wb = shell._workbench.active_session() if shell._workbench is not None else None
            local = TreeSession(
                session_id=current_id,
                workspace=str(config.workspace),
                harness=HARNESS_ZETTCODE,
                active=not session.locked,
                telemetry=TreeTelemetry(
                    model=model.name if model is not None else None,
                    effort=(shell.client.effort or None) if model is not None else None,
                    context_tokens=shell.client.measured_context_tokens,
                    context_window=model.context_window if model is not None else None,
                    session_cache=shell.client.session_cache,
                )
                if not session.locked
                else TreeTelemetry(),
                updated_at=None if session.locked else _wb_updated_at(active_wb, current_id),
            )
        elif (foreground := shell.foreground_session) is not None:
            current_id = foreground.id
            active_wb = shell._workbench.active_session() if shell._workbench is not None else None
            local = TreeSession(
                session_id=current_id,
                workspace=str(foreground.workspace),
                harness=foreground.harness,
                active=True,
                telemetry=TreeTelemetry(model=foreground.model),
                updated_at=_wb_updated_at(active_wb, current_id),
            )
        else:
            current_id = None  # An external draft does not yet have its own session ID.
        snapshot = await asyncio.to_thread(read_session_tree, store=config.store, current_id=current_id, local=local)
        # An approval or question may have arrived while the snapshot was being read. Do not cover it.
        screens = shell.app.screens
        if next(screen for screen in reversed(screens) if screen.interactive) is not screens.base:
            shell.flash("Session tree not opened: another panel is open", level="info")
            return CommandResult()
        return CommandResult(widget=SessionTreePage(snapshot, on_cancel=shell.close_page))

    async def sidebar(self, context: CommandContext) -> CommandResult:
        """Toggle the left workspace/bots sidebar or the plugin-supplied right sidebar."""
        arg = context.argument.strip().lower()
        if arg in ("", "left"):
            self.shell._toggle_sidebar()
        elif arg == "right":
            self.shell._toggle_right_panel()
        else:
            self.shell.flash("Usage: /sidebar [left | right]", level="info")
        return CommandResult()

    def keybind_words(self) -> tuple[Subcommand, ...]:
        """Offer keybind actions and ``reset`` for ``/keybinds`` completion."""
        items = [
            Subcommand(
                spec.action,
                f"{spec.label} ({self.shell._keybind_label(spec.action)})",
                needs_more=True,
            )
            for spec in KEYBIND_SPECS
        ]
        items.append(Subcommand("reset", "restore all shortcuts to their defaults"))
        return tuple(items)

    async def keybinds(self, context: CommandContext) -> CommandResult:
        """Open the interactive keybinds panel, or rebind one action directly from arguments."""
        shell = self.shell
        arg = context.argument.strip()
        if arg:
            head, _, rest = arg.partition(" ")
            action = head.strip().lower()
            raw_key = rest.strip()
            if action == "reset":
                unsaved = shell.reset_keybinds()
                suffix = f" (not saved: {unsaved})" if unsaved else ""
                return CommandResult(message=f"Reset all keybinds to defaults{suffix}.", relayout=True)
            if action not in KEYBIND_SPECS_BY_ACTION:
                names = ", ".join(spec.action for spec in KEYBIND_SPECS)
                return CommandResult(message=f"Unknown action {action!r}. Available: {names}, reset")
            if not raw_key:
                cur = shell._keybind_label(action)
                return CommandResult(
                    message=f"`{action}` is bound to **{cur}** (default: {shell._default_keybind_label(action)}). "
                    f"Use `/keybinds {action} <key>` or `/keybinds {action} none`."
                )
            try:
                canonical, unsaved = shell.rebind_key(action, raw_key)
            except ValueError as error:
                return CommandResult(message=str(error))
            label = format_keybind(canonical)
            suffix = f" (not saved: {unsaved})" if unsaved else ""
            return CommandResult(message=f"Bound `{action}` to **{label}**{suffix}.", relayout=True)

        def on_change(action: str, canonical: str) -> None:
            _, unsaved = shell.rebind_key(action, canonical)
            if unsaved:
                shell.flash(f"Applied {action} -> {format_keybind(canonical)} (not saved: {unsaved})", level="info")

        def on_reset_all() -> None:
            unsaved = shell.reset_keybinds()
            if unsaved:
                shell.flash(f"Reset keybinds (not saved: {unsaved})", level="info")

        page = KeybindsPage(
            shell._keybinds,
            on_change=on_change,
            on_reset_all=on_reset_all,
            on_cancel=shell.close_page,
            keys_for=shell._keys_for_action,
            default_keys_for=shell._default_keys_for_action,
            on_reset=shell.reset_key,
            chord_for=shell._chord_keybind_label,
        )
        return CommandResult(widget=bottom_panel(page, rows=keybinds_rows(shell.app.height)))

    async def statusline(self, context: CommandContext) -> CommandResult:
        """Hide or show parts from the words it takes, or open the panel with a switch for each part.

        The switches only move; Enter writes ``[statusline]`` into the config file, and the rows follow at
        the next paint. Escape applies nothing. A config file that cannot be written is reported and the rows
        stay as they were.
        """
        shell = self.shell
        if context.argument:
            try:
                message = shell.agent.change_statusline(context.argument)
            except ConfigEditError as error:
                return CommandResult(message=self._or_reason("The status line", error, applied=False))
            except ValueError as error:
                return CommandResult(message=str(error))
            return CommandResult(message=message, relayout=True)

        def apply(shown: dict[str, bool]) -> None:
            shell.close_page()
            try:
                shell.agent.remember_statusline(shown)
            except ConfigEditError as error:
                # Written before it applies, like the compaction default: the sentence says it is not saved.
                self._unkept("The status line", error, applied=False)
                return
            except ValueError as error:
                shell.transcript.error(str(error))
                return
            shell.transcript.notice(shell.agent.statusline_summary())

        # The program's own items are in the panel already; a plugin's are added beside them.
        extra = tuple(Part(item.name, item.summary) for item in shell.agent.turn_segments if item.name not in NAMES)
        page = StatuslinePage(shell.agent.statusline_hidden, extra, on_apply=apply, on_cancel=shell.close_page)
        return CommandResult(widget=bottom_panel(page, rows=statusline_rows(shell.app.height)))

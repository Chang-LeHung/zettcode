"""The bottom-panel prompt that asks whether to run one shell command."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from zettcode._compat import StrEnum
from zettcode.plugin_api.panels import pressed
from zettcode.tui import MARKER, SEPARATOR, Canvas, Host, MouseAction, MouseEvent, Widget
from zettcode.tui.render import (
    ELLIPSIS,
    SHELL,
    Span,
    Style,
    blend,
    display_width,
    highlight,
    truncate,
    wrap_columns,
    wrap_spans,
)
from zettcode.tui.widgets.chrome import tail_text


class ApprovalChoice(StrEnum):
    """What the user wants done with one pending shell command.

    The rows are the same ladder ``/permission`` offers, seen from one command: a
    choice either leaves the level alone (``RUN``, ``ALWAYS``, ``ABORT``) or moves
    it up a rung, which is a change to the session (``RUN_SAFE`` to ``safe``,
    ``RUN_AUTO`` to ``full``). Neither ``deny`` nor ``full`` ever shows the prompt,
    so there is no row that goes down.

    Attributes:
        RUN: Execute this command once; the next one asks again.
        RUN_SAFE: Execute it and stop asking: later commands run in the sandbox.
        RUN_AUTO: Execute it and stop asking for any later command, with full access; the session remembers it.
        ALWAYS: Execute it and remember this exact command for the session.
        ABORT: Do not execute it; the agent sees a normal tool failure.
    """

    RUN = "run"
    RUN_SAFE = "run_safe"
    RUN_AUTO = "run_auto"
    ALWAYS = "always"
    ABORT = "abort"


@dataclass(frozen=True, slots=True)
class ApprovalOption:
    """One numbered line of the prompt, in the three widths it is read at.

    Attributes:
        choice: Decision handed to the page's ``on_choice`` callback.
        key: Key that triggers this row without moving the selection first.
        label: Sentence drawn after the number and before the key hint.
        brief: The same row when the sentence does not fit: it keeps what the row
            does to later commands, because that is what tells the ``s`` and ``a``
            rows apart, and starts with the mode so a further cut keeps it.
        short: The mode alone, for a panel with no room for the brief form.
    """

    choice: ApprovalChoice
    key: str
    label: str
    brief: str
    short: str

    def words(self, tier: int) -> str:
        """Return this row's wording at one of the three widths the panel chooses between.

        Args:
            tier: ``0`` the sentence, ``1`` the brief form that keeps what the row
                does to later commands, ``2`` the mode alone.
        """
        return (self.label, self.brief, self.short)[max(0, min(2, tier))]


#: How a key name is spelled in a hint; Escape is the one that shortens.
_KEY_HINTS = {"escape": "esc"}


class ApprovalPage(Widget):
    """Review one shell command before it runs.

    Shape::

        Would you like to run the following command?

        Environment: local

        $ rm -rf build && make dist   <- the command, shell-highlighted
          in clients/web               <- only when the call names a directory

        \u25b8 1. Yes, proceed (y)          <- selected row is banded
          2. Yes, and don't ask again for this command (p)
          3. Yes, and stop asking; run commands sandboxed (s)
          4. Yes, and stop asking; full access, no sandbox (a)
          5. No, and say what to do differently (esc)

    The ``s`` row is offered only while the level is ``ask``: at ``safe`` it would
    change nothing, and a row that does nothing is a row that teaches the wrong
    thing about the ladder.

    The panel answers the question the agent is blocked on, so it names every
    option and its key instead of relying on the list conventions alone; the
    arrows and Enter still work, and the digits pick a row outright. Escape
    takes the ``Abort`` row. When the sentences do not all fit, every row swaps
    for the brief form that keeps the key: at 56 columns the ``s`` and ``a`` rows
    read ``Sandbox; no more asks (s)`` and ``Full access; no more asks (a)``. With
    less room again they keep the mode alone — ``Run sandboxed (s)``, ``Full
    access (a)`` — so a narrow panel never reduces two rows to the same words,
    and the keys are the last thing to go, since they are how a row is answered.

    It owns no fill colour: the page clears its rectangle and paints text
    straight onto the terminal's own background, with the surrounding border as
    the only frame. Only the highlighted option bands a row, so the prompt
    never reads as a second surface stacked on the conversation.

    It paints into whatever rectangle it is given; the shell puts it in a
    bottom panel so the conversation stays visible above the command.

    Args:
        command: Shell command under review, shown verbatim and highlighted.
        on_choice: Receives the picked :class:`ApprovalChoice`.
        environment: Where the command will run; ZettCode has no sandbox, so
            the default is ``"local"``.
        remember_supported: Whether to offer ``Always allow``; the runtime can
            only honour it when it has approval storage.
        permission: The shell permission level in force, shown beside the
            environment so the prompt says which rung it is on, and used to leave
            out the rung it is already standing on.
        work_dir: The directory the command runs in, when the call names one
            instead of the workspace. It is drawn under the command, because a
            command that runs somewhere else is a different thing to approve.
    """

    QUESTION = "Would you like to run the following command?"
    #: Rows spent on everything but the command and the options: a leading
    #: blank, the question, the blank, the environment line, the blank after
    #: the command, the blank before the options, and one spare bottom row.
    FIXED_ROWS = 7

    def __init__(
        self,
        command: str,
        *,
        on_choice: Callable[[ApprovalChoice], None],
        environment: str = "local",
        remember_supported: bool = True,
        permission: str = "ask",
        work_dir: str | None = None,
    ) -> None:
        """Build the numbered options and start the highlight on the first."""
        super().__init__()
        self.command = command
        self.on_choice = on_choice
        self.environment = environment
        self.permission = permission
        self.work_dir = work_dir
        self.options = self._options(remember_supported, permission)
        self.selected = 0
        self._command_offset = 0
        self._command_total = 0
        self._command_visible = 0

    @staticmethod
    def _options(remember_supported: bool, permission: str = "ask") -> tuple[ApprovalOption, ...]:
        """Return the rows to show, dropping the ones that would do nothing.

        A row the runtime cannot honour (``Always`` without storage) or that would
        move the level to where it already is (``safe`` at ``safe``) is left out.
        Each row also carries its own short form, and the ``s`` and ``a`` ones
        start with what they do to later commands, because that is the only thing
        that tells them apart.
        """
        options = [
            ApprovalOption(ApprovalChoice.RUN, "y", "Yes, proceed", "Proceed", "Proceed"),
        ]
        if remember_supported:
            options.append(
                ApprovalOption(
                    ApprovalChoice.ALWAYS,
                    "p",
                    "Yes, and don't ask again for this command",
                    "Always this command",
                    "Always this command",
                )
            )
        if permission == "ask":
            options.append(
                ApprovalOption(
                    ApprovalChoice.RUN_SAFE,
                    "s",
                    "Yes, and stop asking; run commands sandboxed",
                    "Sandbox; no more asks",
                    "Run sandboxed",
                )
            )
        options.append(
            ApprovalOption(
                ApprovalChoice.RUN_AUTO,
                "a",
                "Yes, and stop asking; full access, no sandbox",
                "Full access; no more asks",
                "Full access",
            )
        )
        options.append(
            ApprovalOption(
                ApprovalChoice.ABORT,
                "escape",
                "No, and say what to do differently",
                "No, say what to do",
                "No, say what to do",
            )
        )
        return tuple(options)

    @property
    def focusable(self) -> bool:
        """Take focus when the shell pushes the page, so the keys reach it."""
        return True

    @property
    def choice(self) -> ApprovalChoice:
        """Return the decision the highlighted row would commit."""
        return self.options[self.selected].choice

    def move(self, amount: int) -> None:
        """Move the highlight, wrapping around the ends."""
        self.selected = (self.selected + amount) % len(self.options)

    def activate(self) -> None:
        """Hand the highlighted row to the shell."""
        self.on_choice(self.choice)

    def interrupt(self) -> bool:
        """Treat Ctrl-C as the abort row, so the waiting run is answered instead of left suspended."""
        self.on_choice(ApprovalChoice.ABORT)
        return True

    def capture_event(self, event, host: Host) -> bool:
        """Commit a keyed row, or abort on Escape, before anything else sees it."""
        key = pressed(event)
        if key is None:
            return False
        if key == "escape":
            self.on_choice(ApprovalChoice.ABORT)
            return True
        option = next((item for item in self.options if item.key == key), None)
        if option is None:
            return False
        self.on_choice(option.choice)
        return True

    def handle(self, event, host: Host) -> bool:
        """Move with the arrows, and commit with Enter, a row number, or a click."""
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event)
        key = pressed(event)
        if key is None:
            return False
        match key:
            case "up":
                self.move(-1)
            case "down":
                self.move(1)
            case "page_up":
                if self._scroll_command(-max(1, self._command_visible - 1)):
                    host.invalidate()
            case "page_down":
                if self._scroll_command(max(1, self._command_visible - 1)):
                    host.invalidate()
            case "enter":
                self.activate()
            case digit if digit.isascii() and digit.isdigit() and 1 <= int(digit) <= len(self.options):
                self.selected = int(digit) - 1
                self.activate()
            case _:
                return False
        return True

    def _scroll_command(self, delta: int) -> bool:
        """Scroll the command preview when a long command overflows its vertical budget."""
        if self._command_total <= self._command_visible or self._command_visible <= 0:
            return False
        limit = max(0, self._command_total - self._command_visible)
        updated = min(limit, max(0, self._command_offset + delta))
        if updated == self._command_offset:
            return False
        self._command_offset = updated
        return True

    def _layout_plan(self, work_dir_count: int) -> tuple[bool, bool, bool, int, int, int]:
        """Return how the page fits its content into the current rectangle.

        The plan keeps the command visible and scrollable at every height where the numbered
        options fit, dropping separator rows, then the question and meta lines, before it would
        ever spend the command's only row on a status line.

        Returns:
            ``(compact, show_question, show_meta, command_offset, command_budget, work_dir_rows)``
            where ``command_offset`` is measured from the top of the page and
            ``work_dir_rows`` is how many of the computed work-dir rows are drawn.
        """
        height = self.rect.height
        options = len(self.options)
        if height >= options + self.FIXED_ROWS + work_dir_count + 1:
            budget = height - options - self.FIXED_ROWS - work_dir_count
            return False, True, True, 5, budget, work_dir_count
        shown_dir = work_dir_count
        extras = height - options - shown_dir - 1
        if extras < 0:
            # Drop wrapped work-dir continuation rows before sacrificing the command row.
            shown_dir = max(0, min(work_dir_count, height - options - 1))
            extras = height - options - shown_dir - 1
        if extras >= 2:
            show_question = show_meta = True
        elif extras == 1:
            show_question, show_meta = False, True
        else:
            show_question = show_meta = False
        headers = int(show_question) + int(show_meta)
        budget = max(1, height - options - shown_dir - headers)
        return True, show_question, show_meta, headers, budget, shown_dir

    def _handle_mouse(self, event: MouseEvent) -> bool:
        """Commit a clicked option row, or scroll the command preview with the wheel."""
        if not self.rect.contains(event.x, event.y):
            return False
        if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            return self._scroll_command(-3 if event.action is MouseAction.SCROLL_UP else 3)
        if event.action is not MouseAction.DOWN:
            return False
        room = max(0, self.rect.width - 4)
        work_dir_rows = self._work_dir_rows(room)
        compact, _show_question, _show_meta, cmd_offset, budget, shown_dir = self._layout_plan(len(work_dir_rows))
        cmd_room = (room - 2) if (not compact and room > 2) else room
        rows = self._command_rows(cmd_room, budget=budget)
        top = self.rect.y + cmd_offset + len(rows) + (0 if compact else 1) + shown_dir
        index = event.y - top
        if not 0 <= index < len(self.options):
            return False
        self.selected = index
        self.activate()
        return True

    def _work_dir_rows(self, room: int) -> list[str]:
        """Return wrapped rows for ``work_dir`` so long paths never lose their leaf directory."""
        if not self.work_dir or room <= 0:
            return []
        label = f"in {self.work_dir}"
        if display_width(label) <= room:
            return [label]
        # Allow up to two wrapped lines when height can spare it; otherwise keep the trailing path.
        spare = self.rect.height - len(self.options) - self.FIXED_ROWS
        if spare >= 4 and room >= 8:
            first = wrap_columns(label, room)[0]
            # Prefer breaking at a path separator so the leaf directory name stays intact.
            for sep in ("/", "\\"):
                cut = first.rfind(sep)
                if cut >= max(4, len(first) // 2) and cut + 1 < len(label):
                    first = label[: cut + 1]
                    break
            rest = label[len(first) :]
            if not rest:
                return [first]
            cont_room = max(1, room - 3)
            second = rest if display_width(rest) <= cont_room else tail_text(rest, cont_room)
            return [first, f"   {second}"]
        return [f"in {tail_text(self.work_dir, max(1, room - 3))}"]

    def render(self, canvas: Canvas) -> None:
        """Fill the panel, then draw the question, the command, and the options."""
        if self.rect.empty:
            return
        theme = self.theme
        # Fill the panel like every other page: it is a screen of its own over
        # the conversation, so leaving the cells unstyled would let the
        # terminal's background through instead of the palette's.
        canvas.fill(
            self.rect.x,
            self.rect.y,
            self.rect.width,
            self.rect.height,
            Style(background=theme.surface_alt),
        )
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)
        heading = Style(foreground=theme.text, bold=True)
        hint = Style(foreground=theme.muted)
        question = self.QUESTION if display_width(self.QUESTION) <= room else truncate("Run this command?", room)
        meta = f"Environment: {self.environment} {SEPARATOR} Permission: {self.permission}"
        if display_width(meta) > room:
            meta = truncate(f"Env: {self.environment} {SEPARATOR} Perm: {self.permission}", room)
        work_dir_rows = self._work_dir_rows(room)
        compact, show_question, show_meta, cmd_offset, budget, shown_dir = self._layout_plan(len(work_dir_rows))
        if compact:
            header_y = self.rect.y
            if show_question:
                canvas.draw_text(x, header_y, question, heading, max_width=room)
                header_y += 1
            if show_meta:
                canvas.draw_text(x, header_y, meta, hint, max_width=room)
                header_y += 1
        else:
            accent_rule = Style(foreground=blend(theme.border, theme.warning, 0.55), background=theme.surface_alt)
            canvas.draw_text(
                self.rect.x,
                self.rect.y,
                "\u2501" * self.rect.width,
                accent_rule,
                max_width=self.rect.width,
            )
            canvas.draw_text(x, self.rect.y + 1, question, heading, max_width=room)
            canvas.draw_text(x, self.rect.y + 3, meta, hint, max_width=room)
        cmd_y = self.rect.y + cmd_offset
        cmd_room = (room - 2) if (not compact and room > 2) else room
        rows = self._command_rows(cmd_room, budget=budget)
        cmd_bg = theme.surface_code
        rail_style = Style(foreground=theme.tools.shell, background=cmd_bg)
        for offset, spans in enumerate(rows):
            if not compact and room > 2:
                canvas.fill(x, cmd_y + offset, room, 1, Style(background=cmd_bg), " ")
                canvas.draw_text(x, cmd_y + offset, "\u258e", rail_style, max_width=1)
                canvas.draw_spans(x + 2, cmd_y + offset, spans, max_width=cmd_room)
            else:
                canvas.draw_spans(x, cmd_y + offset, spans, max_width=room)
        top = cmd_y + len(rows) + (0 if compact else 1)
        if shown_dir < len(work_dir_rows):
            dir_lines = [f"in {tail_text(self.work_dir or '', max(1, room - 3))}"] if shown_dir else []
        else:
            dir_lines = work_dir_rows[:shown_dir]
        for line in dir_lines:
            canvas.draw_text(x, top, line, hint, max_width=room)
            top += 1
        tier = self._row_tier(room)
        for index, option in enumerate(self.options):
            self._render_option(canvas, top + index, index, option, tier=tier, compact=compact)

    def _row_tier(self, room: int) -> int:
        """Return the widest wording every row fits in.

        The rows are read as one set: one clipped row beside four spelled-out
        ones reads as odd rather than as short, so the panel picks a width for
        all of them — the sentences, or the brief form that still says what each
        row does to later commands, or the mode alone.
        """
        for tier in range(3):
            if all(
                display_width(f"{MARKER} {index}. {option.words(tier)}{self._hint(option)}") <= room
                for index, option in enumerate(self.options, 1)
            ):
                return tier
        return 2

    @staticmethod
    def _hint(option: ApprovalOption) -> str:
        """Return the key hint drawn after one row's label."""
        return f" ({_KEY_HINTS.get(option.key, option.key)})"

    def _command_rows(self, width: int, *, budget: int) -> list[tuple[Span, ...]]:
        """Return the highlighted command, wrapped and scrollable when longer than ``budget`` rows.

        The first row carries a ``$`` prompt and continuation rows are indented,
        the way a shell transcript reads. A command longer than the panel shows a
        scrollable window; when two rows are available the last carries a status
        line naming the visible line range and ``PgUp/PgDn``. A one-row budget
        keeps that row for the command itself so it stays inspectable at any size.
        """
        theme = self.theme
        code = theme.code
        prompt = Span("$ ", Style(foreground=theme.accent, bold=True))
        indent = Span("  ", Style(foreground=code.text))
        wrap_w = max(1, width - 2)
        rows: list[tuple[Span, ...]] = []
        for line in self.command.splitlines() or [""]:
            for chunk in wrap_spans(highlight(line, SHELL, code), wrap_w):
                rows.append((prompt if not rows else indent, *chunk))
        budget = max(0, budget)
        self._command_total = len(rows)
        if len(rows) <= budget:
            self._command_visible = len(rows)
            self._command_offset = 0
            return rows
        if budget <= 0:
            self._command_visible = 0
            self._command_offset = 0
            return []
        visible = budget if budget == 1 else budget - 1
        self._command_visible = visible
        max_offset = max(0, len(rows) - visible)
        self._command_offset = min(max(0, self._command_offset), max_offset)
        window = rows[self._command_offset : self._command_offset + visible]
        if budget == 1:
            return list(window)
        start = self._command_offset + 1
        end = self._command_offset + len(window)
        status = f"{ELLIPSIS} lines {start}\u2013{end}/{len(rows)} {SEPARATOR} PgUp/PgDn to scroll"
        if display_width(status) > wrap_w:
            status = f"{ELLIPSIS} {start}\u2013{end}/{len(rows)} {SEPARATOR} PgUp/PgDn"
        if display_width(status) > wrap_w:
            status = truncate(f"{ELLIPSIS} {start}\u2013{end}/{len(rows)}", wrap_w)
        status_span = Span(status, Style(foreground=theme.muted))
        return [*window, (indent, status_span)]

    def _render_option(
        self, canvas: Canvas, y: int, index: int, option: ApprovalOption, *, tier: int = 0, compact: bool = False
    ) -> None:
        """Draw one numbered row, banding the highlighted one.

        Args:
            canvas: Surface to paint on.
            y: Row the option starts on.
            index: Zero-based position, drawn as the row's number.
            option: The row to draw.
            tier: Which of the option's three wordings to use, chosen for the
                whole set by :meth:`_row_tier`. The key hint is paid for first
                either way: it is how the row is answered.
            compact: Allow options to use the bottom row on very short terminals.
        """
        if y >= (self.rect.bottom if compact else self.rect.bottom - 1):
            return
        theme = self.theme
        selected = index == self.selected
        bg = theme.selection if selected else theme.surface_alt
        if selected:
            canvas.fill(self.rect.x + 1, y, max(0, self.rect.width - 2), 1, Style(background=bg))
        is_escalating = option.choice is ApprovalChoice.RUN_AUTO
        is_abort = option.choice is ApprovalChoice.ABORT
        marker = f"{MARKER} " if selected else "  "
        hint = self._hint(option)
        room = max(0, self.rect.width - 4)
        num = f"{index + 1}. "
        lead = f"{marker}{num}"
        budget = room - display_width(lead) - display_width(hint)
        label = option.words(tier)
        if display_width(label) > budget:
            label = truncate(label, budget)
        marker_fg = theme.warning if is_escalating else theme.accent_bright
        label_fg = theme.warning if is_escalating else (theme.subtle if (is_abort and not selected) else theme.text)
        quiet_sel = blend(theme.subtle, theme.text, 0.55) if selected else theme.muted
        hint_fg = theme.warning if is_escalating else quiet_sel
        spans = (
            Span(marker, Style(foreground=marker_fg, background=bg, bold=selected)),
            Span(num, Style(foreground=quiet_sel, background=bg, bold=selected)),
            Span(label, Style(foreground=label_fg, background=bg, bold=selected)),
            Span(hint, Style(foreground=hint_fg, background=bg, bold=selected and is_escalating)),
        )
        canvas.draw_spans(self.rect.x + 2, y, spans, max_width=room)

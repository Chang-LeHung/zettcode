"""The shell's two bars: what the header and the status line draw.

The bars are plugin segments, so this part owns only the generic loop and the
snapshot a segment builder reads. The builtin rows themselves ship as a plugin,
which is what leaves the shell with one renderer rather than one per row.
"""

from __future__ import annotations

from dataclasses import replace

from zettcode.plugin_api.state import (
    ActivityState,
    DisplayState,
    ModelState,
    SessionState,
    ShellContext,
    UiRegion,
    UiSide,
)
from zettcode.presenters import labels
from zettcode.presenters.labels import shortcut_slot
from zettcode.presenters.statusline import Row, StatusRow
from zettcode.tui import HEADER, SEPARATOR, Span, Style, TextLine
from zettcode.tui.render import blend, display_width
from zettcode.wording import UNTITLED_SESSION

from ..agent.conversation.shimmer import ShimmerFrame
from .shell import ShellState
from .turns import plan_rows
from .widgets.effort_page import heat_colour

#: The columns the status line keeps empty between its two sides, and the parts it gives up first, in order, when
#: the left side does not fit beside the keys.
STATUS_GAP = 2
SPARED_FIRST = ("speed", "cache", "tokens")


class BarsMixin(ShellState):
    """Paint each row side from the segments the plugins registered."""

    def _terminal_title(self) -> str:
        """Keep the brand marker, active harness slug, and app name when the active session changes."""
        brand = (
            f"{HEADER} zettcode {SEPARATOR} {self._foreground_choice.harness}"
            if self._foreground_choice is not None
            else f"{HEADER} zettcode"
        )
        return f"{brand} {SEPARATOR} {self._session_title or UNTITLED_SESSION}"

    def _header_left(self) -> TextLine:
        """Return the header's left side, whatever the plugins put there.

        While the show for a switch to the top of the scale plays, the light crossing the header goes over
        this side too, so the whole row glints and not only the corner that changed.
        """
        line = self._side("header", "left")
        frame = self._effort_gauge()
        return self._glint(line, frame) if isinstance(frame, ShimmerFrame) else line

    def _glint(self, line: TextLine, frame: ShimmerFrame) -> TextLine:
        """Lay the light of the show over a line drawn from the left edge, character by character."""
        theme = self.app.theme
        halo = blend(blend(theme.warning, theme.text, 0.18), theme.text, 0.4)
        spans: list[Span] = []
        column = 0
        for span in line.spans:
            for character in span.text:
                glow, core = frame.light(frame.reach - 1 - column)
                colour = span.style.foreground or theme.muted
                if glow > 0.0:
                    colour = blend(colour, halo, glow * 0.9 * frame.presence)
                    colour = blend(colour, theme.text, core * frame.presence)
                bold = span.style.bold or core * frame.presence > 0.5
                spans.append(Span(character, replace(span.style, foreground=colour, bold=bold)))
                column += max(1, display_width(character))
        return TextLine(tuple(spans), metadata=line.metadata)

    def _header_right(self) -> TextLine:
        """Put the pending inbox hint first so it survives a narrow header."""
        line = self._model_header_right()
        badge = self._inbox_badge()
        if not badge.spans:
            return line
        return TextLine((*badge.spans, Span(f" {SEPARATOR} "), *line.spans)) if line.width else badge

    def _inbox_badge(self) -> TextLine:
        """One badge shared by the conversation header and the frame above panels."""
        if not self._operator_pending:
            return TextLine(())
        theme = self.app.theme
        return TextLine(
            (
                Span("●", Style(foreground=theme.error, bold=True)),
                Span(f" /inbox · {self._operator_pending} pending", Style(foreground=theme.text, bold=True)),
            )
        )

    def _external_mode(self) -> str:
        """Format external harness sandbox mode for the status line ``mode`` slot."""
        choice = self._foreground_choice
        if choice is None or choice.harness != "codex":
            return ""
        return "workspace-write" if self._foreground_workspace_write else "read-only"

    def _model_header_right(self) -> TextLine:
        """Return the header's right side: the plugins' segments, or the gauge.

        A switch between effort levels owns this row for the second it animates:
        the model and the gauge take the place of the segments a plugin
        registered, which is a trade worth making for one second and the one
        moment a reader changed something here.
        """
        gauge = self._effort_gauge()
        if (choice := self._foreground_choice) is not None:
            model_label = self._foreground_model or choice.model
            if isinstance(gauge, ShimmerFrame):
                return self._shimmer_row(gauge, model_label)
            if gauge is not None:
                return self._gauge_row(gauge, model_label)
            collab = f" {SEPARATOR} {self._foreground_collaboration.title()}" if choice.harness == "codex" else ""
            state = " (draft)" if self._harness_draft else ""
            row = labels.header_right(model_label, self._foreground_effort or "")
            rendered = row.text(self.agent.runtime.config.statusline_hidden).rstrip()
            return TextLine((Span(f"{rendered}{collab}{state}  "),))
        model = self.model
        if gauge is None or model is None:
            # Nothing to animate the model and the gauge around: a machine with no model has no levels to switch
            # between, so the segments a plugin registered stand.
            return self._side("header", "right")
        if isinstance(gauge, ShimmerFrame):
            return self._shimmer_row(gauge, model.name)
        return self._gauge_row(gauge, model.name)

    def _gauge_row(self, gauge: object, model_name: str) -> TextLine:
        """Render the effort transition gauge beside ``model_name``."""
        from ..agent.conversation.effort_gauge import EffortFrame

        assert isinstance(gauge, EffortFrame)
        theme = self.app.theme
        muted = Style(foreground=theme.muted)
        # The rail is the border colour brought toward the background, so an
        # unreached cell reads as a groove rather than as a dim line of text.
        groove = blend(theme.muted, theme.surface, 0.55)
        spans: list[Span] = [
            Span(model_name, muted),
            Span(f" {SEPARATOR} ", muted),
        ]
        away = 1.0 - gauge.presence
        # The groove fades with the gauge, so the last thing to leave is not a rail
        # standing alone in an otherwise plain header.
        rail_colour = blend(groove, theme.surface, away)
        rail = Style(foreground=rail_colour)
        for cell in gauge.cells:
            if cell.lit:
                colour = blend(self._heat(cell.heat), theme.text, cell.glow * 0.8)
                # What is missing of the gauge is made up by the groove it sits in,
                # so it fades into the rail rather than into nothing.
                spans.append(Span(cell.char, Style(foreground=blend(colour, rail_colour, away))))
            else:
                spans.append(Span(cell.char, rail))
        word = self._heat(gauge.word_heat)
        spans.append(Span(" ", muted))
        for character, glow in zip(gauge.word, gauge.word_glow, strict=True):
            colour = blend(word, theme.text, glow * 0.9)
            # The word returns to the header's own grey, which is what it is
            # when the gauge is gone: the last frame and the next are the same colour.
            spans.append(Span(character, Style(foreground=blend(colour, theme.muted, away))))
        return TextLine(tuple(spans))

    def _shimmer_row(self, frame: ShimmerFrame, name: str) -> TextLine:
        """Paint the show a switch to the top of the scale plays: light crossing the row, right to left.

        The frame says where the light is and what it has lit; the colours are chosen here, from the theme
        like every other colour in the header. A lit column is gold, and at ``ultra`` the gauge runs on from
        gold into the error colour toward its dear end. The halo is a pale gold and the core inside it takes
        the text colour, which is the brightest the palette has (on a light theme that is the darkest ink,
        so the glint reads as a glint there too). Everything returns to the resting header by what is
        missing of the frame's presence, as the ordinary gauge does.
        """
        theme = self.app.theme
        muted = theme.muted
        groove = blend(theme.muted, theme.surface, 0.55)
        away = 1.0 - frame.presence
        ultra = frame.word == "ultra"
        gold = blend(theme.warning, theme.text, 0.18)
        halo = blend(gold, theme.text, 0.4)
        last = max(1, frame.cells - 1)

        def lit(steady: str, column: int, rest: str, *, ignited: bool | None = None) -> str:
            colour = steady if (frame.ignited[column] if ignited is None else ignited) else rest
            colour = blend(colour, halo, frame.glow[column] * 0.9)
            colour = blend(colour, theme.text, frame.core[column])
            if frame.ignited[column]:
                colour = blend(colour, theme.text, frame.glitter[column] * 0.8)
            return blend(colour, rest, away)

        spans: list[Span] = []
        column = 0
        for character in f"{name} {SEPARATOR} ":
            if column >= frame.lead:
                break
            steady = blend(muted, gold, 0.3)
            spans.append(Span(character, Style(foreground=lit(steady, column, muted))))
            column += max(1, display_width(character))
        for index in range(frame.cells):
            column = frame.lead + index
            if index < frame.lit_cells and frame.ignited[column]:
                steady = heat_colour(theme, index / last)
                steady = blend(steady, gold, 0.45)
                if ultra:
                    steady = blend(steady, theme.error, 0.5 * index / last)
                spans.append(Span("\u2501", Style(foreground=lit(steady, column, groove))))
            else:
                spans.append(Span("\u2500", Style(foreground=lit(groove, column, groove, ignited=False))))
        word_colour = blend(heat_colour(theme, frame.heat), gold, 0.5)
        if ultra:
            word_colour = blend(word_colour, theme.error, 0.35)
        word_start = frame.word_start
        spans.append(Span(" ", Style(foreground=muted)))
        spark_left = word_start - 2
        spans.append(Span(frame.sparks[0], Style(foreground=lit(word_colour, spark_left, muted), bold=True)))
        spans.append(Span(" ", Style(foreground=muted)))
        for offset, character in enumerate(frame.word):
            at = word_start + offset
            spans.append(Span(character, Style(foreground=lit(word_colour, at, muted), bold=frame.ignited[at])))
        spans.append(Span(" ", Style(foreground=muted)))
        spark_right = frame.width - 1
        spans.append(Span(frame.sparks[1], Style(foreground=lit(word_colour, spark_right, muted), bold=True)))
        return TextLine(tuple(spans))

    def _heat(self, heat: float) -> str:
        """Return the colour of a point on the effort scale, from cheap to dear.

        The ramp runs through the theme's own accents — green, a brighter green,
        amber, and the error colour — rather than through fixed hues, so the
        gauge follows `/theme` and a light palette gets the darker ends of the
        same story. Position on the scale is the only input: the same level is
        the same colour whether it is being switched to or away from.
        """
        theme = self.app.theme
        return heat_colour(theme, heat)

    def _status_left(self) -> TextLine:
        """Preview the status line for the current terminal size."""
        return self._fit_status_left(self.app.width - self._status_right().width - STATUS_GAP)

    def _fit_status_left(self, room: int) -> TextLine:
        """Give up the context count before dropping speed, cache share, or token counters."""
        line = self._side("status", "left")
        if line.width <= room:
            return line
        short = self._side("status", "left", short_context=True)
        for count, _ in enumerate(SPARED_FIRST, 1):
            if short.width <= room:
                return short
            spared = SPARED_FIRST[:count]
            line = self._side("status", "left", spare=spared)
            if line.width <= room:
                return line
            short = self._side("status", "left", spare=spared, short_context=True)
        return short

    def _status_right(self) -> TextLine:
        """Show one shortcut at a time in the status line's existing keys slot."""
        shortcut = shortcut_slot(self._status_shortcuts(), self.app.width, self.root.shortcut_index)
        return self._side("status", "right", shortcut=shortcut)

    def _side(
        self,
        region: UiRegion,
        side: UiSide,
        spare: tuple[str, ...] = (),
        *,
        shortcut: str | None = None,
        short_context: bool = False,
    ) -> TextLine:
        """Paint one side of one row from the segments the plugins registered.

        The shell owns only this loop: the builtin rows are a plugin like any
        other, and a plugin that overrode one of its slots already sits in its
        place. A segment that returns nothing is skipped, one that raises is
        dropped for that frame only, and one that returns ``(line, True)`` takes
        the side over — the segments painted before it are dropped. A segment may
        also return a :class:`~zettcode.plugin_api.rows.Row`, which is written out without the parts the
        reader switched off in ``/statusline``. ``spare`` names parts to leave out as well, for a row that
        has not the room for them. On the right, ``shortcut`` supplies the current text for the reserved
        ``keys`` part; an empty shortcut omits that part, and plugin overrides still apply.
        """
        row = next((row for row in self._plugin_rows if row.region == region), None)
        segments = () if row is None else (row.left if side == "left" else row.right)
        style = Style(foreground=self.app.theme.muted)
        hidden = (*self.agent.runtime.config.statusline_hidden, *spare)
        spans: list[Span] = []
        context: ShellContext | None = None
        for segment in segments:
            if context is None:
                context = self._shell_context()
            try:
                value = segment.builder(context)
            except Exception:
                continue
            overrides = False
            if isinstance(value, tuple):
                value, overrides = value
            if isinstance(value, Row):
                if short_context and isinstance(value, StatusRow):
                    value = value.text_without_context_count(hidden)
                elif shortcut is None:
                    value = value.text(hidden)
                else:
                    pieces = value.shown(hidden if shortcut else (*hidden, "keys"))
                    words = (
                        piece.glue + (shortcut if piece.part.name == "keys" else piece.part.text) for piece in pieces
                    )
                    value = "".join(words) + value.trail if pieces else ""
            line = value if isinstance(value, TextLine) else TextLine((Span(str(value)),)) if value else None
            if overrides:
                spans.clear()
            if line is None or not line.width:
                continue
            if spans:
                spans.append(Span(f" {SEPARATOR} ", style))
            spans.extend(line.spans)
        return TextLine(tuple(spans))

    def _shell_context(self) -> ShellContext:
        """Snapshot what a plugin's segment builder reads, rebuilt for one paint."""
        model = self.model
        choice = self._foreground_choice
        external = self._foreground_usage if choice is not None else None
        return ShellContext(
            config=self.agent.runtime.config,
            session=SessionState(
                id=self.client.session.id,
                title=self._session_title,
                name=self._session_title or UNTITLED_SESSION,
                workspace=self.client.workspace,
                handle=self.messenger.handle if self.messenger is not None else "",
                harness=choice.harness if choice is not None else "",
            ),
            model=ModelState(
                config=model,
                name="" if model is None else model.name,
                effort=self.client.effort,
                efforts=self.client.efforts,
            ),
            activity=ActivityState(
                busy=self._busy,
                status=self._activity,
                note=self._note,
                auto_shell=self.client.permission == "full",
                permission=self.client.permission,
                self_compact=self.client.self_compaction,
                usage=self._usage,
                tasks=self._foreground_tasks if choice is not None else plan_rows(self.client.session.tasks()),
                frame=self.transcript.frame,
                external_usage=(
                    (external.context, external.window, external.cache.rate if external.cache is not None else None)
                    if external is not None
                    else None
                ),
                external_mode=self._external_mode(),
                external_tokens=(external.sent, external.made) if external is not None else None,
            ),
            display=DisplayState(
                theme=self.app.theme,
                width=self.app.width,
                height=self.app.height,
                screen=self.app.screens.top.name,
                scrolled_up=self.view.scrolled_up,
            ),
        )

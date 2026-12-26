"""The bottom panel ``/effort`` opens: a rail with a node for every level and a knob that slides along it."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from time import monotonic

from zettcode.plugin_api.panels import pressed
from zettcode.tui import Canvas, Host, MouseAction, MouseEvent, Span, Theme, Widget
from zettcode.tui.render import Style, blend, display_width, relative_luminance, truncate, wrap_words
from zettcode.tui.widgets.chrome import KeyHint, accent_ink, draw_key_footer, draw_rule

#: Rows the panel takes: top pad, title, rule, knob label, rail, labels, ``now`` marker, up to two note rows,
#: rule, and keys.
EFFORT_ROWS = 11

#: Seconds the knob takes to travel to the level it was sent to.
SLIDE_SECONDS = 0.28

#: Columns kept free on each side of the rail so the first and last labels stay inside the panel.
RAIL_MARGIN = 5

#: Characters of the rail: a lit stretch, the groove it runs in, a node passed, a node ahead, and the knob.
LIT, GROOVE, PASSED, AHEAD, KNOB = "\u2501", "\u2500", "\u25cf", "\u25cb", "\u25c9"

#: High-energy effort levels that get live preview glow on the rail.
_FX_LEVELS = frozenset({"max", "ultra"})

#: Sparkle cycles for the live badge preview in ``/effort``.
_MAX_SPARKS = ("\u2726", "\u2727", "\u00b7", "\u22c6")
_ULTRA_SPARKS = ("\u2726", "\u2734", "\u2727", "\u22c6", "\u2726", "\u00b7")

#: Cyclic neon-plasma stops for dark and light surfaces (electric cyan -> aurora violet -> hot magenta -> solar gold).
_PLASMA_DARK = ("#22d3ee", "#a855f7", "#f43f5e", "#f59e0b", "#22d3ee")
_PLASMA_LIGHT = ("#0284c7", "#7c3aed", "#e11d48", "#d97706", "#0284c7")

#: Solar-overdrive stops for ``max`` (molten amber -> solar gold -> hot orange).
_OVERDRIVE_DARK = ("#f59e0b", "#fbbf24", "#fb923c", "#fde047")
_OVERDRIVE_LIGHT = ("#b45309", "#d97706", "#ea580c", "#ca8a04")

_FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
    (("\u2190 \u2192", "move"), ("Home/End", "ends"), ("Enter", "select"), ("Esc", "cancel")),
    (("\u2190 \u2192", "move"), ("Enter", "select"), ("Esc", "cancel")),
    (("Enter", "select"), ("Esc", "cancel")),
    (("Esc", "cancel"),),
)


def _is_dark(theme: Theme, surface: str | None = None) -> bool:
    lum = relative_luminance(surface or theme.surface)
    return lum is None or lum < 0.5


def heat_colour(theme: Theme, heat: float) -> str:
    """Return the colour of a point on the effort scale, from cheap to dear.

    The ramp runs through the theme's own accents — green, a brighter green, amber, and the error colour
    — rather than through fixed hues, so it follows ``/theme`` and a light palette gets the darker ends of
    the same story. Position on the scale is the only input: the same level is the same colour whether
    it is being switched to or away from. The header's gauge and this panel read the same ramp.
    """
    stops = (theme.accent, theme.accent_bright, theme.warning, theme.error)
    scaled = min(max(heat, 0.0), 1.0) * (len(stops) - 1)
    index = min(int(scaled), len(stops) - 2)
    return blend(stops[index], stops[index + 1], scaled - index)


def plasma_colour(theme: Theme, phase: float, *, surface: str | None = None) -> str:
    """Return a vivid cyclic neon-plasma colour for ``ultra`` effects, adapted to dark or light surfaces."""
    stops = _PLASMA_DARK if _is_dark(theme, surface) else _PLASMA_LIGHT
    wrapped = phase % 1.0
    scaled = wrapped * (len(stops) - 1)
    index = min(int(scaled), len(stops) - 2)
    return blend(stops[index], stops[index + 1], scaled - index)


def overdrive_colour(theme: Theme, heat: float, phase: float = 0.0, *, surface: str | None = None) -> str:
    """Return a molten solar-gold colour for ``max`` overdrive effects, with subtle thermal shimmer."""
    stops = _OVERDRIVE_DARK if _is_dark(theme, surface) else _OVERDRIVE_LIGHT
    wave = 0.5 + 0.5 * math.sin(phase * 2.0 * math.pi)
    t = min(1.0, max(0.0, heat * 0.65 + wave * 0.35))
    scaled = t * (len(stops) - 1)
    index = min(int(scaled), len(stops) - 2)
    return blend(stops[index], stops[index + 1], scaled - index)


def bloom_background(
    theme: Theme,
    glow_colour: str,
    intensity: float,
    *,
    surface: str | None = None,
) -> str | None:
    """Return a subtle glowing background fill blended from ``surface`` toward ``glow_colour``."""
    if intensity <= 0.04:
        return None
    base = surface or theme.surface
    cap = 0.42 if _is_dark(theme, base) else 0.26
    return blend(base, glow_colour, min(cap, intensity * cap))


class EffortPage(Widget):
    """Choose how much the model reasons by sliding a knob along a rail.

    Left and Right send the knob to the next level and it *travels* there: it eases along the rail, the
    stretch behind it lights in the colour of the scale (green for the cheap end, warm for the dear end), the
    nodes it passes light as it reaches them, and the name over it follows. Selecting ``max`` or ``ultra``
    ignites a live overdrive/plasma preview along the rail and knob badge.
    """

    def __init__(
        self,
        levels: Sequence[str],
        current: str | None,
        *,
        notes: Mapping[str, str] | None = None,
        on_select: Callable[[str], None],
        on_cancel: Callable[[], None],
    ) -> None:
        """Start with the knob on ``current`` (or the first level when it is not one of ``levels``)."""
        super().__init__()
        self.levels = tuple(levels)
        self.notes = dict(notes or {})
        self.on_select = on_select
        self.on_cancel = on_cancel
        self.current = self.levels.index(current) if current is not None and current in self.levels else None
        self.start = self.current if self.current is not None else 0
        self.selected = self.start
        self._origin = float(self.start)
        self._set_off = 0.0
        self._token = f"effort-panel:{id(self)}"
        self._fx_token = f"{self._token}:fx"
        self._moving = False
        self._slide_running = False
        self._fx_running = False

    @property
    def focusable(self) -> bool:
        """Take focus when the shell pushes the page, so the keys reach it."""
        return True

    @property
    def level(self) -> str:
        """Return the level under the knob once it arrives."""
        return self.levels[self.selected] if self.levels else ""

    @property
    def moving(self) -> bool:
        """Return whether the knob is still on its way."""
        return self._moving

    def _now(self) -> float:
        return self.app.clock() if self.app is not None else monotonic()

    def _on_top(self) -> bool:
        """Return whether the screen holding this panel is the topmost interactive layer."""
        app = self.app
        if app is None:
            return False
        widget: Widget = self
        while widget.parent is not None:
            widget = widget.parent
        layers = list(app.screens)
        screen = next((layer for layer in layers if layer.widget is widget), None)
        if screen is None:
            return False
        top = next((layer for layer in reversed(layers) if layer.interactive), app.screens.base)
        return screen is top

    def _animatable(self) -> bool:
        """Return whether this panel is topmost and the terminal window holds focus."""
        app = self.app
        return app is not None and app.window_focused and self._on_top()

    def _slide_active(self) -> bool:
        return self._moving and self._animatable()

    def _fx_active(self) -> bool:
        app = self.app
        return (
            app is not None
            and not app.reduced_motion
            and app.window_focused
            and self._on_top()
            and self.level in _FX_LEVELS
        )

    def _sync_animation(self) -> bool:
        """Hold each frame-loop token only while its animation is visible and wanted.

        The slide and the max/ultra preview both run on the scheduler's own frame cadence rather than on a
        timer of their own, so they move as smoothly as the header's animations and coalesce with any other
        animation into one frame. Covering the panel or unfocusing the window releases both tokens; becoming
        visible again re-arms whichever is still running. Turning reduced motion on while a slide is in
        flight snaps the knob to its level and releases the tokens, returning whether the picture changed.
        """
        app = self.app
        snapped = False
        if app is not None and app.reduced_motion and self._moving:
            self._moving = False
            self._origin = float(self.selected)
            snapped = True
        fx = self._fx_active()
        if fx != self._fx_running:
            self._fx_running = fx
            if app is not None:
                app.scheduler.animate(self._fx_token, active=fx)
        slide = self._slide_active()
        if slide != self._slide_running:
            self._slide_running = slide
            if app is not None:
                app.scheduler.animate(self._token, active=slide)
        return snapped

    def on_mount(self) -> None:
        """Start the live preview shimmer when opening on ``max`` or ``ultra``."""
        self._sync_animation()

    def position(self) -> float:
        """Return where the knob is on the scale now, in levels from the first: a fraction while it travels."""
        if not self._moving:
            return float(self.selected)
        progress = (self._now() - self._set_off) / SLIDE_SECONDS
        if progress >= 1.0:
            return float(self.selected)
        eased = 1 - (1 - max(0.0, progress)) ** 3
        return self._origin + (self.selected - self._origin) * eased

    def choose(self, index: int) -> None:
        """Send the knob to a level by position; the one it is already heading for is left alone."""
        if not self.levels:
            return
        index = max(0, min(len(self.levels) - 1, index))
        if index == self.selected:
            return
        self._origin = self.position()
        self.selected = index
        self._set_off = self._now()
        if self.app is not None and self.app.reduced_motion:
            self._origin = float(index)
            self._moving = False
            self._sync_animation()
            return
        self._moving = True
        self._sync_animation()

    def on_unmount(self) -> None:
        """Release the frame loop, so a closed panel stops costing frames."""
        self._moving = False
        self._slide_running = False
        self._fx_running = False
        if self.app is not None:
            self.app.scheduler.animate(self._token, active=False)
            self.app.scheduler.animate(self._fx_token, active=False)

    def on_tick(self) -> bool:
        """Keep the visible animations flowing on the frame loop, and give each token back when done."""
        changed = self._sync_animation()
        if self._moving and self.position() == float(self.selected):
            self._moving = False
            self._origin = float(self.selected)
            self._sync_animation()
            return True  # the last frame, with the knob on its node
        return changed or self._slide_active() or self._fx_active()

    def capture_event(self, event, host: Host) -> bool:
        """Take Escape before the focused widget can."""
        if pressed(event) == "escape":
            self.on_cancel()
            return True
        return False

    def handle(self, event, host: Host) -> bool:
        """Slide with Left and Right (and Home and End), and apply with Enter."""
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event)
        match pressed(event):
            case "left":
                self.choose(self.selected - 1)
            case "right":
                self.choose(self.selected + 1)
            case "home":
                self.choose(0)
            case "end":
                self.choose(len(self.levels) - 1)
            case "enter":
                self.on_select(self.level)
            case _:
                return False
        return True

    def _handle_mouse(self, event: MouseEvent) -> bool:
        """Send the knob to the level nearest a click on the rail or its labels."""
        top = self.rect.y + 3
        if event.action is not MouseAction.DOWN or not top <= event.y <= top + 3 or not self.levels:
            return False
        left, right = self._rail()
        nearest = min(range(len(self.levels)), key=lambda index: abs(self._column(index, left, right) - event.x))
        self.choose(nearest)
        return True

    def _rail(self) -> tuple[int, int]:
        """Return the first and last column of the rail."""
        left = self.rect.x + RAIL_MARGIN
        return left, max(left, self.rect.right - RAIL_MARGIN - 1)

    def _column(self, index: float, left: int, right: int) -> int:
        """Return the column a (possibly fractional) level sits at."""
        steps = max(1, len(self.levels) - 1)
        return left + round(index * (right - left) / steps)

    def render(self, canvas: Canvas) -> None:
        """Fill the panel, then draw the title, rules, rail with live preview, labels, note, and key footer."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=surface))
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)
        muted = Style(foreground=theme.muted, background=surface)
        title = "Reasoning effort"
        if not self.levels:
            canvas.draw_text(
                x,
                self.rect.y + 1,
                title,
                Style(foreground=theme.text, background=surface, bold=True),
                max_width=room,
            )
            return
        last = max(1, len(self.levels) - 1)
        position = self.position()
        nearest = min(len(self.levels) - 1, max(0, round(position)))
        word = self.levels[nearest]
        fx_mode = word if word in _FX_LEVELS and (self.app is None or not self.app.reduced_motion) else ""
        now = self._now()

        # Right-aligned transition delta or current level pill (guarded against colliding with the title).
        right_spans: tuple[Span, ...] = ()
        if self.current is not None and self.selected != self.current:
            target_colour = (
                plasma_colour(theme, now * 0.45, surface=surface)
                if self.level == "ultra" and fx_mode == "ultra"
                else overdrive_colour(theme, 0.85, now * 0.7, surface=surface)
                if self.level == "max" and fx_mode == "max"
                else heat_colour(theme, self.selected / last)
            )
            right_spans = (
                Span(self.levels[self.current], Style(foreground=theme.subtle, background=surface)),
                Span(" \u2192 ", Style(foreground=theme.muted, background=surface)),
                Span(self.level, Style(foreground=target_colour, background=surface, bold=True)),
            )
        elif self.current is not None:
            pill_bg = heat_colour(theme, self.current / last)
            right_spans = (
                Span(
                    f" {self.levels[self.current]} ",
                    Style(foreground=accent_ink(theme, pill_bg), background=pill_bg, bold=True),
                ),
            )
        right_width = sum(display_width(span.text) for span in right_spans)
        if right_spans and right_width < room:
            title_budget = room - right_width - 2
            shown_title = title if display_width(title) <= title_budget else "Effort"
            if title_budget >= 1:
                canvas.draw_text(
                    x,
                    self.rect.y + 1,
                    truncate(shown_title, title_budget),
                    Style(foreground=theme.text, background=surface, bold=True),
                    max_width=title_budget,
                )
            canvas.draw_spans(x + room - right_width, self.rect.y + 1, right_spans, max_width=right_width)
        else:
            canvas.draw_text(
                x,
                self.rect.y + 1,
                truncate(title, room),
                Style(foreground=theme.text, background=surface, bold=True),
                max_width=room,
            )

        footer_y = self.rect.bottom - 1
        if self.rect.height >= 4 and self.rect.y + 2 < footer_y:
            draw_rule(canvas, theme, x, self.rect.y + 2, room, background=surface)

        left, right = self._rail()
        knob = self._column(position, left, right)
        rail_y = self.rect.y + 4
        groove = blend(theme.muted, surface, 0.55)
        span_len = max(1, right - left)

        if rail_y < footer_y:
            # Draw the rail with live overdrive / plasma wave when previewing ``max`` or ``ultra``.
            for column in range(left, right + 1):
                if column <= knob:
                    frac = (column - left) / span_len
                    if fx_mode == "ultra":
                        wave = 0.5 + 0.5 * math.sin(now * 8.0 - frac * 7.0)
                        col_fg = plasma_colour(theme, frac * 0.85 - now * 0.55, surface=surface)
                        col_fg = blend(col_fg, theme.text, max(0.0, wave - 0.65) * 1.4)
                        bg = bloom_background(theme, col_fg, 0.45 * wave, surface=surface) or surface
                        canvas.draw_text(column, rail_y, LIT, Style(foreground=col_fg, background=bg, bold=wave > 0.72))
                    elif fx_mode == "max":
                        wave = 0.5 + 0.5 * math.sin(now * 6.0 - frac * 5.5)
                        col_fg = overdrive_colour(theme, frac, now * 0.6 - frac * 0.4, surface=surface)
                        col_fg = blend(col_fg, theme.text, max(0.0, wave - 0.72) * 1.2)
                        bg = bloom_background(theme, col_fg, 0.32 * wave, surface=surface) or surface
                        canvas.draw_text(column, rail_y, LIT, Style(foreground=col_fg, background=bg))
                    else:
                        canvas.draw_text(
                            column, rail_y, LIT, Style(foreground=heat_colour(theme, frac), background=surface)
                        )
                else:
                    canvas.draw_text(column, rail_y, GROOVE, Style(foreground=groove, background=surface))

            for index in range(len(self.levels)):
                column = self._column(index, left, right)
                if column < knob:
                    frac = index / last
                    if fx_mode == "ultra":
                        node_fg = plasma_colour(theme, frac * 0.85 - now * 0.55, surface=surface)
                    elif fx_mode == "max":
                        node_fg = overdrive_colour(theme, frac, now * 0.6 - frac * 0.4, surface=surface)
                    else:
                        node_fg = heat_colour(theme, frac)
                    canvas.draw_text(column, rail_y, PASSED, Style(foreground=node_fg, background=surface, bold=True))
                elif column > knob:
                    canvas.draw_text(
                        column, rail_y, AHEAD, Style(foreground=blend(theme.muted, surface, 0.2), background=surface)
                    )

            if fx_mode == "ultra":
                knob_colour = plasma_colour(theme, 0.95 - now * 0.55, surface=surface)
                knob_bg = bloom_background(theme, knob_colour, 0.75, surface=surface) or surface
                canvas.draw_text(
                    knob,
                    rail_y,
                    KNOB,
                    Style(foreground=blend(knob_colour, theme.text, 0.55), background=knob_bg, bold=True),
                )
            elif fx_mode == "max":
                knob_colour = overdrive_colour(theme, 1.0, now * 0.7, surface=surface)
                knob_bg = bloom_background(theme, knob_colour, 0.55, surface=surface) or surface
                canvas.draw_text(
                    knob,
                    rail_y,
                    KNOB,
                    Style(foreground=blend(knob_colour, theme.text, 0.5), background=knob_bg, bold=True),
                )
            else:
                knob_colour = heat_colour(theme, position / last)
                canvas.draw_text(
                    knob,
                    rail_y,
                    KNOB,
                    Style(foreground=blend(knob_colour, theme.text, 0.35), background=surface, bold=True),
                )

        # Floating level badge above the knob.
        if rail_y - 1 < footer_y:
            self._draw_floating_badge(canvas, rail_y - 1, x, room, knob, word, nearest, last, fx_mode, now, surface)
        if rail_y + 1 < footer_y:
            self._labels(canvas, rail_y + 1, left, right, nearest, muted)
        if self.current is not None and rail_y + 2 < footer_y:
            now_column = self._column(self.current, left, right) - 1
            canvas.draw_text(
                now_column,
                rail_y + 2,
                "now",
                Style(foreground=theme.accent_bright, background=surface),
                max_width=max(0, self.rect.right - 1 - now_column),
            )
        note = self.notes.get(self.level, "")
        note_end = rail_y + 3
        if note and rail_y + 3 < footer_y:
            note_style = Style(foreground=theme.subtle, background=surface)
            max_note_rows = max(1, (footer_y - 1) - (rail_y + 3))
            wrapped_note = wrap_words(note, max(1, room))
            if len(wrapped_note) > max_note_rows:
                wrapped_note = [
                    *wrapped_note[: max_note_rows - 1],
                    truncate(" ".join(wrapped_note[max_note_rows - 1 :]), room),
                ]
            for offset, row_text in enumerate(wrapped_note):
                canvas.draw_text(x, rail_y + 3 + offset, truncate(row_text, room), note_style, max_width=room)
            note_end = rail_y + 3 + len(wrapped_note) - 1
        if footer_y - 1 > note_end:
            draw_rule(canvas, theme, x, footer_y - 1, room, background=surface)
        draw_key_footer(canvas, theme, x, footer_y, room, _FOOTER_CANDIDATES, background=surface)

    def _draw_floating_badge(
        self,
        canvas: Canvas,
        y: int,
        x: int,
        room: int,
        knob: int,
        word: str,
        nearest: int,
        last: int,
        fx_mode: str,
        now: float,
        surface: str,
    ) -> None:
        theme = self.theme
        if fx_mode in _FX_LEVELS and room >= display_width(word) + 6:
            sparks = _ULTRA_SPARKS if fx_mode == "ultra" else _MAX_SPARKS
            step = int(now * (14 if fx_mode == "ultra" else 10))
            left_spark = sparks[step % len(sparks)]
            right_spark = sparks[(step + 2) % len(sparks)]
            pill_bg = (
                plasma_colour(theme, now * 0.5, surface=surface)
                if fx_mode == "ultra"
                else overdrive_colour(theme, 0.9, now * 0.7, surface=surface)
            )
            spark_fg = (
                plasma_colour(theme, now * 0.5 + 0.3, surface=surface)
                if fx_mode == "ultra"
                else blend(pill_bg, theme.text, 0.4)
            )
            spans = (
                Span(f"{left_spark} ", Style(foreground=spark_fg, background=surface, bold=True)),
                Span(f" {word} ", Style(foreground=accent_ink(theme, pill_bg), background=pill_bg, bold=True)),
                Span(f" {right_spark}", Style(foreground=spark_fg, background=surface, bold=True)),
            )
            total = sum(display_width(span.text) for span in spans)
            over = min(max(knob - total // 2, x), max(x, x + room - total))
            canvas.draw_spans(over, y, spans, max_width=room)
            return
        shown_word = truncate(word, room)
        over = min(max(knob - display_width(shown_word) // 2, x), max(x, x + room - display_width(shown_word)))
        canvas.draw_text(
            over,
            y,
            shown_word,
            Style(foreground=heat_colour(theme, nearest / last), background=surface, bold=True),
            max_width=room,
        )

    def _labels(self, canvas: Canvas, y: int, left: int, right: int, nearest: int, muted: Style) -> None:
        """Write each level under its node, skipping the ones that would run into a label already written.

        The level the knob is on is written first and never skipped, then the rest from the left, so on a
        narrow panel what is left is the knob's neighbourhood rather than an arbitrary run.
        """
        theme = self.theme
        taken: list[tuple[int, int]] = []
        order = [nearest] + [index for index in range(len(self.levels)) if index != nearest]
        for index in order:
            label = self.levels[index]
            width = display_width(label)
            start = self._column(index, left, right) - width // 2
            start = max(self.rect.x + 1, min(start, self.rect.right - 1 - width))
            if any(start < stop + 1 and first < start + width + 1 for first, stop in taken):
                continue
            taken.append((start, start + width))
            on = index == nearest
            style = Style(foreground=theme.text if on else theme.muted, background=theme.surface_alt, bold=on)
            canvas.draw_text(start, y, label, style, max_width=width)

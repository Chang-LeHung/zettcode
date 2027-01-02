"""The shell's two bars: what the header and the status line draw.

The bars are plugin segments, so this part owns only the generic loop and the
snapshot a segment builder reads. The builtin rows themselves ship as a plugin,
which is what leaves the shell with one renderer rather than one per row.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import replace
from time import monotonic
from typing import TYPE_CHECKING

from zettcode.plugin_api.state import (
    ActivityState,
    DisplayState,
    ModelState,
    SessionState,
    ShellContext,
    UiRegion,
    UiSegment,
    UiSide,
)
from zettcode.presenters import labels
from zettcode.presenters.labels import shortcut_slot
from zettcode.presenters.statusline import Row, StatusRow
from zettcode.tui import HEADER, SEPARATOR, Span, Style, TextLine, Theme
from zettcode.tui.render import blend, display_width
from zettcode.tui.widgets.chrome import accent_ink
from zettcode.wording import UNTITLED_SESSION

from ..agent.conversation.shimmer import ShimmerFrame
from .boot import _style_keycap
from .shell import ShellState
from .turns import plan_rows
from .widgets.chrome import cache_colour, context_colour
from .widgets.effort_page import bloom_background, heat_colour, overdrive_colour, plasma_colour

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.types import ModelInfo

#: The columns the status line keeps empty between its two sides, and the parts it gives up first, in order, when
#: the left side does not fit beside the keys.
STATUS_GAP = 2
SPARED_FIRST = ("speed", "cache", "tokens")
_EXTRA_SPARED = ("self-compact", "mode")
#: The standalone ``ultra`` word in the header's right label; a model name like ``gemini-ultra`` never matches.
_ULTRA_WORD = re.compile(r"(?:^|[\s\u00b7])(ultra)(?=$|[\s\u00b7])")


#: Percentage pattern used to colour cache-hit and context-window parts semantically.
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)%")


#: Width in cells of the inline status-bar context progress meter (20 cells * 8 sub-steps = 0.625% granularity).
_CTX_BAR_WIDTH = 20

#: Fractional left-fill block glyphs (0/8..8/8) for fine-grained context progress rendering.
_CTX_BLOCKS: tuple[str, ...] = (
    "",
    "\u258f",  # ▏ 1/8
    "\u258e",  # ▎ 2/8
    "\u258d",  # ▍ 3/8
    "\u258c",  # ▌ 4/8
    "\u258b",  # ▋ 5/8
    "\u258a",  # ▊ 6/8
    "\u2589",  # ▉ 7/8
    "\u2588",  # █ 8/8
)


def _context_bar_spans(
    text: str,
    context: ShellContext,
    theme: Theme,
    *,
    short_context: bool = False,
) -> tuple[Span, ...]:
    """Render the status-line context slot with a fine-grained gauge, compaction marker, and numbers."""
    muted = Style(foreground=theme.muted)
    subtle = Style(foreground=theme.subtle)
    match = _PERCENT.search(text)
    if not match:
        return (Span(text, muted),)
    pct = max(0.0, min(100.0, float(match.group(1))))
    model = context.model.config
    ext_usage = context.activity.external_usage
    is_external = ext_usage is not None
    window = ext_usage[1] if ext_usage is not None else (model.context_window if model is not None else None)
    compact_pct = None if is_external or model is None else float(model.compact_percent)
    trigger_pct = compact_pct if compact_pct is not None and 0.0 < compact_pct <= 100.0 else 100.0
    if pct >= trigger_pct:
        fill_fg = theme.error
        hot = True
    elif pct >= trigger_pct * 0.75:
        fill_fg = theme.warning
        hot = False
    else:
        fill_fg = theme.accent if pct < 60.0 else context_colour(theme, pct)
        hot = False

    pct_label = match.group(0)
    if short_context:
        return (
            Span("ctx ", muted),
            Span(pct_label, Style(foreground=fill_fg, bold=hot)),
        )

    total_eighths = _CTX_BAR_WIDTH * 8
    mark: int | None = None
    if compact_pct is not None and 0.0 < compact_pct < 100.0:
        # Place the marker at the cell boundary representing ``compact_pct`` (not shifted left by one cell),
        # so usage still 10% below compaction leaves clear empty cells before the line.
        mark = max(1, min(_CTX_BAR_WIDTH - 1, round(compact_pct / 100.0 * _CTX_BAR_WIDTH)))

    fill_eighths = 0 if pct <= 0.0 else max(1, min(total_eighths, round(pct / 100.0 * total_eighths)))
    if mark is not None and compact_pct is not None and pct < compact_pct:
        # Never touch the compaction marker cell before actually reaching the compaction threshold.
        fill_eighths = min(fill_eighths, mark * 8 - 1)

    full_cells, partial_eighths = divmod(fill_eighths, 8)
    passed = compact_pct is not None and pct >= compact_pct

    spans: list[Span] = [
        Span("ctx ", muted),
        Span(pct_label, Style(foreground=fill_fg, bold=hot)),
        Span(" ", muted),
    ]
    fill_style = Style(foreground=fill_fg, bold=hot)
    track_style = Style(foreground=theme.border)
    run_chars: list[str] = []
    run_style: Style | None = None
    for cell in range(_CTX_BAR_WIDTH):
        if mark is not None and cell == mark:
            if run_chars and run_style is not None:
                spans.append(Span("".join(run_chars), run_style))
                run_chars = []
                run_style = None
            spans.append(
                Span(
                    "\u2503" if passed else "\u2502",
                    Style(foreground=theme.error if passed else theme.warning, bold=passed),
                )
            )
            continue
        if cell < full_cells:
            ch = "\u2588"
            st = fill_style
        elif cell == full_cells and partial_eighths > 0:
            ch = _CTX_BLOCKS[partial_eighths]
            st = fill_style
        else:
            ch = "\u2591"
            st = track_style
        if run_style is st:
            run_chars.append(ch)
        else:
            if run_chars and run_style is not None:
                spans.append(Span("".join(run_chars), run_style))
            run_chars = [ch]
            run_style = st
    if run_chars and run_style is not None:
        spans.append(Span("".join(run_chars), run_style))

    # Keep the numeric token count alongside the bar, showing ``used/window`` when the window is known.
    count_start = text.find("(")
    count_end = text.rfind(")")
    if count_start != -1 and count_end > count_start:
        used_str = text[count_start + 1 : count_end]
        if window is not None and window > 0:
            from zettcode.presenters.text import compact_tokens

            spans.append(Span(f" {used_str}/{compact_tokens(window)}", subtle))
        else:
            spans.append(Span(f" ({used_str})", subtle))
    return tuple(spans)


def _style_shell_part(
    name: str,
    text: str,
    context: ShellContext,
    theme: Theme,
    *,
    short_context: bool = False,
) -> tuple[Span, ...]:
    """Style one builtin ``ShellRows`` part with vivid, balanced semantic hierarchy."""
    muted = Style(foreground=theme.muted)
    subtle = Style(foreground=theme.subtle)
    if name == "app":
        if text.startswith(HEADER):
            return (
                Span(HEADER, Style(foreground=theme.accent, bold=True)),
                Span(text[len(HEADER) :], muted),
            )
        return (Span(text, muted),)
    if name == "session":
        return (Span(text, Style(foreground=theme.text, bold=True)),)
    if name == "handle":
        return (Span(text, Style(foreground=theme.tools.message)),)
    if name == "workspace":
        return (Span(text, muted),)
    if name == "model":
        return (Span(text, muted if text == labels.NO_MODEL else Style(foreground=theme.tools.shell)),)
    if name == "effort":
        if text in ("high", "xhigh", "max", "ultra"):
            efforts = context.model.efforts
            if text in efforts and len(efforts) > 1:
                level = efforts.index(text)
                return (Span(text, Style(foreground=heat_colour(theme, level / (len(efforts) - 1)))),)
        return (Span(text, subtle),)
    if name == "state":
        head, sep, rest = text.partition(" ")
        icon_fg = theme.accent_bright if context.activity.busy else theme.accent
        word_fg = theme.text if context.activity.busy else theme.subtle
        if sep:
            return (Span(head, Style(foreground=icon_fg)), Span(f" {rest}", Style(foreground=word_fg)))
        return (Span(text, Style(foreground=icon_fg if context.activity.busy else word_fg)),)
    if name in ("permission", "mode"):
        if text in ("full", "bypass"):
            return (Span(text, Style(foreground=theme.warning, bold=True)),)
        if text == "safe":
            return (Span(text, Style(foreground=theme.addition, bold=True)),)
        return (Span(text, subtle),)
    if name == "tokens":
        parts: list[Span] = []
        for idx, token in enumerate(text.split(" ")):
            if idx:
                parts.append(Span(" ", muted))
            if token.startswith("\u2191"):
                parts.append(Span("\u2191", Style(foreground=theme.tools.search)))
                parts.append(Span(token[1:], subtle))
            elif token.startswith("\u2193"):
                parts.append(Span("\u2193", Style(foreground=theme.tools.subagent)))
                parts.append(Span(token[1:], subtle))
            else:
                parts.append(Span(token, subtle))
        return tuple(parts)
    if name == "speed":
        return (Span(text, Style(foreground=theme.accent_bright)),)
    if name == "cache":
        match = _PERCENT.search(text)
        if match:
            rate = max(0.0, min(1.0, float(match.group(1)) / 100.0))
            return (Span(text, Style(foreground=cache_colour(theme, rate))),)
        return (Span(text, muted),)
    if name == "ctx":
        return _context_bar_spans(text, context, theme, short_context=short_context)
    if name == "keys":
        return _style_keycap(text, theme)
    return (Span(text, muted),)


def _style_shell_row(
    row: Row,
    hidden: tuple[str, ...],
    context: ShellContext,
    theme: Theme,
    *,
    shortcut: str | None = None,
    short_context: bool = False,
) -> TextLine:
    """Turn a builtin ``ShellRows`` :class:`Row` into semantically styled spans with identical text."""
    muted = Style(foreground=theme.muted)
    if shortcut is not None:
        pieces = row.shown(hidden if shortcut else (*hidden, "keys"))
    else:
        pieces = row.shown(hidden)
    if not pieces:
        return TextLine(())
    spans: list[Span] = []
    for piece in pieces:
        if piece.glue:
            spans.append(Span(piece.glue, muted))
        part_name = piece.part.name
        part_text = piece.part.text
        if shortcut is not None and part_name == "keys":
            part_text = shortcut
        elif short_context and part_name == "ctx" and isinstance(row, StatusRow):
            part_text = part_text.partition(" (")[0]
        spans.extend(_style_shell_part(part_name, part_text, context, theme, short_context=short_context))
    if row.trail:
        spans.append(Span(row.trail, muted))
    return TextLine(tuple(spans))


def _build_header_left_row(
    session: SessionState,
    *,
    title_limit: int,
    workspace_limit: int | None,
) -> Row:
    """Build the builtin header-left ``Row`` with explicit title/workspace column limits."""
    rebuilt = Row(lead="  ")
    brand = f"{HEADER} zettcode {SEPARATOR} {session.harness}" if session.harness else f"{HEADER} zettcode"
    rebuilt.add("app", "", brand).gap()
    rebuilt.add("session", "", labels._fit(session.name, title_limit) if session.name else "")
    rebuilt.add("handle", "", f"@{session.handle}" if session.handle else "")
    rebuilt.add(
        "workspace",
        "",
        "" if workspace_limit == 0 else labels.compact_path(session.workspace, limit=workspace_limit),
    )
    return rebuilt


def _fit_header_left_row(
    context: ShellContext,
    row: Row,
    hidden: tuple[str, ...],
    room: int | None,
) -> tuple[Row, tuple[str, ...]]:
    """Adapt the builtin header-left ``Row`` to ``room`` while preserving part names for semantic styling."""
    default_text = row.text(hidden)
    if room is None or room <= 0 or not default_text:
        return row, hidden
    default_w = display_width(default_text)
    session = context.session
    title_shown = "session" not in hidden and bool(session.name)
    handle_shown = "handle" not in hidden and bool(session.handle)
    workspace_shown = "workspace" not in hidden

    if room > default_w:
        # Wide terminal: reclaim unused gap space so long session titles and paths are not cut needlessly.
        spare = room - default_w
        title_need = max(0, display_width(session.name) - labels.TITLE_COLUMNS) if title_shown else 0
        ws_full = labels.compact_path(session.workspace, limit=None) if workspace_shown else ""
        ws_default = labels.compact_path(session.workspace) if workspace_shown else ""
        ws_default_w = display_width(ws_default)
        ws_need = max(0, display_width(ws_full) - ws_default_w) if workspace_shown else 0
        if title_need == 0 and ws_need == 0:
            return row, hidden
        title_grow = min(spare, title_need)
        spare -= title_grow
        ws_grow = min(spare, ws_need)
        return (
            _build_header_left_row(
                session,
                title_limit=labels.TITLE_COLUMNS + title_grow,
                workspace_limit=ws_default_w + ws_grow,
            ),
            hidden,
        )

    if room < default_w:
        if room < 3:
            return Row(), hidden
        if room <= 4 and "app" not in hidden:
            tiny = Row(lead="  ")
            tiny.add("app", "", HEADER)
            return tiny, ()
        app_hidden = (*hidden, "session", "handle", "workspace")
        app_only = row.text(app_hidden)
        app_w = display_width(app_only)
        # Avoid cutting right inside the gap after the brand (`◈ zettcode …`) when no title chars fit.
        if app_only and app_w < room <= app_w + 3:
            return row, app_hidden

        # Balance a long session title beside @handle and/or workspace to prevent dangling `· …` or `/tmp/w…` stubs.
        if title_shown and display_width(session.name) > 18:
            ws_default_w = display_width(labels.compact_path(session.workspace)) if workspace_shown else 0
            # Try keeping title + handle + workspace (rebalancing a wide title down to >= 18 cols).
            if workspace_shown:
                without_ws = row.text((*hidden, "workspace"))
                ws_room = room - display_width(without_ws) - (3 if without_ws else 0)
                if ws_room < min(ws_default_w, 14):
                    target_ws = min(ws_default_w, 16)
                    overhead = (
                        display_width(
                            _build_header_left_row(session, title_limit=1, workspace_limit=target_ws).text(hidden)
                        )
                        - 1
                    )
                    rebalanced_title = room - overhead
                    if rebalanced_title >= 18 and rebalanced_title < labels.TITLE_COLUMNS:
                        fitted_row = _build_header_left_row(
                            session, title_limit=rebalanced_title, workspace_limit=target_ws
                        )
                        if display_width(fitted_row.text(hidden)) <= room:
                            return fitted_row, hidden
            # Next, drop workspace and keep title + @handle if both fit cleanly.
            if handle_shown:
                without_ws_hidden = (*hidden, "workspace")
                without_ws_handle = row.text((*hidden, "handle", "workspace"))
                handle_room = room - display_width(without_ws_handle) - (3 if without_ws_handle else 0)
                if handle_room < display_width(f"@{session.handle}"):
                    overhead = (
                        display_width(
                            _build_header_left_row(session, title_limit=1, workspace_limit=0).text(without_ws_hidden)
                        )
                        - 1
                    )
                    rebalanced_title = room - overhead
                    if rebalanced_title >= 18:
                        fitted_row = _build_header_left_row(session, title_limit=rebalanced_title, workspace_limit=0)
                        if display_width(fitted_row.text(without_ws_hidden)) <= room:
                            return fitted_row, without_ws_hidden

        # Finally, drop any trailing tiny stub (< 6 cols remaining for workspace or handle) cleanly.
        if workspace_shown:
            without_ws_hidden = (*hidden, "workspace")
            without_ws = row.text(without_ws_hidden)
            ws_room = room - display_width(without_ws) - (3 if without_ws else 0)
            if 0 <= ws_room < 6:
                if title_shown:
                    free_for_title = room - display_width(without_ws)
                    if free_for_title > 0 and display_width(session.name) > labels.TITLE_COLUMNS:
                        return (
                            _build_header_left_row(
                                session,
                                title_limit=labels.TITLE_COLUMNS + free_for_title,
                                workspace_limit=0,
                            ),
                            without_ws_hidden,
                        )
                return row, without_ws_hidden
        if handle_shown:
            without_hw_hidden = (*hidden, "handle", "workspace")
            without_hw = row.text(without_hw_hidden)
            handle_room = room - display_width(without_hw) - (3 if without_hw else 0)
            if 0 <= handle_room < 6:
                return row, without_hw_hidden

    return row, hidden


def _segment_cache_keys(segments: Sequence[UiSegment], context: ShellContext) -> tuple[object, ...] | None:
    """Return one hashable cache key per segment when every segment declares ``cache_key``.

    A plugin segment without ``cache_key`` (or one whose ``cache_key(context)`` returns ``None``,
    raises, or returns an unhashable value) opts out of cross-frame caching so the side is
    rebuilt on every paint.
    """
    keys: list[object] = []
    for segment in segments:
        key_fn = segment.cache_key
        if key_fn is None:
            return None
        try:
            part = key_fn(context)
        except Exception:
            return None
        if part is None:
            return None
        keys.append((segment.name, id(segment.builder), id(key_fn), part))
    combined = tuple(keys)
    try:
        hash(combined)
    except TypeError:
        return None
    return combined


class BarsMixin(ShellState):
    """Paint each row side from the segments the plugins registered."""

    #: Whether the last resting header paint carried the standalone ``ultra`` word the breath tints. The
    #: header paint records it and the root reads it, so the segment builders are not called an extra
    #: time outside the paint.
    _ultra_painted: bool = False
    #: Per-render-pass caches; a pass is identified by ``TuiApp.render_epoch`` and nothing is reused
    #: outside the pass that filled it.
    _model_now_cache: tuple[int, ModelInfo | None] | None = None
    _shell_context_cache: tuple[int, ShellContext] | None = None
    _side_epoch_cache: dict[tuple[object, ...], TextLine] | None = None
    _side_epoch_cache_epoch: int | None = None
    #: Last painted header-right width for the current render pass so header-left can size cleanly into the gap.
    _header_right_width_cache: tuple[int, int] | None = None
    #: Static builtin header sides keyed by ``(region, side)`` with the full displayed-state key.
    _static_side_cache: dict[tuple[str, str], tuple[tuple[object, ...], TextLine]] | None = None

    def _terminal_title(self) -> str:
        """Keep the brand marker, active harness slug, and app name when the active session changes."""
        active = self._workbench.active_session() if self._workbench is not None else None
        if active is not None and not active.is_primary_local:
            brand = (
                f"{HEADER} zettcode {SEPARATOR} {active.harness_id}"
                if active.runtime_kind == "external" and active.harness_id
                else f"{HEADER} zettcode"
            )
            return f"{brand} {SEPARATOR} {active.title or UNTITLED_SESSION}"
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
        """Lay the overdrive / plasma wave over the left header segment, character by character."""
        theme = self.app.theme
        ultra = frame.word == "ultra"
        presence = frame.presence
        spans: list[Span] = []
        column = 0
        for span in line.spans:
            for character in span.text:
                distance = frame.reach - 1 - column
                glow, core = frame.light(distance)
                c_glow, c_core = frame.counter_light(distance)
                total_glow = min(1.0, max(glow, c_glow) + glow * c_glow * 0.5)
                collision = min(1.0, glow * c_glow * 2.2)
                total_core = min(1.0, max(core, c_core) + collision * 0.85)
                colour = span.style.foreground or theme.muted
                bg = span.style.background
                if total_glow > 0.0:
                    wave_colour = (
                        plasma_colour(theme, frame.elapsed * 0.85 + column * 0.028)
                        if ultra
                        else overdrive_colour(theme, 0.85, frame.elapsed * 0.7 - column * 0.02)
                    )
                    halo = blend(wave_colour, theme.text, 0.25 if ultra else 0.35)
                    colour = blend(colour, halo, total_glow * 0.95 * presence)
                    colour = blend(colour, theme.text, total_core * presence)
                    bloom = bloom_background(theme, wave_colour, (total_glow * 0.65 + total_core * 0.5) * presence)
                    if bloom is not None:
                        bg = bloom
                bold = span.style.bold or total_core * presence > 0.42
                spans.append(Span(character, replace(span.style, foreground=colour, background=bg, bold=bold)))
                column += max(1, display_width(character))
        return TextLine(tuple(spans), metadata=line.metadata)

    def _header_gap(self, start: int, gap_width: int, total_width: int) -> TextLine:
        """Bridge the empty space between left and right header segments with light and stardust during shimmer."""
        frame = self._effort_gauge()
        if not isinstance(frame, ShimmerFrame) or gap_width <= 0:
            return TextLine(())
        theme = self.app.theme
        ultra = frame.word == "ultra"
        presence = frame.presence
        spans: list[Span] = []
        blank_run = 0
        plain = Style()
        # Keep a 2-column breathing gutter before the right-side header badges so sparks never abut them.
        active_width = gap_width - 2 if gap_width > 2 else gap_width
        for offset in range(gap_width):
            if offset >= active_width:
                blank_run += 1
                continue
            column = start + offset
            distance = total_width - 1 - column
            glow, core = frame.light(distance)
            c_glow, c_core = frame.counter_light(distance)
            total_glow = min(1.0, max(glow, c_glow) + glow * c_glow * 0.5)
            collision = min(1.0, glow * c_glow * 2.4)
            total_core = min(1.0, max(core, c_core) + collision * 0.9)
            intensity = min(1.0, (total_glow * 0.75 + total_core * 0.55) * presence)
            if intensity <= 0.04:
                blank_run += 1
                continue
            if blank_run:
                spans.append(Span(" " * blank_run, plain))
                blank_run = 0
            wave_colour = (
                plasma_colour(theme, frame.elapsed * 0.9 + column * 0.032)
                if ultra
                else overdrive_colour(theme, 0.8, frame.elapsed * 0.7 - column * 0.022)
            )
            bg = bloom_background(theme, wave_colour, intensity * (1.1 if ultra else 0.85))
            spark = frame.gap_spark(column, intensity)
            if spark != " ":
                fg = blend(wave_colour, theme.text, min(1.0, total_core * 0.85 + collision * 0.5))
                spans.append(
                    Span(spark, Style(foreground=fg, background=bg, bold=total_core > 0.35 or collision > 0.2))
                )
            else:
                spans.append(Span(" ", Style(background=bg)))
        if blank_run:
            spans.append(Span(" " * blank_run, plain))
        return TextLine(tuple(spans))

    def _active_effort(self) -> str:
        """Return the effective effort name for the active conversation (native, secondary, or foreground harness)."""
        wb = getattr(self, "_workbench", None)
        active = wb.active_session() if wb is not None else None
        if active is not None and not active.is_primary_local:
            return active.effort or self.client.effort or ""
        if self._foreground_choice is not None:
            return self._foreground_effort or ""
        return self.client.effort or ""

    @staticmethod
    def _carries_ultra(line: TextLine) -> bool:
        """Return whether ``line`` contains a standalone ``ultra`` word the breath can tint."""
        return any(_ULTRA_WORD.search(span.text) for span in line.spans)

    def _rests_on_ultra(self) -> bool:
        """Return whether the last resting header paint carried the standalone ``ultra`` word to breathe.

        The header paint records it in :attr:`_ultra_painted` and the root reads that, so what is painted
        as breathing and what wakes the frame loop cannot drift apart without rebuilding the line — and
        calling the plugins' segment builders an extra time outside the paint — on every tick.
        """
        return self._ultra_painted

    def _breathe_ultra(self, line: TextLine) -> TextLine:
        """Apply a calm, slow plasma breathing shimmer to the resting ``ultra`` effort label in the header."""
        active = (
            self._active_effort() == "ultra"
            and "effort" not in self.agent.runtime.config.statusline_hidden
            and self._carries_ultra(line)
        )
        painted = active and not self.app.reduced_motion
        if painted != self._ultra_painted:
            self._ultra_painted = painted
            self.root.sync_ultra_breathe()
        if not painted:
            return line
        theme = self.app.theme
        now = self.app.clock() if self.app is not None else monotonic()
        # Smooth ~4.5-second breathing cycle so the badge feels alive without being distracting.
        pulse = 0.5 + 0.5 * math.sin(now * 1.4)
        strength = 0.42 + 0.48 * pulse
        spans = list(line.spans)
        for index in range(len(spans) - 1, -1, -1):
            span = spans[index]
            matches = list(_ULTRA_WORD.finditer(span.text))
            if not matches:
                continue
            match = matches[-1]
            start, end = match.span(1)
            before = span.text[:start]
            word = span.text[start:end]
            after = span.text[end:]
            replaced: list[Span] = []
            if before:
                replaced.append(Span(before, span.style))
            base_fg = span.style.foreground or theme.muted
            for idx, ch in enumerate(word):
                hue = plasma_colour(theme, now * 0.22 + idx * 0.09)
                fg = blend(base_fg, hue, strength)
                if pulse > 0.72:
                    fg = blend(fg, theme.text, (pulse - 0.72) * 0.65)
                replaced.append(Span(ch, replace(span.style, foreground=fg, bold=pulse > 0.35)))
            if after:
                replaced.append(Span(after, span.style))
            spans[index : index + 1] = replaced
            return TextLine(tuple(spans), metadata=line.metadata)
        return line

    def _header_right(self) -> TextLine:
        """Put pending inbox and workbench badges first so they survive a narrow header."""
        line = self._model_header_right()
        parts: list[Span] = []
        for badge in (self._inbox_badge(), self._workbench_badge()):
            if badge.spans:
                if parts:
                    parts.append(Span(f" {SEPARATOR} "))
                parts.extend(badge.spans)
        if not parts:
            result = line
        elif line.width:
            candidate = TextLine((*parts, Span(f" {SEPARATOR} "), *line.spans))
            if candidate.width > self.app.width and self._effort_gauge() is None and self._foreground_choice is None:
                compact_line = self._side("header", "right", spare=("effort",))
                if compact_line.width and compact_line.width < line.width:
                    candidate = TextLine((*parts, Span(f" {SEPARATOR} "), *compact_line.spans))
            result = candidate
        else:
            parts.append(Span("  "))
            result = TextLine(tuple(parts))
        epoch = self._render_epoch()
        if epoch is not None:
            self._header_right_width_cache = (epoch, result.width)
        return result

    def _inbox_badge(self) -> TextLine:
        """One badge shared by the conversation header and the frame above panels."""
        count = self._needs_you_badge_count()
        if not count:
            return TextLine(())
        theme = self.app.theme
        return TextLine(
            (
                Span("●", Style(foreground=theme.error, bold=True)),
                Span(f" Needs you · {count}", Style(foreground=theme.text, bold=True)),
            )
        )

    def _external_mode(self) -> str:
        """Format external harness sandbox mode for the status line ``mode`` slot."""
        choice = self._foreground_choice
        if choice is None or choice.harness != "codex":
            return ""
        return "workspace-write" if self._foreground_workspace_write else "read-only"

    def _external_effort_style(self, effort_label: str, efforts: Sequence[str] = ()) -> Style:
        theme = self.app.theme
        if effort_label in ("high", "xhigh", "max", "ultra"):
            scale = tuple(efforts) or ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
            if effort_label in scale and len(scale) > 1:
                level = scale.index(effort_label)
                return Style(foreground=heat_colour(theme, level / (len(scale) - 1)))
        return Style(foreground=theme.subtle)

    def _external_header_spans(
        self,
        *,
        model_label: str,
        effort_label: str,
        collaboration: str,
        is_draft: bool,
        efforts: Sequence[str] = (),
    ) -> TextLine:
        """Build themed semantic spans for an external harness header while preserving exact text layout."""
        hidden = self.agent.runtime.config.statusline_hidden
        theme = self.app.theme
        muted = Style(foreground=theme.muted)
        subtle = Style(foreground=theme.subtle)
        spans: list[Span] = []
        if "model" not in hidden:
            shown_model = model_label or labels.NO_MODEL
            spans.append(Span(shown_model, Style(foreground=theme.tools.shell)))
            if model_label and effort_label and "effort" not in hidden:
                spans.append(Span(f" {SEPARATOR} ", muted))
                spans.append(Span(effort_label, self._external_effort_style(effort_label, efforts)))
        elif model_label and effort_label and "effort" not in hidden:
            spans.append(Span(effort_label, self._external_effort_style(effort_label, efforts)))
        if collaboration:
            if spans:
                spans.append(Span(f" {SEPARATOR} ", muted))
            spans.append(Span(collaboration, subtle))
        if is_draft:
            spans.append(Span(" (draft)" if spans else "(draft)", muted))
        if not spans:
            return TextLine(())
        spans.append(Span("  "))
        return self._breathe_ultra(TextLine(tuple(spans)))

    def _model_header_right(self) -> TextLine:
        """Return the header's right side: the plugins' segments, or the gauge.

        A switch between effort levels owns this row for the few seconds it animates:
        the model and the gauge take the place of the segments a plugin
        registered, which is a trade worth making for those seconds and the one
        moment a reader changed something here.
        """
        gauge = self._effort_gauge()
        wb = getattr(self, "_workbench", None)
        active = wb.active_session() if wb is not None else None
        if active is not None and not active.is_primary_local:
            if active.runtime_kind == "external":
                model_label = active.model or (active.harness_id or "")
                if isinstance(gauge, ShimmerFrame):
                    return self._shimmer_row(gauge, model_label)
                if gauge is not None:
                    return self._gauge_row(gauge, model_label)
                zero_draft_fn = getattr(self, "_is_secondary_zero_turn_draft", None)
                sec_is_draft = bool(zero_draft_fn(active)) if callable(zero_draft_fn) else active.session_id is None
                return self._external_header_spans(
                    model_label=model_label,
                    effort_label=active.effort or "",
                    collaboration=active.collaboration_mode.title() if active.harness_id == "codex" else "",
                    is_draft=sec_is_draft,
                )
            model = self._model_now()
            if gauge is None or model is None:
                return self._breathe_ultra(self._side("header", "right"))
            label = active.model or model.name
            if isinstance(gauge, ShimmerFrame):
                return self._shimmer_row(gauge, label)
            return self._gauge_row(gauge, label)
        if (choice := self._foreground_choice) is not None:
            model_label = self._foreground_model or choice.model
            if isinstance(gauge, ShimmerFrame):
                return self._shimmer_row(gauge, model_label)
            if gauge is not None:
                return self._gauge_row(gauge, model_label)
            fg_session = self._foreground_session
            zero_turn_fn = getattr(fg_session, "has_turns", None)
            is_draft = self._harness_draft or (fg_session is not None and callable(zero_turn_fn) and not zero_turn_fn())
            return self._external_header_spans(
                model_label=model_label,
                effort_label=self._foreground_effort or "",
                collaboration=self._foreground_collaboration.title() if choice.harness == "codex" else "",
                is_draft=is_draft,
                efforts=self._foreground_effort_levels,
            )
        model = self._model_now()
        if gauge is None or model is None:
            # Nothing to animate the model and the gauge around: a machine with no model has no levels to switch
            # between, so the segments a plugin registered stand.
            return self._breathe_ultra(self._side("header", "right"))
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
        """Paint the high-energy overdrive (``max``) or hypernova plasma (``ultra``) show on the header's right."""
        theme = self.app.theme
        muted = theme.muted
        groove = blend(theme.muted, theme.surface, 0.55)
        away = 1.0 - frame.presence
        ultra = frame.word == "ultra"
        last = max(1, frame.cells - 1)

        def wave_at(column: int) -> tuple[float, float, float, str]:
            distance = frame.width - 1 - column
            glow = frame.glow[column]
            core = frame.core[column]
            c_glow, c_core = frame.counter_light(distance)
            collision = min(1.0, glow * c_glow * 2.2)
            total_glow = min(1.0, max(glow, c_glow) + glow * c_glow * 0.45)
            total_core = min(1.0, max(core, c_core) + collision * 0.85 + frame.flash * 0.45)
            hue = (
                plasma_colour(theme, frame.elapsed * 0.9 - column * 0.045)
                if ultra
                else overdrive_colour(theme, 0.88, frame.elapsed * 0.75 - column * 0.03)
            )
            return total_glow, total_core, collision, hue

        def lit(steady: str, column: int, rest: str, *, ignited: bool | None = None) -> tuple[str, str | None, bool]:
            is_lit = frame.ignited[column] if ignited is None else ignited
            total_glow, total_core, collision, hue = wave_at(column)
            halo = blend(hue, theme.text, 0.28 if ultra else 0.35)
            colour = steady if is_lit else rest
            colour = blend(colour, halo, total_glow * 0.92)
            colour = blend(colour, theme.text, total_core)
            if frame.ignited[column]:
                colour = blend(colour, theme.text, frame.glitter[column] * 0.88)
            fg = blend(colour, rest, away)
            bloom_strength = (
                total_glow * 0.72 + total_core * 0.55 + collision * 0.5 + frame.flash * 0.4
            ) * frame.presence
            bg = bloom_background(theme, hue, bloom_strength)
            bold = total_core * frame.presence > 0.35 or collision > 0.25 or frame.glitter[column] > 0.65
            return fg, bg, bold

        spans: list[Span] = []
        column = 0
        for character in f"{name} {SEPARATOR} ":
            if column >= frame.lead:
                break
            _, _, _, hue = wave_at(column)
            steady = blend(muted, hue, 0.42 if ultra else 0.35)
            fg, bg, bold = lit(steady, column, muted)
            spans.append(Span(character, Style(foreground=fg, background=bg, bold=bold)))
            column += max(1, display_width(character))

        for index in range(frame.cells):
            column = frame.lead + index
            if index < frame.lit_cells and frame.ignited[column]:
                frac = index / last
                if ultra:
                    steady = plasma_colour(theme, frame.elapsed * 0.85 + frac * 0.8)
                else:
                    steady = blend(heat_colour(theme, frac), overdrive_colour(theme, frac, frame.elapsed * 0.7), 0.65)
                fg, bg, bold = lit(steady, column, groove)
                spans.append(Span("\u2501", Style(foreground=fg, background=bg, bold=bold or ultra)))
            else:
                fg, bg, _ = lit(groove, column, groove, ignited=False)
                spans.append(Span("\u2500", Style(foreground=fg, background=bg)))

        word_start = frame.word_start
        spark_left = word_start - 2
        spark_right = frame.width - 1

        # Space before left sparkle
        _, bg_pre, _ = lit(muted, word_start - 3, muted, ignited=False)
        spans.append(Span(" ", Style(foreground=muted, background=bg_pre)))

        # Left sparkle
        _, _, _, left_hue = wave_at(spark_left)
        fg_l, bg_l, _ = lit(blend(left_hue, theme.text, 0.35), spark_left, muted)
        spans.append(Span(frame.sparks[0], Style(foreground=fg_l, background=bg_l, bold=True)))

        # Space between left sparkle and word (becomes glowing badge pad when ignited)
        badge_strength = frame.presence * (0.92 if ultra else 0.62)
        word_hue = (
            plasma_colour(theme, frame.elapsed * 0.95) if ultra else overdrive_colour(theme, 0.95, frame.elapsed * 0.8)
        )
        word_ignited = all(frame.ignited[word_start + i] for i in range(len(frame.word)))
        pill_bg = blend(theme.surface, word_hue, badge_strength) if word_ignited and badge_strength > 0.18 else None
        spans.append(Span(" ", Style(foreground=muted, background=pill_bg)))

        # The word itself: dynamic neon/molten badge when ignited, fading cleanly back to resting header.
        for offset, character in enumerate(frame.word):
            at = word_start + offset
            total_glow, total_core, collision, col_hue = wave_at(at)
            if word_ignited and pill_bg is not None:
                cell_bg = blend(
                    theme.surface, col_hue if ultra else word_hue, min(1.0, badge_strength + total_core * 0.25)
                )
                ink = accent_ink(theme, cell_bg)
                if total_core > 0.55 or collision > 0.3:
                    ink = blend(ink, theme.text, 0.35)
                fg = blend(ink, muted, away)
                spans.append(Span(character, Style(foreground=fg, background=cell_bg, bold=True)))
            else:
                steady = col_hue if ultra else overdrive_colour(theme, 0.9, frame.elapsed * 0.7)
                fg, bg, _ = lit(steady, at, muted)
                spans.append(Span(character, Style(foreground=fg, background=bg, bold=frame.ignited[at])))

        spans.append(Span(" ", Style(foreground=muted, background=pill_bg)))

        # Right sparkle
        _, _, _, right_hue = wave_at(spark_right)
        fg_r, bg_r, _ = lit(blend(right_hue, theme.text, 0.35), spark_right, muted)
        spans.append(Span(frame.sparks[1], Style(foreground=fg_r, background=bg_r, bold=True)))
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
        if short.width <= room:
            return short
        for count, _ in enumerate(_EXTRA_SPARED, 1):
            spared = (*SPARED_FIRST, *_EXTRA_SPARED[:count])
            candidate = self._side("status", "left", spare=spared, short_context=True)
            if candidate.width <= room:
                return candidate
            short = candidate
        return short

    def _status_right(self) -> TextLine:
        """Show one shortcut at a time in the keys slot unless the lower-left sidebar footer carries them."""
        shortcut = ""
        sidebar_shown = getattr(self, "_sidebar_shown_now", None)
        sidebar = getattr(self, "_sidebar", None)
        top = next((screen for screen in reversed(self.app.screens) if screen.interactive), self.app.screens.base)
        footer_visible = (
            sidebar is not None and callable(getattr(sidebar, "footer_visible", None)) and sidebar.footer_visible()
        )
        footer_owns_shortcuts = (
            callable(sidebar_shown)
            and sidebar_shown()
            and footer_visible
            and top is self.app.screens.base
            and not (sidebar is not None and self.app.focused_widget() is sidebar)
        )
        if not footer_owns_shortcuts:
            shortcut_width = self.app.width
            # On narrow terminals (30..59 cols), reserve room for essential left status (state + ctx)
            # so a long shortcut hint does not truncate the activity indicator or context share.
            if 30 <= shortcut_width < 60:
                min_left = self._side("status", "left", spare=SPARED_FIRST, short_context=True).width
                shortcut_width = max(0, shortcut_width - min_left - STATUS_GAP)
            shortcut = shortcut_slot(self._status_shortcuts(), shortcut_width, self.root.shortcut_index)
        return self._side("status", "right", shortcut=shortcut)

    def _render_epoch(self) -> int | None:
        """Return the current render-pass number, or ``None`` outside a paint."""
        try:
            app = self.app
            if app is None or app.rendering is not True:
                return None
            epoch = app.render_epoch
        except AttributeError:
            return None
        return epoch if isinstance(epoch, int) else None

    def _model_now(self) -> ModelInfo | None:
        """Return the active model, read once per render pass so all bar sides share it."""
        epoch = self._render_epoch()
        if epoch is None:
            self._model_now_cache = None
            return self.model
        cached = self._model_now_cache
        if cached is not None and cached[0] == epoch:
            return cached[1]
        model = self.model
        self._model_now_cache = (epoch, model)
        return model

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

        One render pass reuses a side it already painted for the same arguments; outside a
        paint every call builds its line fresh.
        """
        epoch = self._render_epoch()
        if epoch is None:
            self._side_epoch_cache = None
            self._side_epoch_cache_epoch = None
            return self._draw_side(region, side, spare, shortcut=shortcut, short_context=short_context)
        if self._side_epoch_cache is None or self._side_epoch_cache_epoch != epoch:
            self._side_epoch_cache = {}
            self._side_epoch_cache_epoch = epoch
        cache = self._side_epoch_cache
        key = (region, side, spare, shortcut, short_context)
        line = cache.get(key)
        if line is not None:
            return line
        line = self._draw_side(region, side, spare, shortcut=shortcut, short_context=short_context)
        cache[key] = line
        return line

    def _header_left_room(self) -> int | None:
        """Return the column budget available to the header's left side during a render pass, if known."""
        epoch = self._render_epoch()
        if epoch is None:
            return None
        cached = self._header_right_width_cache
        if cached is None or cached[0] != epoch:
            return None
        return max(0, self.app.width - cached[1] - STATUS_GAP)

    def _draw_side(
        self,
        region: UiRegion,
        side: UiSide,
        spare: tuple[str, ...],
        *,
        shortcut: str | None,
        short_context: bool,
    ) -> TextLine:
        row = next((row for row in self._plugin_rows if row.region == region), None)
        segments = () if row is None else (row.left if side == "left" else row.right)
        if not segments:
            return TextLine(())
        header_room = self._header_left_room() if region == "header" and side == "left" else None
        if (
            not spare
            and self._render_epoch() is not None
            and all(segment.cache_key is not None for segment in segments)
        ):
            context = self._shell_context()
            seg_keys = _segment_cache_keys(segments, context)
            if seg_keys is not None:
                key = (
                    seg_keys,
                    tuple(context.config.statusline_hidden),
                    context.display.theme,
                    region,
                    side,
                    spare,
                    shortcut,
                    short_context,
                    header_room,
                )
                cache = self._static_side_cache
                if cache is None:
                    cache = {}
                    self._static_side_cache = cache
                cached = cache.get((region, side))
                if cached is not None and cached[0] == key:
                    return cached[1]
                line = self._paint_side(
                    segments,
                    context,
                    spare=spare,
                    shortcut=shortcut,
                    short_context=short_context,
                    header_room=header_room,
                )
                cache[(region, side)] = (key, line)
                return line
        return self._paint_side(
            segments,
            None,
            spare=spare,
            shortcut=shortcut,
            short_context=short_context,
            header_room=header_room,
        )

    def _paint_side(
        self,
        segments: tuple[UiSegment, ...],
        context: ShellContext | None,
        *,
        spare: tuple[str, ...],
        shortcut: str | None,
        short_context: bool,
        header_room: int | None = None,
    ) -> TextLine:
        style = Style(foreground=self.app.theme.muted)
        hidden = (*self.agent.runtime.config.statusline_hidden, *spare)
        rendered: list[tuple[UiSegment, object, bool]] = []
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
            if overrides:
                rendered.clear()
            rendered.append((segment, value, overrides))

        # When header-left has companion plugin segments (e.g. git-status), measure their width first so the
        # builtin header-left row can still dynamically expand into (or shrink for) the remaining room.
        sep_width = display_width(f" {SEPARATOR} ")
        converted: list[TextLine | None] = [None] * len(rendered)
        deferred_header_idx: int | None = None
        for idx, (segment, seg_value, _overrides) in enumerate(rendered):
            if isinstance(seg_value, Row):
                assert context is not None
                if (
                    header_room is not None
                    and segment.name == "header_left"
                    and deferred_header_idx is None
                    and seg_value.text(())
                    == labels.header_left(
                        context.session.workspace,
                        context.session.name,
                        context.session.handle,
                        harness=context.session.harness,
                    ).text(())
                ):
                    deferred_header_idx = idx
                    continue
                seg_value = _style_shell_row(
                    seg_value,
                    hidden,
                    context,
                    self.app.theme,
                    shortcut=shortcut,
                    short_context=short_context,
                )
            line = (
                seg_value
                if isinstance(seg_value, TextLine)
                else TextLine((Span(str(seg_value)),))
                if seg_value
                else None
            )
            if line is not None and line.width:
                converted[idx] = line

        if deferred_header_idx is not None:
            assert context is not None and header_room is not None
            _, raw_row, _ = rendered[deferred_header_idx]
            assert isinstance(raw_row, Row)
            other_lines = [
                line for idx, line in enumerate(converted) if idx != deferred_header_idx and line is not None
            ]
            other_width = sum(line.width for line in other_lines) + len(other_lines) * sep_width
            builtin_room = max(0, header_room - other_width)
            if builtin_room > 0:
                fitted_row, effective_hidden = _fit_header_left_row(context, raw_row, hidden, builtin_room)
                line = _style_shell_row(fitted_row, effective_hidden, context, self.app.theme)
                if line.width:
                    converted[deferred_header_idx] = line

        spans: list[Span] = []
        for line in converted:
            if line is None:
                continue
            if spans:
                spans.append(Span(f" {SEPARATOR} ", style))
            spans.extend(line.spans)
        return TextLine(tuple(spans))

    def _shell_context(self) -> ShellContext:
        """Snapshot what a plugin's segment builder reads, shared across one render pass."""
        epoch = self._render_epoch()
        if epoch is None:
            self._shell_context_cache = None
            return self._build_shell_context()
        cached = self._shell_context_cache
        if cached is not None and cached[0] == epoch:
            return cached[1]
        context = self._build_shell_context()
        self._shell_context_cache = (epoch, context)
        return context

    def _build_shell_context(self) -> ShellContext:
        """Build a fresh snapshot of what a plugin's segment builder reads."""
        model_now = self._model_now()
        active = self._workbench.active_session() if self._workbench is not None else None
        if active is not None and not active.is_primary_local:
            harness_id = (active.harness_id or "") if active.runtime_kind == "external" else ""
            sec_model = (
                None
                if harness_id
                else next(
                    (m for m in self.client.models if active.model in (m.name, m.model)),
                    model_now,
                )
            )
            ext_usage = active.external_usage if harness_id else None
            ext_mode = ("workspace-write" if active.workspace_write else "read-only") if harness_id == "codex" else ""
            return ShellContext(
                config=self.agent.runtime.config,
                session=SessionState(
                    id=active.session_id or active.key,
                    title=active.title,
                    name=active.title or UNTITLED_SESSION,
                    workspace=active.workspace,
                    handle="",
                    harness=harness_id,
                ),
                model=ModelState(
                    config=sec_model,
                    name=active.model or ("" if model_now is None else model_now.name),
                    effort=(active.effort or "")
                    if harness_id
                    else (active.effort if active.effort is not None else self.client.effort),
                    efforts=() if harness_id else self.client.efforts,
                ),
                activity=ActivityState(
                    busy=self._busy,
                    status=self._activity,
                    note=self._note,
                    auto_shell=False
                    if harness_id
                    else (active.permission or active.effective_permission or self.client.permission) == "full",
                    permission=""
                    if harness_id
                    else (active.permission or active.effective_permission or self.client.permission),
                    self_compact=False if harness_id else self.client.self_compaction,
                    usage=active.usage,
                    tasks=active.tasks,
                    frame=self.transcript.frame,
                    external_usage=(
                        (
                            ext_usage.context,
                            ext_usage.window,
                            ext_usage.cache.rate if ext_usage.cache is not None else None,
                        )
                        if ext_usage is not None
                        else None
                    ),
                    external_mode=ext_mode,
                    external_tokens=(ext_usage.sent, ext_usage.made) if ext_usage is not None else None,
                    external_speed=ext_usage.output_rate if ext_usage is not None else None,
                ),
                display=DisplayState(
                    theme=self.app.theme,
                    width=self.app.width,
                    height=self.app.height,
                    screen=self.app.screens.top.name,
                    scrolled_up=self.view.scrolled_up,
                ),
            )
        model = model_now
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
                tasks=(
                    self._foreground_tasks
                    if choice is not None
                    else (plan_rows(raw_tasks) if (raw_tasks := self.client.session.tasks()) else ())
                ),
                frame=self.transcript.frame,
                external_usage=(
                    (external.context, external.window, external.cache.rate if external.cache is not None else None)
                    if external is not None
                    else None
                ),
                external_mode=self._external_mode(),
                external_tokens=(external.sent, external.made) if external is not None else None,
                external_speed=external.output_rate if external is not None else None,
            ),
            display=DisplayState(
                theme=self.app.theme,
                width=self.app.width,
                height=self.app.height,
                screen=self.app.screens.top.name,
                scrolled_up=self.view.scrolled_up,
            ),
        )

"""The page ``/context`` opens: how full the window is, and where the tokens in it went."""

from __future__ import annotations

import math
import textwrap
from collections.abc import Callable, Sequence
from pathlib import PurePath
from time import monotonic

from zettcode.budget import CHARS_PER_TOKEN, SOURCES
from zettcode.presenters.labels import compact_path
from zettcode.presenters.usage_charts import fit, meter
from zettcode.sdk.types import ContextReport
from zettcode.tui import BAR_FULL, KeyEvent, MouseAction, MouseEvent, Style, Widget
from zettcode.tui.render import blend, display_width, relative_luminance, truncate
from zettcode.tui.widgets.chrome import KeyHint, accent_ink, draw_key_footer, draw_rule, heat_colour

from . import context_charts as charts

#: Rows above the horizontal rule that separates the header from the body: a blank, the title, the directory
#: the session works in, and the file it is stored in.
HEAD_ROWS = 4

#: Columns a path's label takes before the path, so the two paths line up.
PATH_LABEL = 11

#: Columns a path needs of its own before the label is worth the room; narrower than this, the path is drawn alone.
PATH_LEAST = 8

#: How far a mouse-wheel notch moves the body.
WHEEL_ROWS = 3

#: How far ← and → move the share the window is compacted at: five percent a press, to a multiple of five.
PERCENT_STEP = 5
PERCENT_LEAST = 1

#: Seconds the knob takes to travel to the share it was sent to; the same as the other panels' knobs.
SLIDE_SECONDS = 0.42

#: The columns the label before the rail takes, the most the rail is drawn across, and the least.
LABEL_WIDTH = 13
RAIL_MAX = 72
RAIL_MIN = 10

#: Columns kept beside the number for what the share was, when the rail has room to spare for it.
NOTE_WIDTH = 10

#: Characters of the rail: the lit stretch, the groove ahead, the knob, and the mark where it began.
LIT, GROOVE, KNOB, ORIGIN = "\u2501", "\u2500", "\u25cf", "\u2506"


class ContextPage(Widget):
    """A full-screen page that shows what the next request is made of.

    Shape::

        Context  Opus 5                              <- title and model
        Workspace  ~/projects/api                    <- the directory the tools work in
        Session    …/01a145fa/data.jsonl             <- where this session is stored, shortened from the left
        Window   17,926 / 200,000 tokens   9.0% full
        ██▌░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░
                                            ▲ compacts at 160,000 tokens (80.0%)
        Used               17,926    9.0%
        Until compaction  142,074   71.0%
        Free in window    182,074   91.0%

        Where it goes   how the 17,926 tokens divide between sources
        ██████████████████████████▓▓▓▓▓▒▒▒░                  <- the sources, side by side
          Source               Tokens   Share  Items
        ■ System prompt         2,700   15.1%      1
        …
        esc back

    The gauge answers how full the window is and warms as the request nears the point where it
    is compacted, so a reader sees the trouble coming rather than the number. The bar and the rows
    under it answer a different question, where the tokens went, and divide the request rather than
    the window: a source is a share of the request and not of the model. The two ratios are never
    drawn on one scale. The total is the provider's whenever it reported one; the local count only
    supplies the proportions, so the rows add up to it exactly.

    The page paints on every frame from the lines the chart module describes, so a resize costs
    nothing but a repaint, and a terminal too short for all of it scrolls.

    When it is given the share the window is compacted at, a row above the keys shows it as a rail with
    a knob, and ← → slide the knob by five percent (a click on the rail sends it there):
    the rail runs through the theme's colours from calm to hot, the knob is a single dot that slides along it,
    and the mark under the gauge glides with it, from the clock and not from a frame count. Nothing is
    written until Enter, and Escape leaves the model as it was.
    """

    opaque = True

    def __init__(
        self,
        report: ContextReport,
        *,
        path: PurePath | None = None,
        workspace: PurePath | None = None,
        model: str = "",
        trigger: int | None = None,
        compact_percent: float | None = None,
        cache_hit_rate: float | None = None,
        cache_read_tokens: int = 0,
        on_apply: Callable[[float], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        """Hold the report to draw.

        Args:
            report: Breakdown to show, as produced by the context extension.
            path: File this session is stored in. The home directory collapses to ``~``; a line
                too long for the page keeps its end, so a narrow terminal still shows the file.
            workspace: Directory this session works in, and the one the tools resolve relative
                paths against. Shown the way ``path`` is: a long one keeps its end, which is the
                part that names the project.
            model: The model the window belongs to, shown beside the title.
            trigger: Tokens at which a request is compacted; the gauge marks it. ``None`` for a
                model that is never compacted.
            compact_percent: The share of the window at which a request is compacted, to be moved with ← →.
                ``None`` leaves the page a read-only report, and the mark is drawn at ``trigger``.
            on_apply: Receives the share when Enter is pressed on one that was moved; it owns closing the page.
            on_cancel: Called on Escape instead of the page popping itself, for an owner that
                keeps its own screen stack.
        """
        super().__init__()
        self.report = report
        self.path = path
        self.workspace = workspace
        self.model = model
        self.trigger = trigger
        self.start_percent = compact_percent
        self.percent = compact_percent
        self.cache_hit_rate = cache_hit_rate
        self.cache_read_tokens = cache_read_tokens
        #: Where the knob set off from, when it set off, and whether it is still on its way.
        self._origin = compact_percent
        self._set_off = 0.0
        self._moving = False
        self._token = f"context-panel:{id(self)}"
        #: Where the rail was drawn last (left column, row, width), for a click to land on.
        self._rail: tuple[int, int, int] | None = None
        self.on_apply = on_apply
        self.on_cancel = on_cancel
        self.offset = 0
        self._body_rows = 0
        self._lines_cache_key: tuple[object, ...] | None = None
        self._lines_cache: list[charts.Line] = []
        self._style_cache_key: tuple[object, ...] | None = None
        self._style_cache: dict[str, Style] = {}
        self._rail_cache_key: tuple[object, ...] | None = None
        self._rail_styles: tuple[tuple[Style, Style], ...] = ()
        self._load_tasks: tuple[object, ...] = ()
        self._closed = False

    def set_report(self, report: ContextReport) -> None:
        """Replace the displayed report in place (used when progressive loading finishes)."""
        if self._closed:
            return
        self.report = report
        self._lines_cache_key = None
        if self.app is not None:
            self.app.invalidate()

    def attach_loader(self, *tasks: object) -> None:
        """Bind background loader tasks so all are cancelled if the page closes early."""
        self._load_tasks = tuple(task for task in tasks if task is not None)

    @property
    def focusable(self) -> bool:
        """Take the keyboard when the page opens, so its keys work without a click."""
        return True

    @property
    def title(self) -> str:
        """Return the heading: the page's name and how much of the window the request fills."""
        if self.report.window <= 0:
            return f"Context  {self.report.used:,} tokens"
        return f"Context  {self.report.used:,} / {self.report.window:,} tokens"

    @property
    def _vendor_only(self) -> bool:
        """Return whether this report carries vendor-reported totals without native per-bucket shares."""
        return not self.report.shares and self.report.from_provider and not self.report.partial

    def lines(self, width: int) -> list[charts.Line]:
        """Return the responsive body at ``width`` columns, cached across scroll and unchanged frames."""
        key = (
            width,
            self.report,
            self._trigger(),
            self.cache_hit_rate,
            self.cache_read_tokens,
        )
        if self._lines_cache_key == key:
            return self._lines_cache
        body = self._window_lines(width)
        body.extend(([], *self._makeup_lines(width), [], *self._note_lines(width)))
        self._lines_cache_key = key
        self._lines_cache = body
        return body

    @staticmethod
    def _fitted(width: int, candidates: Sequence[charts.Line]) -> charts.Line:
        for line in candidates:
            if display_width("".join(text for text, _ in line)) <= width:
                return line
        return candidates[-1]

    def _window_lines(self, width: int) -> list[charts.Line]:
        """Return the full-width window gauge, compaction mark, and responsive window metrics."""
        report = self.report
        trigger = self._trigger()
        cells = max(1, width)
        used = report.used
        if report.window <= 0:
            unbounded: list[charts.Line] = [
                self._fitted(
                    width,
                    [
                        [
                            ("\u25c6 ", "accent"),
                            ("Context", "heading"),
                            (f"   {used:,} tokens", "value"),
                            ("   window unreported by vendor", "subtle"),
                        ],
                        [
                            ("Context", "heading"),
                            (f"   {used:,} tokens", "value"),
                            ("   window unreported", "subtle"),
                        ],
                        [(f"{used:,} tokens", "value")],
                    ],
                ),
                [],
                [("\u25cf ", "accent"), ("Used ", "subtle"), (f"{used:,}", "value")],
            ]
            if self.cache_hit_rate is not None:
                unbounded.append(
                    [
                        ("\u25c6 ", "accent"),
                        ("Cache hit ", "subtle"),
                        (f"{self.cache_read_tokens:,}", "text"),
                        (f"  {self.cache_hit_rate * 100:.1f}%", "accent"),
                    ]
                )
            return unbounded
        limit = min(trigger, report.window) if trigger else report.window
        role = charts.gauge_role(used, limit)
        lines: list[charts.Line] = [
            self._fitted(
                width,
                [
                    [
                        ("\u25c6 ", "accent"),
                        ("Window", "heading"),
                        (f"   {used:,} / {report.window:,} tokens", "value"),
                        (f"   {charts.percent(used, report.window)} full", role),
                    ],
                    [
                        ("Window", "heading"),
                        (f"   {used:,} / {report.window:,}", "value"),
                        (f"   {charts.percent(used, report.window)}", role),
                    ],
                    [(f"{used:,} / {report.window:,}", "value"), (f"  {charts.percent(used, report.window)}", role)],
                ],
            ),
            meter(used, report.window, cells, role),
        ]
        if trigger and report.window > 0:
            position = min(cells - 1, max(0, round(limit / report.window * cells) - 1))
            share = charts.percent(limit, report.window)
            for label in (f"compacts at {limit:,} tokens ({share})", f"compacts at {limit:,}", share):
                reach = display_width(label)
                if position + 2 + reach <= cells:
                    lines.append([(" " * position, "muted"), (charts.MARK + " ", "mark"), (label, "subtle")])
                    break
                if reach + 2 <= position + 1:
                    lines.append(
                        [(" " * (position + 1 - reach - 2), "muted"), (label + " ", "subtle"), (charts.MARK, "mark")]
                    )
                    break
            else:
                lines.append([(" " * position, "muted"), (charts.MARK, "mark")])
        lines.append([])

        metric_rows: list[tuple[str, str, int, str, str]] = [
            ("\u25cf ", "Used", used, charts.percent(used, report.window), role),
        ]
        if trigger:
            until = max(0, limit - used)
            metric_rows.append(("\u25d0 ", "Until compaction", until, charts.percent(until, report.window), "mark"))
        free = max(0, report.window - used)
        metric_rows.append(("\u25cb ", "Free in window", free, charts.percent(free, report.window), "gauge_calm"))
        if self.cache_hit_rate is not None:
            metric_rows.append(
                ("\u25c6 ", "Cache hit", self.cache_read_tokens, f"{self.cache_hit_rate * 100:.1f}%", "accent")
            )

        digits = len(f"{report.window:,}")
        if self.cache_hit_rate is not None:
            digits = max(digits, len(f"{self.cache_read_tokens:,}"))
        share_w = charts.SHARE

        def format_compact(item: tuple[str, str, int, str, str]) -> charts.Line:
            glyph, label, tokens, pct_text, colour = item
            val_role = "value" if label == "Used" else "text"
            pct_role = colour if label in ("Used", "Cache hit") else "subtle"
            return [
                (glyph, colour),
                (label + " ", "subtle"),
                (f"{tokens:,}", val_role),
                (f"  {pct_text}", pct_role),
            ]

        # On wide terminals fit all window metrics onto one evenly spaced horizontal row to avoid blank canyons.
        compact_cells = [format_compact(item) for item in metric_rows]
        compact_widths = [sum(display_width(t) for t, _ in cell) for cell in compact_cells]
        min_row_gap = 4
        if (
            width >= 120
            and len(metric_rows) >= 3
            and sum(compact_widths) + min_row_gap * (len(metric_rows) - 1) <= width
        ):
            gap = min(8, (width - sum(compact_widths)) // (len(metric_rows) - 1))
            row_line: charts.Line = []
            for idx, cell in enumerate(compact_cells):
                if idx > 0:
                    row_line.append((" " * gap, "text"))
                row_line.extend(cell)
            lines.append(row_line)
        elif width >= 96 and len(metric_rows) >= 3:
            col_gap = 6
            col_w = min((width - col_gap) // 2, 48)
            names = max(8, min(18, col_w - 2 - digits - 2 - share_w - 1))

            def format_cell(item: tuple[str, str, int, str, str]) -> charts.Line:
                glyph, label, tokens, pct_text, colour = item
                val_role = "value" if label == "Used" else "text"
                pct_role = colour if label in ("Used", "Cache hit") else "subtle"
                return [
                    (glyph, colour),
                    (fit(label, names) + " ", "subtle"),
                    (f"{tokens:>{digits},}", val_role),
                    (f"  {pct_text:>{share_w}}", pct_role),
                ]

            for idx in range(0, len(metric_rows), 2):
                left_cell = format_cell(metric_rows[idx])
                if idx + 1 < len(metric_rows):
                    left_w = sum(display_width(t) for t, _ in left_cell)
                    pad = " " * max(col_gap, col_w + col_gap - left_w)
                    lines.append([*left_cell, (pad, "text"), *format_cell(metric_rows[idx + 1])])
                else:
                    lines.append(left_cell)
        else:
            names = max(4, min(17, width - 2 - digits - 2 - share_w - 1))
            for glyph, label, tokens, pct_text, colour in metric_rows:
                val_role = "value" if label == "Used" else "text"
                pct_role = colour if label in ("Used", "Cache hit") else "subtle"
                lines.append(
                    [
                        (glyph, colour),
                        (fit(label, names) + " ", "subtle"),
                        (f"{tokens:>{digits},}", val_role),
                        (f"  {pct_text:>{share_w}}", pct_role),
                    ]
                )
        return lines

    def _makeup_lines(self, width: int) -> list[charts.Line]:
        """Return the full-width stacked source bar and full-width aligned breakdown table."""
        report = self.report
        if self._vendor_only:
            heading: charts.Line = [("\u25c6 ", "accent"), ("Vendor-reported context", "heading")]
            detail = (
                "Per-bucket source breakdown (system prompt, tool schemas, history bytes) is not reported "
                "by this external harness; only the vendor-reported context total is shown."
            )
            wrapped = [[(row, "subtle")] for row in textwrap.wrap(detail, max(10, width))]
            return [heading, [], *wrapped]
        cells = max(1, width)
        measured = report.measured
        tokens = charts.tokens_by_source(report)
        present = [share for share in report.shares if share.tokens > 0]
        total = report.used if charts.divides_the_total(report) else report.measured
        lines: list[charts.Line] = [
            self._fitted(
                width,
                [
                    [
                        ("\u25c6 ", "accent"),
                        ("Where it goes", "heading"),
                        (f"   how the {total:,} tokens divide between sources", "subtle"),
                    ],
                    [("\u25c6 ", "accent"), ("Where it goes", "heading"), (f"   {total:,} tokens", "subtle")],
                    [("Where it goes", "heading")],
                ],
            ),
            [
                (BAR_FULL * count, charts.SOURCE_ROLES[share.name])
                for share, count in zip(
                    present, charts.allocate([share.tokens for share in present], cells), strict=True
                )
                if count
            ]
            or [(" " * cells, "track")],
            [],
        ]

        counted = {share.name: share for share in report.shares}
        visible_names = [
            name for name in SOURCES if name in counted or (report.partial and name in charts.FROM_THE_REQUEST)
        ]
        natural_name = max((display_width(name) for name in visible_names), default=charts.NAME)
        pending_w = len("pending") if report.partial else 0
        tokens_w = max(len("Tokens"), pending_w, *(len(f"{tokens[n]:,}") for n in tokens), 0)
        share_w = charts.SHARE
        items_w = max(charts.ITEMS, *(len(str(share.items)) for share in report.shares), 0)
        base_others = 2 + 2 + tokens_w + 2 + share_w
        # Keep every source name whole before spending width on the item counts.
        items_shown = width >= base_others + max(charts.NAME, natural_name) + 2 + items_w
        others = base_others + (2 + items_w if items_shown else 0)
        name_width = max(8, min(max(charts.NAME, natural_name), width - others))
        track = width - (others + name_width + 2)
        track = track if track >= 6 else 0

        head = " " * 2 + fit("Source", name_width) + "  "
        head += (" " * (track + 2)) if track else ""
        head += fit("Tokens", tokens_w, right=True) + "  " + fit("Share", share_w, right=True)
        head += "  " + fit("Items", items_w, right=True) if items_shown else ""
        lines.append([(head, "muted")])

        for name in visible_names:
            share = counted.get(name)
            role = charts.SOURCE_ROLES[name]
            line: charts.Line = [
                (charts.SWATCH if share is not None else "\u00b7", role if share is not None else "muted")
            ]
            line.append((" ", "text"))
            line.append((fit(name, name_width), "text" if share is not None else "muted"))
            line.append(("  ", "text"))
            if share is None:
                if track:
                    line.append((" " * (track + 2), "text"))
                line.append((fit("pending", tokens_w, right=True), "muted"))
                line.append(("  " + fit("\u2014", share_w, right=True), "muted"))
                if items_shown:
                    line.append(("  " + fit("\u2014", items_w, right=True), "muted"))
            else:
                if track:
                    line.extend(meter(share.tokens, measured, track, role))
                    line.append(("  ", "text"))
                line.append((f"{tokens[name]:>{tokens_w},}", "text"))
                line.append((f"  {charts.percent(share.tokens, measured):>{share_w}}", f"{role}_share"))
                if items_shown:
                    line.append((f"  {share.items:>{items_w}}", "muted"))
            lines.append(line)
        return lines

    def _note_lines(self, width: int) -> list[charts.Line]:
        """Return explanatory notes wrapped to the full available page width."""
        report = self.report
        if self._vendor_only:
            words = (
                f"Totals come directly from {report.measured_by}, rather than ZettCode's local tokenizer. "
                "Compaction is managed by the external harness."
            )
            return [[(row, "muted")] for row in textwrap.wrap(words, max(10, width))]
        if report.from_provider and not report.partial:
            words = (
                "Total from the provider, which counts what it bills. "
                "Each source gets its share of that total, worked out from a local count."
            )
        elif report.from_provider:
            words = (
                "Total from the provider, which counts what it bills. The rows are counted here and do not "
                "add up to it: the environment notes and tool schemas are in the total but cannot be seen "
                "until a request has been sent."
            )
        elif report.partial:
            words = (
                "Counted here; the provider has not reported this request yet. The environment notes and "
                "tool schemas are not counted until a request has been sent."
            )
        else:
            words = "Counted here; the provider has not reported this request yet."
        if report.estimated:
            words += f" Counts are estimates, about {CHARS_PER_TOKEN} characters to a token."
        return [[(row, "muted")] for row in textwrap.wrap(words, max(10, width))]

    def _trigger(self) -> int | None:
        """Return the tokens a request is compacted at: where the knob is now, else the point given."""
        if self.percent is None or not self.report.window:
            return self.trigger
        return max(1, round(self.report.window * self.knob_at(self._now()) / 100))

    def _now(self) -> float:
        return self.app.clock() if self.app is not None else monotonic()

    def knob_at(self, now: float) -> float:
        """Return the share the knob is at, which is between where it set off and where it is going while it travels."""
        assert self.percent is not None
        if not self._moving or self._origin is None:
            return self.percent
        progress = (now - self._set_off) / SLIDE_SECONDS
        if progress >= 1.0:
            return self.percent
        eased = 1 - (1 - max(0.0, progress)) ** 3
        return self._origin + (self.percent - self._origin) * eased

    def _slide_to(self, share: float) -> None:
        """Send the knob to a share, from wherever it is now; with reduced motion it is simply there."""
        assert self.percent is not None
        share = float(min(100, max(PERCENT_LEAST, share)))
        if share == self.percent:
            return
        now = self._now()
        self._origin = self.knob_at(now)
        self.percent = share
        self._set_off = now
        if self.app is not None and self.app.reduced_motion:
            self._moving = False
            self._origin = share
            return
        self._moving = True
        if self.app is not None:
            self.app.scheduler.animate(self._token)

    def on_tick(self) -> bool:
        """Hand the frame loop back once the knob has arrived; say whether the picture is still changing."""
        if not self._moving:
            return False
        if self._now() - self._set_off >= SLIDE_SECONDS:
            self._moving = False
            self._origin = self.percent
            if self.app is not None:
                self.app.scheduler.animate(self._token, active=False)
        return True

    def on_unmount(self) -> None:
        """Release the frame loop and cancel any in-flight progressive context loads."""
        self._closed = True
        tasks, self._load_tasks = self._load_tasks, ()
        for task in tasks:
            cancel = getattr(task, "cancel", None)
            if callable(cancel):
                cancel()
        self._moving = False
        if self.app is not None:
            self.app.scheduler.animate(self._token, active=False)

    @property
    def adjustable(self) -> bool:
        """Return whether the share can be moved here."""
        return self.percent is not None and self.on_apply is not None

    @property
    def changed(self) -> bool:
        """Return whether the share is anywhere but where it started."""
        return self.percent != self.start_percent

    def _move_percent(self, direction: int) -> None:
        """Move the share to the next multiple of five in ``direction``, and never off 1 to 100."""
        assert self.percent is not None
        if direction > 0:
            moved = math.floor(self.percent / PERCENT_STEP + 1) * PERCENT_STEP
        else:
            moved = (math.ceil(self.percent / PERCENT_STEP) - 1) * PERCENT_STEP
        self._slide_to(moved)

    # -- input --------------------------------------------------------------
    def close(self) -> None:
        """Leave the page: through the owner's callback when it gave one, else by popping itself."""
        if self.on_cancel is not None:
            self.on_cancel()
        elif self.app is not None and self.app.screens.top.widget is self:
            self.app.pop_screen()
            self.app.request_layout()

    def capture_event(self, event, host) -> bool:
        """Close on Escape before anything else can take the key."""
        if isinstance(event, KeyEvent) and event.key == "escape":
            self.close()
            return True
        return False

    def handle(self, event, host) -> bool:
        """Scroll the body, or close on ``q``."""
        if isinstance(event, MouseEvent):
            if event.action is MouseAction.SCROLL_UP:
                self._scroll(-WHEEL_ROWS)
            elif event.action is MouseAction.SCROLL_DOWN:
                self._scroll(WHEEL_ROWS)
            elif event.action is MouseAction.DOWN and self._rail is not None and self.adjustable:
                left, row, width = self._rail
                if event.y != row or not left <= event.x < left + width:
                    return False
                self._slide_to(round((event.x - left) / max(1, width - 1) * 100))
            else:
                return False
            host.invalidate()
            return True
        key = self._key_of(event)
        if self.adjustable and key in ("left", "right", "enter"):
            if key == "enter":
                if self.changed:
                    assert self.percent is not None and self.on_apply is not None
                    self.on_apply(self.percent)
            else:
                self._move_percent(-1 if key == "left" else 1)
            host.invalidate()
            return True
        if key in ("up", "k"):
            self._scroll(-1)
        elif key in ("down", "j"):
            self._scroll(1)
        elif key == "page_up":
            self._scroll(-max(1, self._body_rows - 1))
        elif key == "page_down":
            self._scroll(max(1, self._body_rows - 1))
        elif key == "home":
            self.offset = 0
        elif key == "end":
            self._scroll(10**9)
        elif key == "q":
            self.close()
        else:
            return False
        host.invalidate()
        return True

    @staticmethod
    def _key_of(event: object) -> str | None:
        """Return the key an event names, whether it came as a key or as typed text."""
        if isinstance(event, KeyEvent):
            return None if event.alt or event.control else event.key
        text = getattr(event, "text", None)
        return text if isinstance(text, str) and len(text) == 1 else None

    def _scroll(self, rows: int) -> None:
        """Move the body, never past its first row or its last."""
        furthest = max(0, len(self.lines(max(1, self.rect.width - 4))) - self._body_rows)
        self.offset = min(max(0, self.offset + rows), furthest)

    # -- painting -----------------------------------------------------------
    def _style_table(self) -> dict[str, Style]:
        """Return the cached role-to-Style map for the active theme and page surface."""
        theme = self.theme
        page = theme.surface_alt
        key = (theme, page)
        if self._style_cache_key == key:
            return self._style_cache
        lum = relative_luminance(page)
        dark = lum is None or lum < 0.5
        palette = (
            ("#a78bfa", "#22d3ee", "#fbbf24", "#34d399", "#fb923c", "#f472b6", "#60a5fa")
            if dark
            else ("#7c3aed", "#0891b2", "#d97706", "#059669", "#ea580c", "#db2777", "#2563eb")
        )
        colours = {
            "text": theme.text,
            "heading": theme.text,
            "value": theme.text,
            "subtle": theme.subtle,
            "muted": theme.muted,
            "accent": theme.accent_bright,
            "mark": theme.warning,
            "track": blend(page, theme.text, 0.18),
            "gauge_calm": theme.accent,
            "gauge_warm": theme.warning,
            "gauge_hot": theme.error,
            "source0": palette[0],
            "source1": palette[1],
            "source2": palette[2],
            "source3": palette[3],
            "source4": palette[4],
            "source5": palette[5],
            "source6": palette[6],
        }
        table: dict[str, Style] = {}
        for role, fg in colours.items():
            table[role] = Style(foreground=fg, background=page, bold=role in ("heading", "value"))
            table[f"{role}_share"] = Style(foreground=fg, background=page)
        self._style_cache_key = key
        self._style_cache = table
        return table

    def style_of(self, role: str) -> Style:
        """Return how a role is painted in the active theme."""
        table = self._style_table()
        style = table.get(role)
        if style is not None:
            return style
        theme = self.theme
        return Style(foreground=theme.text, background=theme.surface_alt, bold=role in ("heading", "value"))

    def render(self, canvas) -> None:
        """Fill the page, then draw the title, paths, rule, body, control slider, and key footer."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        rect = self.rect
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=surface))
        x = rect.x + 2
        room = max(0, rect.width - 4)

        # Header row: Context + model name on the left, semantic usage-percentage pill on the right.
        used = canvas.draw_text(x, rect.y + 1, "Context", self.style_of("heading"), max_width=room)
        pill_width = 0
        if self.report.window > 0:
            pct = 100.0 * self.report.used / self.report.window
            pill_bg = theme.error if pct >= 85 else theme.warning if pct >= 65 else theme.accent
            pill_text = f" {pct:.1f}% full "
            pill_width = display_width(pill_text)
            if used + 2 + pill_width <= room:
                canvas.draw_text(
                    x + room - pill_width,
                    rect.y + 1,
                    pill_text,
                    Style(foreground=accent_ink(theme, pill_bg), background=pill_bg, bold=True),
                    max_width=pill_width,
                )
            else:
                pill_width = 0
        if self.model:
            model_room = max(0, room - used - 2 - (pill_width + 2 if pill_width else 0))
            if model_room > 0:
                canvas.draw_text(
                    x + used + 2,
                    rect.y + 1,
                    truncate(self.model, model_room),
                    Style(foreground=theme.subtle, background=surface),
                    max_width=model_room,
                )

        self._draw_path(canvas, x, rect.y + 2, "Workspace", self.workspace, room)
        self._draw_path(canvas, x, rect.y + 3, "Session", self.path, room)
        rule_y = rect.y + HEAD_ROWS
        if rule_y < rect.bottom - 1:
            draw_rule(canvas, theme, x, rule_y, room, background=surface)

        body = self.lines(room)
        top = rule_y + 1
        control = self.adjustable
        footer_y = rect.bottom - 1
        control_y = footer_y - 1 if control else footer_y
        bottom_rule_y = control_y - 1
        has_bottom_rule = bottom_rule_y > top + 2
        body_end = bottom_rule_y if has_bottom_rule else control_y
        self._body_rows = max(0, body_end - top)
        self.offset = min(self.offset, max(0, len(body) - self._body_rows))
        for row, line in enumerate(body[self.offset : self.offset + self._body_rows]):
            self._draw(canvas, x, top + row, line, room)
        if has_bottom_rule:
            draw_rule(canvas, theme, x, bottom_rule_y, room, background=surface)
            if len(body) > self._body_rows:
                shown_end = min(len(body), self.offset + self._body_rows)
                pos_tag = f" {self.offset + 1}-{shown_end}/{len(body)} "
                tag_w = display_width(pos_tag)
                if tag_w < room:
                    canvas.draw_text(
                        x + room - tag_w,
                        bottom_rule_y,
                        pos_tag,
                        Style(foreground=theme.muted, background=surface),
                        max_width=tag_w,
                    )
        if control:
            self._draw_control(canvas, x, control_y, room)
        draw_key_footer(
            canvas,
            theme,
            x,
            footer_y,
            room,
            self._footer_candidates(scrollable=len(body) > self._body_rows, control=control),
            background=surface,
        )

    @staticmethod
    def _footer_candidates(*, scrollable: bool, control: bool) -> tuple[tuple[KeyHint, ...], ...]:
        full: list[KeyHint] = []
        if scrollable:
            full.append(("\u2191\u2193", "scroll"))
        if control:
            full.append(("\u2190 \u2192", "compress at"))
            full.append(("Enter", "apply"))
        full.append(("Esc", "back"))
        medium: list[KeyHint] = []
        if control:
            medium.append(("\u2190 \u2192", "compress"))
            medium.append(("Enter", "apply"))
        elif scrollable:
            medium.append(("\u2191\u2193", "scroll"))
        medium.append(("Esc", "back"))
        return (tuple(full), tuple(medium), (("Esc", "back"),))

    def _draw_path(self, canvas, x: int, y: int, label: str, path: PurePath | None, room: int) -> None:
        """Draw one labelled path, keeping its end, which is the part that names the directory or the file.

        A page too narrow for a label and a path worth reading drops the label and gives the whole row to the path,
        rather than painting a bold word beside an ellipsis.
        """
        if path is None:
            return
        surface = self.theme.surface_alt
        if room < PATH_LABEL + PATH_LEAST:
            canvas.draw_text(x, y, compact_path(path, limit=max(1, room)), self.style_of("muted"), max_width=room)
            return
        canvas.draw_text(
            x,
            y,
            label,
            Style(
                foreground=self.theme.accent_bright if label == "Workspace" else self.theme.tools.read,
                background=surface,
            ),
            max_width=PATH_LABEL - 1,
        )
        canvas.draw_text(
            x + PATH_LABEL,
            y,
            compact_path(path, limit=room - PATH_LABEL),
            Style(foreground=self.theme.subtle, background=surface),
            max_width=room - PATH_LABEL,
        )

    def _draw_control(self, canvas, x: int, y: int, room: int) -> None:
        """Draw the share the window is compacted at as a rail with a knob, its value, and what it was until Enter.

        The rail is the theme's own ramp, calm to hot, drawn lit up to the knob and dimmed beyond it, so
        where the knob stands is told by colour as well as place. The knob is one dot on one cell, and nothing
        follows it: the rail is as wide as the page allows, so five percent is several cells of travel.
        """
        assert self.percent is not None and self.start_percent is not None
        theme = self.theme
        surface = theme.surface_alt
        now = self._now()
        shown = self.knob_at(now)
        # By the clock, not by the flag: the frame after the knob lands is drawn before the tick that clears it.
        travelling = self._moving and now - self._set_off < SLIDE_SECONDS
        canvas.draw_text(x, y, "Compress at", self.style_of("heading"), max_width=room)
        # Scale the rail across the full page width rather than capping at RAIL_MAX on wide terminals.
        width = room - LABEL_WIDTH - 6 - NOTE_WIDTH
        if width < RAIL_MIN:
            width = room - LABEL_WIDTH - 6
        value = self._shown(self.percent) if not travelling else f"{round(shown)}"
        hue = heat_colour(theme, shown / 100)
        if width < RAIL_MIN:
            self._rail = None
            canvas.draw_text(
                x + LABEL_WIDTH,
                y,
                f"{value}%",
                Style(foreground=hue, background=surface, bold=True),
                max_width=max(0, room - LABEL_WIDTH),
            )
            return
        left = x + LABEL_WIDTH
        self._rail = (left, y, width)
        last = width - 1
        # One knob on one cell, and nothing trailing it: cache per-cell lit/groove styles by (width, theme, surface)
        # so 60 FPS knob animation skips 160 heat_colour + blend + Style allocations per frame.
        knob = round(shown / 100 * last)
        glow = blend(hue, theme.text, 0.35)
        rail_key = (width, theme, surface)
        if self._rail_cache_key != rail_key:
            self._rail_styles = tuple(
                (
                    Style(foreground=(base := heat_colour(theme, cell / last)), background=surface),
                    Style(foreground=blend(base, surface, 0.5), background=surface),
                )
                for cell in range(width)
            )
            self._rail_cache_key = rail_key
        knob_style = Style(foreground=glow, background=surface, bold=True)
        for cell, (lit_style, groove_style) in enumerate(self._rail_styles):
            if cell == knob:
                canvas.draw_text(left + cell, y, KNOB, knob_style)
            elif cell < knob:
                canvas.draw_text(left + cell, y, LIT, lit_style)
            else:
                canvas.draw_text(left + cell, y, GROOVE, groove_style)
        began = round(self.start_percent / 100 * last)
        if self.changed and began != knob:
            canvas.draw_text(left + began, y, ORIGIN, Style(foreground=theme.muted, background=surface, bold=True))
        after = left + width + 1
        number = f"{value}%"
        canvas.draw_text(after, y, number, Style(foreground=hue, background=surface, bold=True), max_width=5)
        beyond = after + max(4, display_width(number)) + 2
        note = f"was {self._shown(self.start_percent)}%" if self.changed else ""
        if note and x + room - beyond >= display_width(note):
            canvas.draw_text(
                beyond,
                y,
                note,
                Style(foreground=theme.accent if self.changed else theme.muted, background=surface),
                max_width=x + room - beyond,
            )

    @staticmethod
    def _shown(percent: float) -> str:
        """Return a share without a pointless decimal: ``80`` for 80.0, ``82.5`` as it is."""
        return f"{percent:g}"

    def _draw(self, canvas, x: int, y: int, line: charts.Line, room: int) -> None:
        """Draw one line of roles from ``x``, stopping at the edge of the page."""
        used = 0
        for text, role in line:
            if used >= room:
                break
            used += canvas.draw_text(x + used, y, text, self.style_of(role), max_width=room - used)

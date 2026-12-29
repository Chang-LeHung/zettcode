"""Anchored placement of children inside their parent's rectangle."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from ..core.events import AnyEvent, MouseAction, MouseEvent
from ..core.geometry import Constraints, Rect, Size
from ..core.host import Host
from ..core.widget import Widget
from ..render import Canvas, Style
from ..render.color import blend

HORIZONTAL = ("start", "center", "end", "stretch")
VERTICAL = ("start", "center", "end", "stretch")


@dataclass(frozen=True, slots=True)
class Anchor:
    """Where a child sits inside its parent's bounds.

    Attributes:
        horizontal: One of ``HORIZONTAL``. ``"stretch"`` fills the parent width,
            ``"center"`` and ``"end"`` offset the child inside the parent, and an
            explicit ``width`` overrides both.
        vertical: One of ``VERTICAL``, with the same meanings on the other axis.
        offset_x: Cells added to the resolved left edge, after alignment.
        offset_y: Cells added to the resolved top edge, after alignment.
        width: Fixed width in cells; ``None`` uses the child's measured width.
            Either way the value is capped to the parent's width.
        height: Fixed height in cells; ``None`` uses the measured height.
    """

    horizontal: str = "start"
    vertical: str = "start"
    offset_x: int = 0
    offset_y: int = 0
    width: int | None = None
    height: int | None = None

    def __post_init__(self) -> None:
        """Reject anchor names the resolver does not know."""
        if self.horizontal not in HORIZONTAL:
            raise ValueError(f"Unknown horizontal anchor: {self.horizontal!r}")
        if self.vertical not in VERTICAL:
            raise ValueError(f"Unknown vertical anchor: {self.vertical!r}")

    def resolve(self, bounds: Rect, measured: Size) -> Rect:
        """Return the child rectangle this anchor picks inside bounds.

        Args:
            bounds: Parent rectangle the child is placed inside.
            measured: Size the child asked for; unused on an axis the anchor
                stretches, and used otherwise when ``width``/``height`` is unset.
                The result is capped to ``bounds`` either way.
        """
        width = self._extent(self.horizontal, bounds.width, measured.width, self.width)
        height = self._extent(self.vertical, bounds.height, measured.height, self.height)
        x = bounds.x + self._offset(self.horizontal, bounds.width, width) + self.offset_x
        y = bounds.y + self._offset(self.vertical, bounds.height, height) + self.offset_y
        return Rect(x, y, max(0, width), max(0, height))

    @staticmethod
    def _extent(axis: str, available: int, measured: int, pinned: int | None) -> int:
        """Return one axis extent, letting an explicit pin beat the anchor.

        Args:
            axis: Anchor name for this axis.
            available: Cells the parent offers on the axis.
            measured: Size the child asked for.
            pinned: Explicit width or height; ``None`` defers to the anchor, and
                a pin is still capped to ``available``.
        """
        if pinned is not None:
            return min(pinned, available)
        if axis == "stretch":
            return available
        return min(measured, available)

    @staticmethod
    def _offset(axis: str, available: int, extent: int) -> int:
        """Return the leading offset for one axis and placement mode."""
        if axis == "center":
            return max(0, (available - extent) // 2)
        if axis == "end":
            return max(0, available - extent)
        return 0


@dataclass(frozen=True, slots=True)
class OverlaySlot:
    """One anchored child.

    Attributes:
        widget: The child to place.
        anchor: Where inside the overlay's rectangle the child goes.
    """

    widget: Widget
    anchor: Anchor = Anchor()


class Overlay(Widget):
    """Stack children on top of each other at anchored positions.

    Shape::

        parent rectangle
        +---------------------------+
        |          +--------+       |
        |          | child  |       |  <- measured, then placed by its anchor
        |          +--------+       |
        +---------------------------+

    Later slots paint over earlier ones. Each child is measured against the full
    rectangle first, so an anchor can align by the child's own size; the result
    is always capped to the parent, and ``"stretch"`` fills it.
    """

    def __init__(
        self,
        slots: Sequence[OverlaySlot],
        *,
        scrim: bool = False,
        pass_scroll: bool | None = None,
    ) -> None:
        """Store the slots in paint order, so later slots sit on top.

        Args:
            slots: Children to place; each is measured against the full overlay
                rectangle before its anchor resolves the final position.
            scrim: When ``True``, dim the underlying canvas cells inside the
                overlay rectangle before painting the slots.
            pass_scroll: Whether wheel events landing on the uncovered backdrop
                pass through to screens below. Defaults to ``not scrim``.
        """
        super().__init__()
        self.slots = tuple(slots)
        self.scrim = scrim
        self._pass_scroll = (not scrim) if pass_scroll is None else bool(pass_scroll)

    @property
    def children(self) -> tuple[Widget, ...]:
        """Expose the anchored widgets in paint order."""
        return tuple(slot.widget for slot in self.slots)

    @property
    def passes_backdrop_scroll(self) -> bool:
        """Let wheel scrolling over uncovered cells pass through when enabled (default: no scrim)."""
        return self._pass_scroll

    def measure(self, constraints: Constraints) -> Size:
        """Report the smallest rectangle that fits every child."""
        widest = 0
        tallest = 0
        for slot in self.slots:
            child = slot.widget.measure(constraints)
            widest = max(widest, child.width)
            tallest = max(tallest, child.height)
        return constraints.constrain(Size(widest, tallest))

    def layout(self, rect: Rect) -> None:
        """Measure each child, then place it at its anchored rectangle."""
        super().layout(rect)
        for slot in self.slots:
            measured = slot.widget.measure(Constraints.loose(rect.size))
            slot.widget.layout(slot.anchor.resolve(rect, measured))

    def render(self, canvas: Canvas) -> None:
        """Paint the optional backdrop scrim and children in slot order."""
        if self.scrim and not self.rect.empty:
            dim_fg = self.theme.muted
            backdrop = self.theme.background or self.theme.surface
            cache: dict[Style, Style] = {}

            def _dim(style: Style) -> Style:
                cached = cache.get(style)
                if cached is not None:
                    return cached
                if style.background is not None:
                    # Blend both foreground and background equally toward the backdrop and omit SGR dim
                    # (which terminals apply to foreground only) so half-block pixel art such as the
                    # companion pet keeps consistent hues instead of splitting into bright/grey stripes.
                    fg = blend(style.foreground, backdrop, 0.65) if style.foreground is not None else dim_fg
                    bg = blend(style.background, backdrop, 0.65)
                    dimmed = replace(style, foreground=fg, background=bg, bold=False, dim=False)
                else:
                    fg = blend(style.foreground, backdrop, 0.45) if style.foreground is not None else dim_fg
                    dimmed = replace(style, foreground=fg, bold=False, dim=True)
                cache[style] = dimmed
                return dimmed

            x, w = self.rect.x, self.rect.width
            for row_y in range(self.rect.y, self.rect.y + self.rect.height):
                canvas.restyle(x, row_y, w, _dim)
        for slot in self.slots:
            slot.widget.render(canvas)

    def handle(self, event: AnyEvent, host: Host) -> bool:
        """Clear child hover state when the pointer moves onto the overlay backdrop."""
        if isinstance(event, MouseEvent) and event.action is MouseAction.MOVE:
            for slot in self.slots:
                clear = getattr(slot.widget, "clear_hover", None)
                if callable(clear):
                    clear(host)
        return False

    def interrupt(self) -> bool:
        """Let a child that handles Ctrl-C stop what it is doing before the page closes."""
        return any(slot.widget.interrupt() for slot in self.slots)


def centered(
    widget: Widget,
    *,
    horizontal: str = "center",
    vertical: str = "center",
    scrim: bool = False,
) -> Overlay:
    """Wrap one widget in a full-rect overlay anchored at the given edges.

    Args:
        widget: The single child to place.
        horizontal: Horizontal anchor name, from ``"start"`` to ``"stretch"``.
        vertical: Vertical anchor name, from ``"start"`` to ``"stretch"``.
        scrim: When ``True``, dim the canvas beneath the overlay so a floating
            dialog stands out cleanly against the background.
    """
    return Overlay([OverlaySlot(widget, Anchor(horizontal=horizontal, vertical=vertical))], scrim=scrim)

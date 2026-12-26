"""The bottom panel that offers a newer release."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from zettcode.tui import SEPARATOR, Canvas, ListItem, ListPage, Rect, Style
from zettcode.tui.render import display_width, truncate, wrap_words
from zettcode.tui.widgets.chrome import KeyHint, draw_key_footer, draw_rule
from zettcode.update import SIMPLE_INDEX, display_command

_FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
    (("\u2191 \u2193", "move"), ("enter", "select"), ("esc", "not now")),
    (("enter", "select"), ("esc", "not now")),
    (("esc", "not now"),),
)

#: Row values the page hands back through :meth:`UpdatePage.chosen`.
UPGRADE = "upgrade"
SKIP = "skip"
LATER = "later"


class UpdatePage(ListPage):
    """The available version, and the three things a reader can do about it.

    Shape::

        ZettCode 0.1.3 is available, you have 0.1.2
          > Upgrade now        uv tool upgrade zettcode
            Skip this version  not asked about 0.1.3 again
            Not now            asked again next time
        enter select \u00b7 esc not now

    The command is part of the row, not a footnote: an upgrade installs into
    the environment this process was started from, and seeing which one is
    about to run is what makes that safe to accept. The two ways of saying no
    are kept apart on purpose — one is about this version, the other about this
    moment — and Escape takes the gentler one. The page only reports the choice;
    the shell acts on it.
    """

    def __init__(
        self,
        latest: str,
        current: str,
        command: Sequence[str],
        *,
        on_choice: Callable[[str], None],
    ) -> None:
        """Build the panel for one offered version.

        Args:
            latest: Version the index reported, shown in the title.
            current: Version running now, shown beside it.
            command: Argv the upgrade would run, shown under its row.
            on_choice: Receives :data:`UPGRADE`, :data:`SKIP` or :data:`LATER`;
                Escape asks again next time.
        """
        super().__init__(
            [
                ListItem(UPGRADE, "Upgrade now", display_command(command)),
                ListItem(SKIP, "Skip this version", f"not asked about {latest} again"),
                ListItem(LATER, "Not now", "asked again next time"),
            ],
            title=f"ZettCode {latest} is available, you have {current}",
            # The row is too narrow for the URL the upgrade installs from, and that URL is the point of the change
            # this panel announces: it goes where the width is, under the title, and the row keeps the command.
            subtitle=f"installs from PyPI ({SIMPLE_INDEX})",
            footer=f"enter select {SEPARATOR} esc not now",
            on_select=lambda item: on_choice(str(item.value)),
            on_cancel=lambda: on_choice(LATER),
        )

    def layout(self, rect: Rect) -> None:
        """Place the three choices under the title, subtitle, and rule."""
        super(ListPage, self).layout(rect)
        top = rect.y + 4
        bottom = rect.bottom - (2 if rect.height >= 8 else 1)
        self.list.layout(Rect(rect.x + 2, top, max(0, rect.width - 4), max(0, bottom - top)))

    def render(self, canvas: Canvas) -> None:
        """Draw the upgrade choices, wrapping the full selected command when narrow widths clip it."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        rect = self.rect
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=surface))
        x = rect.x + 2
        room = max(0, rect.width - 4)
        footer_y = rect.bottom - 1
        if rect.y + 1 < footer_y:
            canvas.draw_text(
                x,
                rect.y + 1,
                truncate(self.title, room),
                Style(foreground=theme.text, background=surface, bold=True),
                max_width=room,
            )
        if rect.y + 2 < footer_y and self.subtitle:
            canvas.draw_text(
                x,
                rect.y + 2,
                truncate(self.subtitle, room),
                Style(foreground=theme.muted, background=surface),
                max_width=room,
            )
        if rect.y + 3 < footer_y:
            draw_rule(canvas, theme, x, rect.y + 3, room, background=surface)
        has_bottom_rule = rect.height >= 8 and footer_y - 1 > rect.y + 3
        list_end = footer_y - (1 if has_bottom_rule else 0)
        list_top = rect.y + 4
        list_rows = max(0, list_end - list_top)
        self.list.layout(Rect(x, list_top, room, list_rows))
        self.list.render(canvas)

        # If the highlighted choice's description (especially the upgrade command) didn't fit on one row, wrap it below.
        current = self.list.current
        if current is not None and room >= 16:
            col = max((display_width(item.label) for item in self.list.items), default=0)
            desc_room = max(0, room - (2 + col + 2))
            if display_width(current.description) > desc_room:
                detail_start = list_top + len(self.list.items) + 1
                spare = list_end - detail_start
                if spare >= 1:
                    wrapped = wrap_words(f"{current.label}: {current.description}", room)
                    if len(wrapped) > spare:
                        wrapped = [*wrapped[: spare - 1], truncate(" ".join(wrapped[spare - 1 :]), room)]
                    style = Style(foreground=theme.subtle, background=surface)
                    for idx, line in enumerate(wrapped):
                        canvas.draw_text(x, detail_start + idx, truncate(line, room), style, max_width=room)

        if has_bottom_rule:
            draw_rule(canvas, theme, x, footer_y - 1, room, background=surface)
        draw_key_footer(canvas, theme, x, footer_y, room, _FOOTER_CANDIDATES, background=surface)

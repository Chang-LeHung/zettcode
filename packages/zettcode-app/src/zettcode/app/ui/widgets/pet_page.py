"""The bottom panel ``/pet`` opens: every pet by name, with the marked one on a stage at the right."""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic

from zettcode.plugin_api.panels import pressed
from zettcode.plugin_api.pets import GLAD, IDLE, WORKING, Pet, PetCatalog
from zettcode.tui import ARROW_DOWN, ARROW_UP, SEPARATOR, Canvas, Host, MouseAction, MouseEvent, Span, Widget
from zettcode.tui.render import Style, blend, display_width, truncate
from zettcode.tui.widgets.chrome import KeyHint, draw_key_footer, draw_rule

from .pet import paint_sprite

#: Rows the panel needs besides the list: a blank, the title and a blank above it, and the keys below.
CHROME = 4

#: The first row of the list, counted from the top of the panel.
LIST_TOP = 3

#: The stage the marked pet stands on, at the right: columns, and rows. A pet is up to seven rows tall and stands
#: on the floor line whatever its height, so the name and the mood under it do not move as the mark does: a pad,
#: the sprite's seven, the floor, a blank, the name and the mood.
BOX_WIDTH = 24
SPRITE_ROWS = 7
BOX_HEIGHT = 12

#: The least columns the panel must have for the stage to be drawn beside the list rather than not at all.
MIN_WIDTH_FOR_BOX = 62

#: The rows of the screen the panel leaves to the conversation above it.
LEFT_FOR_CONVERSATION = 8

#: Columns a pet's name takes in the list, and the colour chip before it.
NAME_WIDTH = 11
CHIP = 3

#: How long the stage holds each step of the mood it shows the marked pet in.
STEP_SECONDS = 0.6

#: What the stage shows, step after step: the mood, the frame of it, and the word and colour role it is told by.
SEQUENCE: tuple[tuple[str, int, str], ...] = (
    (IDLE, 0, "asleep"),
    (IDLE, 0, "asleep"),
    (WORKING, 0, "at work"),
    (WORKING, 1, "at work"),
    (WORKING, 0, "at work"),
    (WORKING, 1, "at work"),
    (GLAD, 0, "pleased"),
    (GLAD, 1, "pleased"),
)

#: The three moods in the order the steps go through them, for the row of dots under the name.
MOODS: tuple[tuple[str, str], ...] = ((IDLE, "asleep"), (WORKING, "at work"), (GLAD, "pleased"))


def pet_rows(count: int, height: int) -> int:
    """Return the rows to ask for: the whole list when the screen has room for it, else what it can spare."""
    wanted = CHROME + max(count, BOX_HEIGHT)
    return max(CHROME + 3, min(wanted, height - LEFT_FOR_CONVERSATION))


class PetPage(Widget):
    """Choose a pet: the list at the left, the marked pet going through its moods on a stage at the right.

    Shape::

        Pet                                                                            7 pets

          ▸ ■■■ cat ●    a green cat in a bell collar; it watches the work     ┌──────────────────────┐
            ■■■ dog      a tan dog; it looks along the work and wags its ears   │      (sprite)        │
            ■■■ tiger    a tiger cub; it keeps watch while a request runs       │ ▁▁▁▁▁▁▁▁▁▁▁▁▁▁▁▁▁▁▁▁ │
            ...                                                                 │         cat          │
          ↑ ↓ pet · enter choose · esc cancel                                   │ ● at work ○ ○        │
                                                                                └──────────────────────┘

    The chip before each name is the three colours the pet is mostly made of, read from its own sprite, and the
    stage is tinted with the first. Up and Down move the mark, and every move puts the marked pet over the
    conversation too, where it will stand, so it can be judged there as well as on the stage; Escape puts the one
    that was there back. Enter chooses. The stage shows the marked pet asleep, at work and pleased in turn, from
    the clock, so it passes by itself and costs nothing once the panel is put away.

    Args:
        catalog: Every pet that can be asked for.
        current: The name of the pet that is out now; the mark starts on it and the list marks it.
        on_move: Called with the name of a pet when the mark comes to rest on it.
        on_select: Called with the name of the pet Enter chose.
        on_cancel: Called when the reader backs out.
    """

    HINT = f"{ARROW_UP} {ARROW_DOWN} pet {SEPARATOR} enter choose {SEPARATOR} esc cancel"
    _FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
        ((f"{ARROW_UP} {ARROW_DOWN}", "pet"), ("Enter", "choose"), ("Esc", "cancel")),
        (("Enter", "choose"), ("Esc", "cancel")),
        (("Esc", "cancel"),),
    )

    def __init__(
        self,
        catalog: PetCatalog,
        current: str,
        *,
        on_move: Callable[[str], None],
        on_select: Callable[[str], None],
        on_cancel: Callable[[], None],
    ) -> None:
        """Start with the mark on the pet that is out now, or on the first when it is not one of these."""
        super().__init__()
        self.catalog = catalog
        self.names = catalog.names()
        self.notes = catalog.notes()
        self.current = current
        self.on_move = on_move
        self.on_select = on_select
        self.on_cancel = on_cancel
        self.mark = self.names.index(current) if current in self.names else 0
        #: The first visible row of the list.
        self.top = 0
        self._loaded: dict[str, Pet | None] = {}
        self._token = f"pet-panel:{id(self)}"
        self._began = monotonic()
        self._drawn: int | None = None

    @property
    def focusable(self) -> bool:
        """Take focus when the shell pushes the page, so the keys reach it."""
        return True

    @property
    def marked(self) -> str:
        """Return the name of the pet the mark is on."""
        return self.names[self.mark]

    def _now(self) -> float:
        return self.app.clock() if self.app is not None else monotonic()

    def on_mount(self) -> None:
        """Start the clock the stage moves by, and count the steps from now."""
        self._began = self._now()
        if self.app is not None and not self.app.reduced_motion:
            self.app.scheduler.animate(self._token)

    def on_unmount(self) -> None:
        """Release the frame loop, so a panel put away stops costing frames."""
        if self.app is not None:
            self.app.scheduler.animate(self._token, active=False)

    def _step(self) -> int:
        """Return which step of the sequence the stage is on; a still stage shows the pet at work."""
        if self.app is not None and self.app.reduced_motion:
            return 2
        return int((self._now() - self._began) / STEP_SECONDS) % len(SEQUENCE)

    def on_tick(self) -> bool:
        """Say whether the stage shows a different step from the one last drawn."""
        return self._step() != self._drawn

    def _pet(self, name: str) -> Pet | None:
        """Return the pet called ``name``, built once; ``None`` when it could not be built."""
        if name not in self._loaded:
            try:
                self._loaded[name] = self.catalog.load(name)
            except ValueError:
                self._loaded[name] = None
        return self._loaded[name]

    def capture_event(self, event, host: Host) -> bool:
        """Take Escape before the focused widget can."""
        if pressed(event) == "escape":
            self.on_cancel()
            return True
        return False

    def handle(self, event, host: Host) -> bool:
        """Move the mark with the arrows, and choose with Enter."""
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event)
        match pressed(event):
            case "up" | "backtab":
                self._wrap(-1)
            case "down" | "tab":
                self._wrap(1)
            case "pageup" | "page_up":
                self._move(self.mark - max(1, self._view() - 1))
            case "pagedown" | "page_down":
                self._move(self.mark + max(1, self._view() - 1))
            case "home":
                self._move(0)
            case "end":
                self._move(len(self.names) - 1)
            case "enter":
                self.on_select(self.marked)
            case _:
                return False
        return True

    def _handle_mouse(self, event: MouseEvent) -> bool:
        """Mark the pet under a click, and choose it when it was already marked; the wheel moves the mark."""
        if event.action is MouseAction.SCROLL_UP:
            self._move(self.mark - 1)
            return True
        if event.action is MouseAction.SCROLL_DOWN:
            self._move(self.mark + 1)
            return True
        if event.action is not MouseAction.DOWN:
            return False
        offset = event.y - (self.rect.y + LIST_TOP)
        index = self.top + offset
        if not 0 <= offset < self._view() or index >= len(self.names):
            return False
        if index == self.mark:
            self.on_select(self.marked)
        else:
            self._move(index)
        return True

    def _wrap(self, step: int) -> None:
        """Move the mark one pet, going round: up from the first lands on the last, down from the last on the first."""
        self._move((self.mark + step) % len(self.names))

    def _move(self, index: int) -> None:
        """Put the mark on a pet, within the list, and tell whoever shows the pet over the conversation."""
        index = max(0, min(len(self.names) - 1, index))
        if index != self.mark:
            self.mark = index
            self.on_move(self.marked)

    def _view(self) -> int:
        """Return how many rows of the list the panel has room for."""
        return max(1, self.rect.height - CHROME)

    def _reveal(self) -> None:
        """Scroll the list the least that shows the marked pet."""
        view = self._view()
        if self.mark < self.top:
            self.top = self.mark
        if self.mark >= self.top + view:
            self.top = self.mark - view + 1
        self.top = max(0, min(self.top, len(self.names) - view))

    def render(self, canvas: Canvas) -> None:
        """Fill the panel, then draw the title, rule, list, stage, and key footer."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=surface))
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)
        title_spans = (
            Span("\u25c8 ", Style(foreground=theme.accent_bright, background=surface, bold=True)),
            Span("Pet", Style(foreground=theme.text, background=surface, bold=True)),
        )
        title_w = canvas.draw_spans(x, self.rect.y + 1, title_spans, max_width=room)
        count = f"{len(self.names)} pets"
        right_spans: tuple[Span, ...] = (
            Span("\u25cf ", Style(foreground=theme.accent_bright, background=surface, bold=True)),
            Span(self.current, Style(foreground=theme.subtle, background=surface)),
            Span(f" {SEPARATOR} ", Style(foreground=theme.muted, background=surface)),
            Span(count, Style(foreground=theme.muted, background=surface)),
        )
        right_w = sum(display_width(span.text) for span in right_spans)
        if title_w + 2 + right_w <= room:
            canvas.draw_spans(self.rect.right - 2 - right_w, self.rect.y + 1, right_spans, max_width=right_w)
        elif title_w + 2 + display_width(count) <= room:
            canvas.draw_text(
                self.rect.right - 2 - display_width(count),
                self.rect.y + 1,
                count,
                Style(foreground=theme.muted, background=surface),
            )
        if self.rect.height >= 4:
            draw_rule(canvas, theme, x, self.rect.y + 2, room, background=surface)
        boxed = self.rect.width >= MIN_WIDTH_FOR_BOX and self._view() >= BOX_HEIGHT
        list_right = self.rect.right - 2 - (BOX_WIDTH + 2 if boxed else 0)
        self._reveal()
        self._draw_list(canvas, x, list_right)
        if boxed:
            self._draw_stage(canvas, self.rect.right - 2 - BOX_WIDTH, self.rect.y + LIST_TOP)
        draw_key_footer(canvas, theme, x, self.rect.bottom - 1, room, self._FOOTER_CANDIDATES, background=surface)

    def _draw_list(self, canvas: Canvas, x: int, right: int) -> None:
        """Draw the visible rows: a marker, the colour chip, the name, a dot for the one out now, and its note."""
        theme = self.theme
        surface = theme.surface_alt
        row_width = max(0, right - x)
        scrolling = self.top > 0 or self.top + self._view() < len(self.names)
        content_right = max(x, right - (2 if scrolling else 0))
        label_x = x + 2 + CHIP + 1
        avail_after_chip = max(0, content_right - label_x)
        # Size the name column from actual pet names (accounting for the active ● dot) while
        # keeping the bundled-pet alignment (NAME_WIDTH) and leaving room for notes when narrow.
        longest_name = max((display_width(name) for name in self.names), default=0)
        longest_with_dot = max(
            (display_width(name) + (2 if name == self.current else 0) for name in self.names),
            default=0,
        )
        desired_name = max(NAME_WIDTH - 2, longest_name)
        name_cap = (
            min(desired_name, max(NAME_WIDTH - 2, avail_after_chip // 2 - 3))
            if avail_after_chip >= 24
            else max(0, avail_after_chip - 3)
        )
        used_cap = min(longest_with_dot, name_cap + 2)
        note_start = label_x + max(NAME_WIDTH, used_cap + 2)
        for offset in range(self._view()):
            index = self.top + offset
            if index >= len(self.names):
                break
            y = self.rect.y + LIST_TOP + offset
            name = self.names[index]
            marked = index == self.mark
            pet = self._pet(name)
            colours = pet.swatch(CHIP) if pet is not None else ()
            tint = colours[0] if colours else theme.accent
            row_bg = blend(surface, tint, 0.14) if marked else surface
            if marked and row_width > 0:
                canvas.fill(x, y, row_width, 1, Style(background=row_bg))
            style = Style(foreground=theme.text if marked else theme.subtle, background=row_bg, bold=marked)
            if marked:
                canvas.draw_text(x, y, "\u25b8", Style(foreground=tint, background=row_bg, bold=True))
            for slot in range(CHIP):
                # An unmarked row's chip is toned down towards the panel, so the marked one is the one in colour.
                col = x + 2 + slot
                if col >= content_right:
                    break
                colour = colours[slot] if slot < len(colours) else theme.muted
                shown = colour if marked else blend(colour, surface, 0.35)
                canvas.draw_text(col, y, "\u25a0", Style(foreground=shown, background=row_bg))
            name_room = max(0, min(name_cap, content_right - label_x))
            if name_room > 0:
                shown_name = truncate(name, name_room)
                canvas.draw_text(label_x, y, shown_name, style, max_width=name_room)
                if name == self.current:
                    dot_x = label_x + display_width(shown_name) + 1
                    if dot_x < content_right:
                        canvas.draw_text(
                            dot_x,
                            y,
                            "\u25cf",
                            Style(foreground=theme.accent_bright, background=row_bg, bold=True),
                        )
            room = content_right - note_start
            if room >= 6:
                canvas.draw_text(
                    note_start,
                    y,
                    truncate(self.notes.get(name, ""), room),
                    Style(
                        foreground=theme.subtle if marked else blend(theme.muted, surface, 0.15),
                        background=row_bg,
                    ),
                    max_width=room,
                )
        edge = Style(foreground=theme.muted, background=surface)
        if self.top > 0:
            canvas.draw_text(right - 1, self.rect.y + LIST_TOP, "\u25b2", edge)
        if self.top + self._view() < len(self.names):
            canvas.draw_text(right - 1, self.rect.y + LIST_TOP + self._view() - 1, "\u25bc", edge)

    def _mood_colour(self, pose: str) -> str:
        """Return the colour a mood is told in: quiet when asleep, the accent at work, the warm one when pleased."""
        theme = self.theme
        return {IDLE: theme.muted, WORKING: theme.accent, GLAD: theme.warning}[pose]

    def _draw_stage(self, canvas: Canvas, x: int, y: int) -> None:
        """Draw the marked pet on a framed showcase stage tinted with its own colour."""
        theme = self.theme
        pet = self._pet(self.marked)
        tint = pet.swatch(1)[0] if pet is not None and pet.swatch(1) else theme.accent
        stage = blend(theme.surface_alt, tint, 0.16)
        floor = blend(theme.surface_alt, tint, 0.38)
        frame_colour = blend(theme.border, tint, 0.55)
        frame_style = Style(foreground=frame_colour, background=stage)
        canvas.fill(x, y, BOX_WIDTH, BOX_HEIGHT, Style(background=stage))
        # Subtle rounded showcase frame painted over the tinted stage background.
        inner_w = max(0, BOX_WIDTH - 2)
        canvas.draw_text(x, y, "\u256d" + "\u2500" * inner_w + "\u256e", frame_style, max_width=BOX_WIDTH)
        canvas.draw_text(
            x, y + BOX_HEIGHT - 1, "\u2570" + "\u2500" * inner_w + "\u256f", frame_style, max_width=BOX_WIDTH
        )
        for row in range(y + 1, y + BOX_HEIGHT - 1):
            canvas.draw_text(x, row, "\u2502", frame_style)
            canvas.draw_text(x + BOX_WIDTH - 1, row, "\u2502", frame_style)
        step = self._step()
        self._drawn = step
        if pet is None:
            message = "could not be built"
            canvas.draw_text(
                x + max(1, (BOX_WIDTH - display_width(message)) // 2),
                y + BOX_HEIGHT // 2,
                truncate(message, inner_w),
                Style(foreground=theme.muted, background=stage, italic=True),
                max_width=inner_w,
            )
            return
        pose, frame, word = SEQUENCE[step]
        floor_y = y + 1 + SPRITE_ROWS
        paint_sprite(canvas, pet.lines(pose, frame), x + (BOX_WIDTH - pet.width) // 2, floor_y - pet.height)
        # The floor pedestal the pet stands on: a deeper tinted strip inside the showcase frame.
        canvas.draw_text(
            x + 1,
            floor_y,
            "\u2581" * inner_w,
            Style(foreground=blend(tint, theme.text, 0.25), background=floor),
            max_width=inner_w,
        )
        name_y = floor_y + 1
        title = truncate(f"\u00b7 {pet.name} \u00b7", inner_w)
        title_x = max(x + 1, x + (BOX_WIDTH - display_width(title)) // 2)
        canvas.draw_text(
            title_x,
            name_y,
            title,
            Style(foreground=theme.text, background=stage, bold=True),
            max_width=inner_w,
        )
        # The three moods as a row of lit and unlit dots; the one the pet is in carries its colour and its word.
        parts = [(f"\u25cf {word}" if mood == pose else "\u25cb", mood) for mood, _ in MOODS]
        widths = [display_width(text) for text, _ in parts]
        column = x + (BOX_WIDTH - sum(widths) - 2 * (len(parts) - 1)) // 2
        for (text, mood), width in zip(parts, widths, strict=True):
            lit = mood == pose
            colour = self._mood_colour(mood) if lit else blend(theme.muted, stage, 0.5)
            canvas.draw_text(column, name_y + 1, text, Style(foreground=colour, background=stage, bold=lit))
            column += width + 2

"""The full-screen model picker opened by ``/model``."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from zettcode.sdk.client import Client
from zettcode.sdk.types import ModelInfo
from zettcode.tui import SEPARATOR, Canvas, ListItem, ListPage, Rect, Span, Style, Theme
from zettcode.tui.render import display_width, truncate
from zettcode.tui.widgets.chrome import KeyHint, draw_key_footer, draw_rule
from zettcode.tui.widgets.list import Part

from ..foreground import ForegroundChoice

_FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
    (("\u2191 \u2193", "move"), ("Enter", "select"), ("Esc", "back")),
    (("Enter", "select"), ("Esc", "back")),
    (("Esc", "back"),),
)


class ModelPage(ListPage):
    """The configured models as a selectable :class:`ListPage`.

    Each row carries the :class:`ModelInfo` (or :class:`ForegroundChoice`) itself, because the same model id
    can be configured twice against different endpoints and the chosen entry, not its name, is what the shell
    applies. The command wraps it in a bottom panel so the conversation stays visible while the model is chosen.
    """

    def __init__(
        self,
        client: Client,
        *,
        on_select: Callable[[ModelInfo], None],
        on_cancel: Callable[[], None],
        external: tuple[ForegroundChoice, ...] = (),
        on_external: Callable[[ForegroundChoice], None] | None = None,
        current: ForegroundChoice | None = None,
        bound: bool = False,
    ) -> None:
        """List every configured model, starting on the active one.

        Args:
            client: Supplies the models and marks which one is active.
            on_select: Receives the chosen entry; the same model id can appear
                twice with different endpoints, so the whole entry is passed.
            on_cancel: Called when the user presses Escape.
        """

        def select(item: ListItem) -> None:
            if isinstance(item.value, ForegroundChoice):
                if on_external is not None:
                    on_external(item.value)
            else:
                on_select(cast(ModelInfo, item.value))

        super().__init__((), title="", on_select=select, on_cancel=on_cancel)
        self._heading = "Select Model"
        self._subtitle_note = ""
        self._count = 0
        self.update_choices(client, external, current=current, bound=bound)

    def update_choices(
        self,
        client: Client,
        external: tuple[ForegroundChoice, ...],
        *,
        current: ForegroundChoice | None,
        bound: bool,
    ) -> None:
        """Replace the catalog, preserving the highlighted ID if it still exists."""
        previous = self.list.current
        models = () if bound else client.models
        if current not in external:
            current = None
        total = len(models) + len(external)
        self._count = total
        digits = len(str(max(1, total)))
        rows: list[ListItem] = []

        for index, entry in enumerate(models, start=1):
            is_current = entry.active and current is None
            prefix = f"{index:>{digits}}. "
            label = f"{prefix}{entry.name}{' (current)' if is_current else ''}"
            sub = f"ZettCode {SEPARATOR} {_subtitle(entry)}" if external else _subtitle(entry)
            rows.append(
                ListItem(
                    entry,
                    label,
                    sub,
                    parts=_subtitle_parts_builder(entry, prefix_harness="ZettCode" if external else None),
                    label_parts=_row_parts_builder(prefix, entry.name, active=is_current),
                    current=is_current,
                )
            )
        for index, choice in enumerate(external, start=len(models) + 1):
            is_current = choice == current
            prefix = f"{index:>{digits}}. "
            label = f"{prefix}{choice.label}{' (current)' if is_current else ''}"
            sub = f"{choice.title} {SEPARATOR} session model" + (
                f" {SEPARATOR} fixed for this session" if bound else ""
            )
            rows.append(
                ListItem(
                    choice,
                    label,
                    sub,
                    parts=_external_parts_builder(choice.title, bound=bound),
                    label_parts=_row_parts_builder(prefix, choice.label, active=is_current),
                    current=is_current,
                )
            )

        if external:
            if bound:
                self._heading = "Model"
                self._subtitle_note = f"bound to {external[0].title}"
                self.title = f"Model · bound to {external[0].title}"
            else:
                self._heading = "Select Model"
                self._subtitle_note = "choose a harness"
                self.title = "Select Model · choose a harness"
        else:
            self._heading = "Select Model"
            self._subtitle_note = "using ZettCode harness"
            self.title = "Select Model · using ZettCode harness"

        selected = (
            len(models) + external.index(current)
            if current is not None and current in external
            else next((i for i, entry in enumerate(models) if entry.active), 0)
        )

        if previous is not None:
            value = previous.value
            if isinstance(value, ForegroundChoice):
                selected = next(
                    (i for i, choice in enumerate(external, start=len(models)) if choice.argument == value.argument),
                    selected,
                )
            else:
                selected = next((i for i, entry in enumerate(models) if entry == value), selected)
        self.list.set_items(rows)
        self.list.select(selected, notify=False)

    def layout(self, rect: Rect) -> None:
        """Reserve top title + rule and bottom rule + key footer around the scrollable list."""
        super(ListPage, self).layout(rect)
        top = rect.y + 3
        bottom = rect.bottom - 2 if rect.height >= 6 else rect.bottom - 1
        self.list.layout(Rect(rect.x + 2, top, max(0, rect.width - 4), max(0, bottom - top)))

    def render(self, canvas: Canvas) -> None:
        """Paint the unified panel chrome around the model list."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=surface))
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)

        count_label = f"{self._count} {'model' if self._count == 1 else 'models'}"
        count_width = display_width(count_label)
        left_spans: list[Span] = [Span(self._heading, Style(foreground=theme.text, background=surface, bold=True))]
        if self._subtitle_note:
            left_spans.append(Span(f" {SEPARATOR} ", Style(foreground=theme.muted, background=surface)))
            left_spans.append(Span(self._subtitle_note, Style(foreground=theme.subtle, background=surface)))
        left_width = sum(display_width(span.text) for span in left_spans)
        if left_width + 2 + count_width <= room:
            canvas.draw_spans(x, self.rect.y + 1, tuple(left_spans), max_width=room - count_width - 2)
            canvas.draw_text(
                x + room - count_width,
                self.rect.y + 1,
                count_label,
                Style(foreground=theme.muted, background=surface),
                max_width=count_width,
            )
        else:
            canvas.draw_text(
                x,
                self.rect.y + 1,
                truncate(self.title, room),
                Style(foreground=theme.text, background=surface, bold=True),
                max_width=room,
            )

        if self.rect.height >= 4:
            draw_rule(canvas, theme, x, self.rect.y + 2, room, background=surface)
        self.list.render(canvas)
        footer_y = self.rect.bottom - 1
        if self.rect.height >= 6 and footer_y - 1 > self.rect.y + 2:
            draw_rule(canvas, theme, x, footer_y - 1, room, background=surface)
        draw_key_footer(canvas, theme, x, footer_y, room, _FOOTER_CANDIDATES, background=surface)


def _row_parts_builder(prefix: str, name: str, *, active: bool) -> Callable[[Theme], tuple[Part, ...]]:
    """Build a themed multi-colour parts callback for one model row."""

    def build(theme: Theme) -> tuple[Part, ...]:
        if active:
            return (
                (prefix, theme.muted),
                ("\u25cf ", theme.accent_bright),
                (name, theme.text),
                ("  current", theme.accent_bright),
            )
        return (
            (prefix, theme.muted),
            ("  ", None),
            (name, theme.text),
        )

    return build


def _subtitle_parts_builder(entry: ModelInfo, *, prefix_harness: str | None) -> Callable[[Theme], tuple[Part, ...]]:
    """Build colour-coded metadata parts for one native model entry."""

    def build(theme: Theme) -> tuple[Part, ...]:
        out: list[Part] = []
        sep = (f" {SEPARATOR} ", theme.muted)
        if prefix_harness is not None:
            out.append((prefix_harness, theme.tools.subagent))
            out.append(sep)
        source = f"plugin {entry.provider}" if entry.provider is not None else "file"
        out.append((source, theme.subtle))
        if entry.token_env is not None:
            out.append(sep)
            out.append((f"needs ${entry.token_env}", theme.warning))
        out.append(sep)
        out.append((entry.api, theme.muted))
        out.append(sep)
        if entry.multimodal:
            out.append(("multimodal", theme.accent_bright))
        else:
            out.append(("text", theme.muted))
        return tuple(out)

    return build


def _external_parts_builder(title: str, *, bound: bool) -> Callable[[Theme], tuple[Part, ...]]:
    """Build colour-coded metadata parts for one external-harness model choice."""

    def build(theme: Theme) -> tuple[Part, ...]:
        sep = (f" {SEPARATOR} ", theme.muted)
        out: list[Part] = [(title, theme.tools.subagent), sep, ("session model", theme.subtle)]
        if bound:
            out.extend((sep, ("fixed for this session", theme.warning)))
        return tuple(out)

    return build


def _subtitle(entry: ModelInfo) -> str:
    """Return the line under a model's name: where it came from, then what it is and what it still needs."""
    source = f"plugin {entry.provider}" if entry.provider is not None else "file"
    parts = [source]
    if entry.token_env is not None:
        parts.append(f"needs ${entry.token_env}")
    parts.extend([entry.api, "multimodal" if entry.multimodal else "text"])
    return f" {SEPARATOR} ".join(parts)

"""The full-screen model picker opened by ``/model``."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import cast

from zettcode.presenters.usage_charts import compact
from zettcode.sdk.client import Client
from zettcode.sdk.types import ModelInfo
from zettcode.tui import SEPARATOR, Canvas, ListItem, ListPage, Rect, Span, Style, Theme
from zettcode.tui.render import display_width, truncate, wrap_words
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
        self._bound = bound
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
        self._bound = bound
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

    def _detail_lines(self, room: int) -> list[str]:
        """Return wrapped detail lines for the highlighted model when truncated or when spare rows sit below the list."""
        item = self.list.current
        if item is None or room < 16 or self.rect.height < 9:
            return []
        has_bottom_rule = self.rect.height >= 6
        list_space = max(0, self.rect.height - 3 - (2 if has_bottom_rule else 1))
        col = self._balanced_column(room)
        label_w = self._rendered_label_width(item)
        desc_room = max(0, room - (2 + col + 2))
        truncated = label_w > col or display_width(item.description) > desc_room
        spare = list_space - len(self.list.items)
        if not truncated and spare <= 0:
            return []
        value = item.value
        if isinstance(value, ForegroundChoice):
            parts = [value.label, value.title, "session model"]
            if self._bound:
                parts.append("fixed for this session")
            text = f" {SEPARATOR} ".join(parts)
        elif isinstance(value, ModelInfo):
            source = f"plugin {value.provider}" if value.provider is not None else "file"
            parts = [value.name]
            if value.model and value.model != value.name:
                parts.append(f"id: {value.model}")
            if value.context_window:
                parts.append(f"{compact(value.context_window)} ctx")
            parts.append(source)
            parts.append(value.api)
            parts.append("multimodal" if value.multimodal else "text")
            if value.token_env is not None:
                parts.append(f"needs ${value.token_env}")
            text = f" {SEPARATOR} ".join(parts)
        else:
            return []
        free_rows = max(0, spare)
        max_lines = min(8, (2 if truncated else 0) + free_rows) if self.rect.height >= 12 else 1
        if max_lines <= 0:
            return []
        wrapped = wrap_words(text, room)
        if len(wrapped) > max_lines:
            return [*wrapped[: max_lines - 1], truncate(" ".join(wrapped[max_lines - 1 :]), room)]
        return wrapped

    def _list_geometry(self, rect: Rect) -> tuple[int, list[str], bool]:
        """Return ``(list_rows, detail_lines, has_bottom_rule)`` consistently for both layout and render."""
        room = max(0, rect.width - 4)
        footer_y = rect.bottom - 1
        has_bottom_rule = rect.height >= 6 and footer_y - 1 > rect.y + 2
        detail_lines = self._detail_lines(room)
        detail_space = (footer_y - (1 if has_bottom_rule else 0)) - (rect.y + 3)
        if detail_lines and detail_space <= len(detail_lines):
            detail_lines = []
        list_rows = max(0, detail_space - len(detail_lines))
        return list_rows, detail_lines, has_bottom_rule

    def _rendered_label_width(self, item: ListItem) -> int:
        if item.label_parts is not None:
            return sum(display_width(text) for text, _ in item.label_parts(self.theme))
        return display_width(item.label)

    def _balanced_column(self, room: int) -> int:
        """Compute label column width from actual rendered parts, balancing name and metadata on tight widths."""
        natural_label = max((self._rendered_label_width(item) for item in self.list.items), default=0)
        natural_desc = max((display_width(item.description) for item in self.list.items), default=0)
        if not natural_desc or 2 + natural_label + 2 + natural_desc <= room:
            return natural_label
        if room >= 44:
            # Keep metadata visible beside long model names rather than pushing it off the right edge.
            min_desc = min(natural_desc, max(16, (room - 4) * 38 // 100))
            return min(natural_label, max(18, room - 4 - min_desc))
        # Leave the list four columns for its description so it falls back to a truncated label rather than clipping.
        return min(natural_label, max(1, room - 8))

    def layout(self, rect: Rect) -> None:
        """Reserve top title + rule and bottom detail + rule + key footer around the scrollable list."""
        super(ListPage, self).layout(rect)
        room = max(0, rect.width - 4)
        list_rows, _, _ = self._list_geometry(rect)
        self.list.layout(Rect(rect.x + 2, rect.y + 3, room, list_rows))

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

        footer_y = self.rect.bottom - 1
        list_rows, detail_lines, has_bottom_rule = self._list_geometry(self.rect)
        self.list.layout(Rect(x, self.rect.y + 3, room, list_rows))
        col = self._balanced_column(room)
        rows = self.list.items
        if room - (2 + col + 2) < 8:
            # Too narrow for a readable description beside the name: the detail lines below carry it instead.
            rows = tuple(replace(item, description="") for item in rows)
        self.list.render_rows(canvas, rows, column=col)

        if detail_lines:
            detail_y = footer_y - (1 if has_bottom_rule else 0) - len(detail_lines)
            detail_style = Style(foreground=theme.subtle, background=surface)
            for idx, line in enumerate(detail_lines):
                canvas.draw_text(x, detail_y + idx, truncate(line, room), detail_style, max_width=room)
        if has_bottom_rule:
            draw_rule(canvas, theme, x, footer_y - 1, room, background=surface)
            if len(self.list.items) > list_rows > 0:
                shown_end = min(len(self.list.items), self.list.top + list_rows)
                pos_tag = f" {self.list.top + 1}-{shown_end}/{len(self.list.items)} "
                tag_w = display_width(pos_tag)
                if tag_w < room:
                    canvas.draw_text(
                        x + room - tag_w,
                        footer_y - 1,
                        pos_tag,
                        Style(foreground=theme.muted, background=surface),
                        max_width=tag_w,
                    )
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

"""The full-screen model picker opened by ``/model``."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast

from zettcode.tui import (
    SEPARATOR,
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    ListItem,
    ListPage,
    PasteEvent,
    Rect,
    Span,
    Style,
    TextEvent,
    Theme,
)
from zettcode.tui.render import display_width, truncate, wrap_words
from zettcode.tui.widgets.chrome import KeyHint, compact, draw_key_footer, draw_rule, tail_text
from zettcode.tui.widgets.list import Part
from zettcode.tui.widgets.search_field import CARET

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.client import Client
    from zettcode.sdk.types import ModelInfo


@dataclass(frozen=True, slots=True)
class ForegroundChoice:
    """A vendor alias, not a configured provider or a native ``ModelInfo``."""

    harness: str
    title: str
    model: str
    label: str

    @property
    def argument(self) -> str:
        """Distinguish this choice from a native model with the same bare name."""
        return f"{self.harness}:{self.model}"


_FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
    (("\u2191 \u2193", "move"), ("Type", "search"), ("Enter", "select"), ("Esc", "back")),
    (("\u2191 \u2193", "move"), ("Enter", "select"), ("Esc", "back")),
    (("Enter", "select"), ("Esc", "back")),
    (("Esc", "back"),),
)

_FILTERED_FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
    (("\u2191 \u2193", "move"), ("Enter", "select"), ("Backspace", "edit"), ("Esc", "clear")),
    (("Enter", "select"), ("Esc", "clear")),
    (("Esc", "clear"),),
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
            if item.disabled:
                return
            if isinstance(item.value, ForegroundChoice):
                if on_external is not None:
                    on_external(item.value)
            else:
                on_select(cast("ModelInfo", item.value))

        super().__init__((), title="", on_select=select, on_cancel=on_cancel)
        self._heading = "Select Model"
        self._subtitle_note = ""
        self._count = 0
        self._bound = bound
        self._query = ""
        self._all_items: tuple[ListItem, ...] = ()
        self._search_keys: tuple[str, ...] = ()
        self._default_selected = 0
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
        keys: list[str] = []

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
            keys.append(
                f"{entry.name} {entry.model} {entry.provider or 'file'} {entry.api} "
                f"{'multimodal' if entry.multimodal else 'text'} {sub}".casefold()
            )
        fixed_single = bound and len(external) <= 1
        for index, choice in enumerate(external, start=len(models) + 1):
            is_current = choice == current
            prefix = f"{index:>{digits}}. "
            label = f"{prefix}{choice.label}{' (current)' if is_current else ''}"
            bound_note = (
                f" {SEPARATOR} fixed for this session"
                if fixed_single
                else (f" {SEPARATOR} switch within {choice.title}" if bound else "")
            )
            sub = f"{choice.title} {SEPARATOR} session model{bound_note}"
            rows.append(
                ListItem(
                    choice,
                    label,
                    sub,
                    parts=_external_parts_builder(choice.title, bound=bound, fixed_single=fixed_single),
                    label_parts=_row_parts_builder(prefix, choice.label, active=is_current),
                    current=is_current,
                )
            )
            keys.append(f"{choice.label} {choice.title} {choice.harness} {choice.argument} {sub}".casefold())

        if external:
            if bound:
                self._heading = "Model"
                self._subtitle_note = (
                    f"bound to {external[0].title}" if fixed_single else f"switch within {external[0].title}"
                )
                self.title = f"Model \u00b7 {self._subtitle_note}"
            else:
                self._heading = "Select Model"
                self._subtitle_note = "choose a harness"
                self.title = "Select Model \u00b7 choose a harness"
        else:
            self._heading = "Select Model"
            self._subtitle_note = "using ZettCode harness"
            self.title = "Select Model \u00b7 using ZettCode harness"

        selected = (
            len(models) + external.index(current)
            if current is not None and current in external
            else next((i for i, entry in enumerate(models) if entry.active), 0)
        )

        if previous is not None and not previous.disabled:
            value = previous.value
            if isinstance(value, ForegroundChoice):
                selected = next(
                    (i for i, choice in enumerate(external, start=len(models)) if choice.argument == value.argument),
                    selected,
                )
            else:
                selected = next((i for i, entry in enumerate(models) if entry == value), selected)
        self._all_items = tuple(rows)
        self._search_keys = tuple(keys)
        self._default_selected = selected
        self._apply_filter(preferred_value=rows[selected].value if rows else None)

    @property
    def query(self) -> str:
        """Return the current live search filter text."""
        return self._query

    def _matches(self, haystack: str, tokens: tuple[str, ...]) -> bool:
        return all(token in haystack for token in tokens)

    def _apply_filter(self, *, preferred_value: object = None) -> None:
        """Filter ``_all_items`` by ``_query`` while keeping the highlighted choice when it still matches."""
        tokens = tuple(part for part in self._query.casefold().split() if part)
        if not tokens:
            filtered = list(self._all_items)
        else:
            filtered = [
                item for item, key in zip(self._all_items, self._search_keys, strict=True) if self._matches(key, tokens)
            ]
        if not filtered:
            self.list.set_items(
                [ListItem(None, f'No models matching "{self._query}"', "press Esc to clear search", disabled=True)]
            )
            return
        target = 0
        if preferred_value is not None:
            for idx, item in enumerate(filtered):
                if item.value == preferred_value:
                    target = idx
                    break
        elif not tokens:
            target = min(self._default_selected, len(filtered) - 1)
        self.list.set_items(filtered)
        self.list.select(target, notify=False)

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Type directly to filter models; Esc clears an active query before closing the picker."""
        search_enabled = (
            self._has_search_bar(self.rect) if not self.rect.empty else (not self._bound or len(self._all_items) > 1)
        )
        if not search_enabled:
            if self._query:
                self._query = ""
                self._apply_filter()
                host.invalidate()
            return super().capture_event(event, host)
        if isinstance(event, KeyEvent):
            if event.key == "escape" and self._query:
                current = self.list.current
                self._query = ""
                self._apply_filter(
                    preferred_value=current.value if (current is not None and not current.disabled) else None
                )
                host.invalidate()
                return True
            if event.key == "backspace" and not (event.alt or event.meta):
                if self._query:
                    current = self.list.current
                    self._query = self._query[:-1]
                    self._apply_filter(
                        preferred_value=current.value if (current is not None and not current.disabled) else None
                    )
                    host.invalidate()
                return True
            if event.key == "ctrl_u" or (event.control and event.key == "u"):
                if self._query:
                    current = self.list.current
                    self._query = ""
                    self._apply_filter(
                        preferred_value=current.value if (current is not None and not current.disabled) else None
                    )
                    host.invalidate()
                return True
        if isinstance(event, PasteEvent) and not (event.alt or event.control or event.meta):
            pasted = " ".join(event.text.splitlines()).strip()
            if pasted:
                current = self.list.current
                self._query += pasted
                self._apply_filter(
                    preferred_value=current.value if (current is not None and not current.disabled) else None
                )
                host.invalidate()
            return True
        if isinstance(event, TextEvent) and not (event.alt or event.control or event.meta):
            if event.text and event.text.isprintable():
                current = self.list.current
                self._query += event.text
                self._apply_filter(
                    preferred_value=current.value if (current is not None and not current.disabled) else None
                )
                host.invalidate()
            return True
        return super().capture_event(event, host)

    def _has_search_bar(self, rect: Rect) -> bool:
        return rect.height >= 7 and (not self._bound or len(self._all_items) > 1)

    def _list_top(self, rect: Rect) -> int:
        return rect.y + (4 if self._has_search_bar(rect) else 3)

    def _detail_lines(self, room: int) -> list[str]:
        """Return wrapped detail lines for the highlighted model when truncated or when spare rows sit below the list."""
        item = self.list.current
        if item is None or item.disabled or room < 16 or self.rect.height < 9:
            return []
        has_bottom_rule = self.rect.height >= 6
        top_offset = 4 if self._has_search_bar(self.rect) else 3
        list_space = max(0, self.rect.height - top_offset - (2 if has_bottom_rule else 1))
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
                parts.append("fixed for this session" if len(self._all_items) <= 1 else f"switch within {value.title}")
            text = f" {SEPARATOR} ".join(parts)
        elif value is not None:
            entry = cast("ModelInfo", value)
            source = f"plugin {entry.provider}" if entry.provider is not None else "file"
            parts = [entry.name]
            if entry.model and entry.model != entry.name:
                parts.append(f"id: {entry.model}")
            if entry.context_window:
                parts.append(f"{compact(entry.context_window)} ctx")
            parts.append(source)
            parts.append(entry.api)
            parts.append("multimodal" if entry.multimodal else "text")
            if entry.token_env is not None:
                parts.append(f"needs ${entry.token_env}")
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
        list_top = self._list_top(rect)
        has_bottom_rule = rect.height >= 6 and footer_y - 1 > list_top - 1
        detail_lines = self._detail_lines(room)
        detail_space = (footer_y - (1 if has_bottom_rule else 0)) - list_top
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
        """Reserve top title + rule + search bar and bottom detail + rule + key footer around the scrollable list."""
        super(ListPage, self).layout(rect)
        room = max(0, rect.width - 4)
        list_rows, _, _ = self._list_geometry(rect)
        self.list.layout(Rect(rect.x + 2, self._list_top(rect), room, list_rows))

    def _draw_search_bar(self, canvas: Canvas, theme: Theme, x: int, y: int, room: int, surface: str) -> None:
        """Draw a compact single-row live filter bar above the model list."""
        if room < 8:
            return
        bar_bg = theme.surface
        canvas.fill(x, y, room, 1, Style(background=bar_bg))
        matched = 0 if (len(self.list.items) == 1 and self.list.items[0].disabled) else len(self.list.items)
        badge = f" {matched}/{self._count} " if self._query else ""
        badge_w = display_width(badge)
        prefix = " Search: "
        prefix_w = display_width(prefix)
        field_room = max(0, room - prefix_w - badge_w - 1)
        canvas.draw_text(
            x,
            y,
            prefix,
            Style(
                foreground=theme.accent_bright if self._query else theme.subtle,
                background=bar_bg,
                bold=bool(self._query),
            ),
            max_width=room,
        )
        if field_room > 0:
            if self._query:
                shown = tail_text(self._query, max(0, field_room - 1))
                canvas.draw_text(
                    x + prefix_w,
                    y,
                    shown,
                    Style(foreground=theme.text, background=bar_bg),
                    max_width=field_room,
                )
                canvas.draw_text(
                    x + prefix_w + display_width(shown),
                    y,
                    CARET,
                    Style(foreground=theme.accent_bright, background=bar_bg),
                    max_width=1,
                )
            else:
                canvas.draw_text(
                    x + prefix_w,
                    y,
                    truncate("type to filter by name, id, or provider\u2026", field_room),
                    Style(foreground=theme.muted, background=bar_bg),
                    max_width=field_room,
                )
        if badge and badge_w < room:
            canvas.draw_text(
                x + room - badge_w,
                y,
                badge,
                Style(foreground=theme.accent_bright if matched else theme.warning, background=bar_bg, bold=True),
                max_width=badge_w,
            )

    def render(self, canvas: Canvas) -> None:
        """Paint the unified panel chrome around the model list."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=surface))
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)

        matched = 0 if (len(self.list.items) == 1 and self.list.items[0].disabled) else len(self.list.items)
        count_label = (
            f"{matched}/{self._count} models"
            if self._query
            else f"{self._count} {'model' if self._count == 1 else 'models'}"
        )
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
        if self._has_search_bar(self.rect):
            self._draw_search_bar(canvas, theme, x, self.rect.y + 3, room, surface)
        elif self._query:
            self._query = ""
            self._apply_filter()

        footer_y = self.rect.bottom - 1
        list_rows, detail_lines, has_bottom_rule = self._list_geometry(self.rect)
        self.list.layout(Rect(x, self._list_top(self.rect), room, list_rows))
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
        draw_key_footer(
            canvas,
            theme,
            x,
            footer_y,
            room,
            _FILTERED_FOOTER_CANDIDATES if self._query else _FOOTER_CANDIDATES,
            background=surface,
        )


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


def _external_parts_builder(
    title: str, *, bound: bool, fixed_single: bool = False
) -> Callable[[Theme], tuple[Part, ...]]:
    """Build colour-coded metadata parts for one external-harness model choice."""

    def build(theme: Theme) -> tuple[Part, ...]:
        sep = (f" {SEPARATOR} ", theme.muted)
        out: list[Part] = [(title, theme.tools.subagent), sep, ("session model", theme.subtle)]
        if bound:
            if fixed_single:
                out.extend((sep, ("fixed for this session", theme.warning)))
            else:
                out.extend((sep, (f"switch within {title}", theme.accent_bright)))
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


__all__ = ["ForegroundChoice", "ModelPage", "_subtitle"]

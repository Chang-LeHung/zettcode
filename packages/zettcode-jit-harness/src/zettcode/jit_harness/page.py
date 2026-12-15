"""The full-screen harness browser: repositories, tools and Markdown files in three tabs.

``Tab`` / ``Shift-Tab``, ``Left`` / ``Right``, or clicking a tab pill switches views. ``/`` filters the active tab;
``Enter`` borrows a harness on the Harnesses tab or opens a preview on the Tools and Files tabs; ``i`` opens details
for any selected row. The browser only reads the harness tree; ``gen`` and ``reset`` remain the commands that change
the run.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from zettcode.tui import (
    SEPARATOR,
    Canvas,
    Host,
    KeyEvent,
    ListItem,
    ListPage,
    MarkdownView,
    MouseAction,
    MouseEvent,
    PasteEvent,
    Rect,
    ScrollView,
    Span,
    StaticLines,
    Style,
    TextEvent,
    TextLine,
    Theme,
    Widget,
)
from zettcode.tui.render import display_width, truncate, wrap_columns
from zettcode.tui.widgets.chrome import (
    EMPTY_VALUE,
    RULE_GLYPH,
    KeyHint,
    TabHitbox,
    TabItem,
    draw_key_footer,
    draw_rule,
    draw_tab_bar,
    tail_text,
)

#: The gap between the table's columns.
COLUMN_GAP = 2

#: Maximum bytes read into the built-in Markdown file preview.
MAX_PREVIEW_BYTES = 131_072

#: ANSI CSI / OSC / single-ESC sequences stripped from untrusted text before painting.
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|P[^\x1b]*\x1b\\|[@-Z\\-_])")
#: C0/C1 control characters other than newline and tab.
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


@dataclass(frozen=True, slots=True)
class HarnessTarget:
    """One harness the current session can load: its display label, directory, scope, and short name."""

    label: str
    directory: Path
    scope: str = "workspace"
    name: str = ""


@dataclass(frozen=True, slots=True)
class TableRow:
    """One row of a tab: four cells, plus how the row is painted and inspected.

    ``target`` is set only by the Harnesses tab; Tools and Files rows carry ``None`` so Enter previews instead of
    borrowing.
    """

    target: HarnessTarget | None
    cells: tuple[str, str, str, str]
    current: bool = False
    danger: bool = False
    file_path: Path | None = None
    details: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TableView:
    """One tab: its heading, four column labels, rows, and optional empty-state hint."""

    title: str
    headers: tuple[str, str, str, str]
    rows: Sequence[TableRow]
    footer: str = "esc close"
    kind: str = ""
    empty_message: str = ""

    @property
    def resolved_kind(self) -> str:
        """Return ``harnesses``, ``tools``, ``files``, or the lower-cased title."""
        return self.kind or self.title.lower()


@dataclass(slots=True)
class _Preview:
    """Active inline detail or Markdown preview opened from a table row."""

    title: str
    subtitle: str
    widget: ScrollView
    pairs: tuple[tuple[str, str], ...] = ()
    heading: str = ""
    rendered_width: int = -1


def _sanitize_text(text: str) -> str:
    """Strip ANSI escape sequences and non-printable control characters, preserving newlines."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _ANSI_RE.sub("", cleaned)
    return _CTRL_RE.sub("", cleaned)


def _one_line(text: str) -> str:
    """Return a single-line terminal-safe string with newlines and tabs collapsed to spaces."""
    return _sanitize_text(text).replace("\n", " ").replace("\t", " ")


def _read_preview_file(path: Path) -> str:
    """Read up to ``MAX_PREVIEW_BYTES`` from a regular file without blocking on FIFOs or special nodes."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        return f"Could not read file:\n\n`{_one_line(str(error))}`"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return "*Cannot preview a non-regular file.*"
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_PREVIEW_BYTES + 1)
    except OSError as error:
        return f"Could not read file:\n\n`{_one_line(str(error))}`"
    truncated = len(raw) > MAX_PREVIEW_BYTES
    text = _sanitize_text(raw[:MAX_PREVIEW_BYTES].decode("utf-8", errors="replace"))
    if truncated:
        text += "\n\n---\n\n*Preview truncated at 128 KB.*"
    return text or "*Empty file.*"


def _shown(directory: Path) -> str:
    """Return the folder with the home directory collapsed to ``~``."""
    value = _one_line(str(directory))
    home = str(Path.home())
    if value == home or value.startswith(home + "/"):
        return "~" + value[len(home) :]
    return value


def _pad(value: str, width: int, *, right: bool = False) -> str:
    """Truncate and pad a cell to an exact display width."""
    fitted = truncate(value, width)
    padding = " " * max(0, width - display_width(fitted))
    return f"{padding}{fitted}" if right else f"{fitted}{padding}"


def _build_detail_lines(heading: str, pairs: Sequence[tuple[str, str]], width: int, theme: Theme) -> list[TextLine]:
    """Render grouped key-value pairs into styled lines for the inline detail preview."""
    width = max(12, width)
    safe_heading = _one_line(heading)
    heading_style = Style(foreground=theme.accent_bright, bold=True)
    rule_style = Style(foreground=theme.border)
    label_style = Style(foreground=theme.muted)
    value_style = Style(foreground=theme.text)
    safe_pairs = [(_one_line(label), _sanitize_text(value)) for label, value in pairs]
    label_width = (max((display_width(label) for label, _ in safe_pairs), default=0) + 2) if safe_pairs else 0
    stacked = width < label_width + 16
    lines: list[TextLine] = [
        *(TextLine((Span(row, heading_style),)) for row in wrap_columns(safe_heading, width)),
        TextLine((Span(RULE_GLYPH * min(width, max(display_width(safe_heading) + 4, 24)), rule_style),)),
    ]
    for label, raw_value in safe_pairs:
        value = raw_value.strip() or EMPTY_VALUE
        if stacked:
            lines.extend(TextLine((Span(row, label_style),)) for row in wrap_columns(label, width))
        room = max(1, width if stacked else width - label_width)
        wrapped = [row for part in value.splitlines() or [value] for row in wrap_columns(part, room)]
        for idx, row in enumerate(wrapped):
            label_cell = label if idx == 0 else ""
            padded_label = label_cell + " " * max(0, label_width - display_width(label_cell))
            prefix = () if stacked else (Span(padded_label, label_style),)
            lines.append(TextLine((*prefix, Span(row, value_style))))
    return lines


def _row_matches(row: TableRow, query: str) -> bool:
    """Return whether every whitespace-separated word of ``query`` appears in the row."""
    words = query.lower().split()
    if not words:
        return True
    haystack = " ".join(
        (
            *row.cells,
            row.target.label if row.target is not None else "",
            *(value for _, value in row.details),
        )
    ).lower()
    return all(word in haystack for word in words)


def _allocate_widths(view: TableView, rows: Sequence[TableRow], total: int) -> tuple[int, int, int, int]:
    """Compute responsive four-column widths that fit cleanly within ``total`` columns."""
    usable = max(24, total - 3 * COLUMN_GAP)
    kind = view.resolved_kind
    natural = [
        max(
            [
                display_width(view.headers[i]) + (2 if i == 0 else 0),
                *(display_width(_one_line(row.cells[i])) + (2 if i == 0 else 0) for row in rows),
            ]
        )
        for i in range(4)
    ]

    if kind == "files":
        # FILE, DESCRIPTION (flex), SIZE (compact right-aligned), PATH
        w0 = min(natural[0], max(12, min(28, usable // 3)))
        w2 = min(max(natural[2], 6), 12)
        w3 = min(natural[3], max(10, min(24, usable // 4)))
        w1 = max(10, usable - w0 - w2 - w3)
        return w0, w1, w2, w3

    if kind == "tools":
        # TOOL, SOURCE, STATUS, DESCRIPTION (flex)
        w0 = min(natural[0], max(12, min(26, usable // 3)))
        w1 = min(natural[1], max(10, min(20, usable // 4)))
        w2 = min(max(natural[2], 7), 11)
        w3 = max(10, usable - w0 - w1 - w2)
        return w0, w1, w2, w3

    # Harnesses (default): SESSION, TITLE, REPOSITORY, DESCRIPTION (flex)
    w0 = min(natural[0], max(16, min(24, usable // 3)))
    w1 = min(natural[1], max(8, min(24, usable // 4)))
    w2 = min(natural[2], max(10, min(20, usable // 5)))
    w3 = max(10, usable - w0 - w1 - w2)
    return w0, w1, w2, w3


def _glyph_for(row: TableRow, kind: str) -> str:
    """Return a shape-distinct semantic glyph for the first column."""
    if kind == "files":
        return "\u25c7"  # ◇
    if row.danger:
        return "\u2715"  # ✕
    if row.current:
        return "\u25cf"  # ●
    return "\u25cb"  # ○


class HarnessPage(ListPage):
    """A full-screen tabbed browser for harnesses, tools and Markdown files."""

    _PREVIEW_FOOTER: tuple[tuple[KeyHint, ...], ...] = (
        (("\u2191\u2193/jk", "scroll"), ("PgUp/PgDn", "page"), ("Esc", "back")),
        (("\u2191\u2193", "scroll"), ("Esc", "back")),
    )
    _SEARCH_FOOTER: tuple[tuple[KeyHint, ...], ...] = (
        (("Enter", "apply"), ("\u2191\u2193", "move"), ("Esc", "clear")),
        (("Enter", "apply"), ("Esc", "clear")),
    )

    def __init__(
        self,
        *,
        state: str,
        directory: Path,
        views: Sequence[TableView],
        on_switch: Callable[[HarnessTarget], None],
        on_close: Callable[[], None],
        active_label: str = "",
        on_unload: Callable[[], None] | None = None,
        on_default: Callable[[HarnessTarget], None] | None = None,
        on_delete: Callable[[HarnessTarget], None] | None = None,
    ) -> None:
        """Build the first view and keep the others for tab navigation."""
        if not views:
            raise ValueError("The harness page needs at least one view")
        self.views = tuple(views)
        self.index = 0
        self.state = state
        self.directory = directory
        self.active_label = _one_line(active_label)
        self._on_switch = on_switch
        self._on_unload = on_unload
        self._on_default = on_default
        self._on_delete = on_delete
        self._tab_hitboxes: list[TabHitbox] = []
        self._tab_row = -1
        self._filters: dict[int, str] = {}
        self._searching = False
        self._saved_selection: dict[int, int] = {}
        self._visible_rows: tuple[TableRow, ...] = ()
        self._pending_delete: HarnessTarget | None = None
        self._preview: _Preview | None = None
        self._preview_load: asyncio.Task[None] | None = None
        self._layout_width = 96
        self._col_widths: tuple[int, int, int, int] = _allocate_widths(self.views[0], self.views[0].rows, 92)
        super().__init__(
            [],
            title=f"{self.views[0].title} \u00b7 harness is {state}",
            footer=self.views[0].footer,
            on_select=self._activate_item,
            on_cancel=on_close,
        )
        self._rebuild_rows(preserve_selection=False)

    @property
    def children(self) -> tuple[Widget, ...]:
        """Expose the active preview scroll view or the table list."""
        if self._preview is not None:
            return (self._preview.widget,)
        return (self.list,)

    @property
    def _widths(self) -> tuple[int, int, int]:
        """Compatibility accessor for the first three column widths."""
        return self._col_widths[:3]

    def unmount(self) -> None:
        """Cancel any pending background preview load when the page unmounts."""
        self._cancel_preview_load()
        super().unmount()

    def _cancel_preview_load(self) -> None:
        if self._preview_load is not None:
            self._preview_load.cancel()
            self._preview_load = None

    def _attach_preview(self, preview: _Preview) -> None:
        self._close_preview()
        widget = preview.widget
        widget.parent = self
        widget.app = self.app
        if self._mounted:
            widget.mount()
        self._preview = preview
        if not self.rect.empty:
            self.layout(self.rect)
        self.invalidate()

    def _close_preview(self) -> None:
        self._cancel_preview_load()
        if self._preview is None:
            return
        widget = self._preview.widget
        if widget._mounted:
            widget.unmount()
        widget.parent = None
        widget.app = None
        self._preview = None
        if not self.rect.empty:
            self.layout(self.rect)
        self.invalidate()

    def _query(self) -> str:
        return self._filters.get(self.index, "")

    def _filtered_rows(self, view: TableView) -> tuple[TableRow, ...]:
        query = self._query().strip()
        if not query:
            return tuple(view.rows)
        return tuple(row for row in view.rows if _row_matches(row, query))

    def _make_list_item(self, view: TableView, row: TableRow) -> ListItem:
        kind = view.resolved_kind
        w0, w1, w2, _w3 = self._col_widths
        glyph = _glyph_for(row, kind)
        raw0, raw1, raw2, raw3 = (_one_line(cell) for cell in row.cells)
        c0 = _pad(f"{glyph} {raw0}", w0)
        c1 = _pad(raw1, w1)
        c2 = _pad(raw2, w2, right=(kind == "files"))
        gap = " " * COLUMN_GAP

        def label_parts(theme: Theme) -> tuple[tuple[str, str | None], ...]:
            if row.danger:
                g_col: str | None = theme.error
                c0_col: str | None = theme.error
                c1_col: str | None = theme.error
                c2_col: str | None = theme.error
            elif kind == "files":
                g_col = theme.accent
                c0_col = theme.text
                c1_col = theme.muted
                c2_col = theme.subtle
            elif kind == "tools":
                g_col = theme.accent if row.current else theme.muted
                c0_col = theme.accent if row.current else theme.text
                c1_col = theme.muted
                c2_col = theme.accent if row.current else theme.subtle
            else:
                g_col = theme.accent if row.current else theme.muted
                c0_col = theme.accent if row.current else theme.subtle
                c1_col = theme.text
                c2_col = theme.accent_bright if row.current else theme.accent

            if c0.startswith(f"{glyph} "):
                head: tuple[tuple[str, str | None], ...] = ((f"{glyph} ", g_col), (c0[2:], c0_col))
            else:
                head = ((c0, c0_col),)
            return (*head, (gap, None), (c1, c1_col), (gap, None), (c2, c2_col))

        short_label = f"{c0}{gap}{c1}{gap}{c2}"

        return ListItem(
            row.target,
            short_label,
            raw3,
            current=row.current,
            danger=row.danger,
            label_parts=label_parts,
        )

    def _rebuild_rows(self, *, preserve_selection: bool) -> None:
        view = self.views[self.index]
        rows = self._filtered_rows(view)
        self._visible_rows = rows
        avail = max(24, self._layout_width - self.list.MARKER_WIDTH)
        self._col_widths = _allocate_widths(view, view.rows, avail)
        previous_index = self.list.selected if preserve_selection else self._saved_selection.get(self.index, 0)
        items = [self._make_list_item(view, row) for row in rows]
        self.list.set_items(items)
        if items:
            self.list.select(min(max(0, previous_index), len(items) - 1), notify=False)

    def _activate_item(self, item: ListItem) -> None:
        if item.value is not None:
            self._on_switch(cast(HarnessTarget, item.value))
            return
        self._open_preview_for_selected()

    def _selected_row(self) -> TableRow | None:
        idx = self.list.selected
        if 0 <= idx < len(self._visible_rows):
            return self._visible_rows[idx]
        return None

    def _open_preview_for_selected(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        view = self.views[self.index]
        if row.file_path is not None:
            self._open_file_preview(row)
            return
        pairs = row.details or tuple(
            (header.title(), cell) for header, cell in zip(view.headers, row.cells, strict=True) if cell
        )
        title = _one_line(row.cells[0] or view.title)
        scroll = ScrollView(StaticLines([]), follow_tail=False, focusable=False, selectable=True)
        self._attach_preview(
            _Preview(
                title=title,
                subtitle=view.title,
                widget=scroll,
                pairs=pairs,
                heading=title,
            )
        )

    def _open_file_preview(self, row: TableRow) -> None:
        path = row.file_path
        assert path is not None
        title = _one_line(row.cells[0] or path.name)
        subtitle = _shown(path)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is None:
            markdown = MarkdownView(_read_preview_file(path), follow_tail=False, focusable=False)
            self._attach_preview(_Preview(title=title, subtitle=subtitle, widget=markdown))
            return

        markdown = MarkdownView("*Loading…*", follow_tail=False, focusable=False)
        preview = _Preview(title=title, subtitle=subtitle, widget=markdown)
        self._attach_preview(preview)

        async def load() -> None:
            body = await asyncio.to_thread(_read_preview_file, path)
            if self._preview is preview:
                markdown.set_text(body)
                self.invalidate()
                if self.app is not None:
                    self.app.invalidate()

        self._preview_load = loop.create_task(load())

    def _footer_candidates(self) -> tuple[tuple[KeyHint, ...], ...]:
        if self._preview is not None:
            return self._PREVIEW_FOOTER
        if self._searching:
            return self._SEARCH_FOOTER
        kind = self.views[self.index].resolved_kind
        if kind == "harnesses":
            full: list[KeyHint] = [("Tab/\u2190\u2192", "tab"), ("/", "filter"), ("Enter", "load")]
            if self._on_unload is not None:
                full.append(("u", "unload"))
            if self._on_default is not None:
                full.append(("d", "default"))
            if self._on_delete is not None:
                full.append(("x", "delete"))
            full.extend((("i", "details"), ("Esc", "close")))
            return (
                tuple(full),
                (("Tab", "tab"), ("Enter", "load"), ("u", "unload"), ("i", "details"), ("Esc", "close")),
                (("Enter", "load"), ("Esc", "close")),
            )
        action = "read" if kind == "files" else "details"
        return (
            (("Tab/\u2190\u2192", "tab"), ("/", "filter"), ("Enter/i", action), ("Esc", "close")),
            (("Tab", "tab"), ("Enter", action), ("Esc", "close")),
            (("Enter", action), ("Esc", "close")),
        )

    def _show(self, index: int) -> None:
        """Switch to a tab, remembering the previous tab's selection."""
        self._close_preview()
        self._searching = False
        self._pending_delete = None
        self._saved_selection[self.index] = self.list.selected
        index %= len(self.views)
        self.index = index
        view = self.views[index]
        self.title = f"{view.title} \u00b7 harness is {self.state}"
        self.footer = view.footer
        self._rebuild_rows(preserve_selection=False)
        if not self.rect.empty:
            self.layout(self.rect)
        self.invalidate()

    def _update_filter(self, value: str) -> None:
        self._filters[self.index] = _one_line(value)
        self._rebuild_rows(preserve_selection=False)
        self.invalidate()

    def _tab_click(self, event: MouseEvent) -> bool:
        if event.action is MouseAction.DOWN and event.button == 0 and event.y == self._tab_row:
            for start, end, idx in self._tab_hitboxes:
                if start <= event.x < end:
                    self._show(idx)
                    return True
        return False

    def _scroll_preview(self, key: str) -> bool:
        preview = self._preview
        if preview is None:
            return False
        widget = preview.widget
        step = max(1, widget.rect.height - 2)
        if key == "up":
            widget.scroll_by(-1)
        elif key == "down":
            widget.scroll_by(1)
        elif key == "page_up":
            widget.scroll_by(-step)
        elif key == "page_down":
            widget.scroll_by(step)
        elif key == "home":
            widget.scroll_to(0)
        elif key == "end":
            widget.scroll_end()
        else:
            return False
        self.invalidate()
        return True

    def capture_event(self, event: object, host: Host) -> bool:
        """Handle preview scrolling, search input, tab switching, and details before the list."""
        if self._preview is not None:
            if isinstance(event, KeyEvent):
                if event.alt or event.control or event.meta:
                    return False
                if event.key in ("escape", "backspace"):
                    self._close_preview()
                    return True
                if self._scroll_preview(event.key):
                    return True
                return True
            if isinstance(event, TextEvent):
                if event.alt or event.control or event.meta:
                    return False
                if event.text == "q":
                    self._close_preview()
                    return True
                if event.text == "j":
                    return self._scroll_preview("down")
                if event.text == "k":
                    return self._scroll_preview("up")
                return True
            if isinstance(event, MouseEvent):
                return self._preview.widget.handle(event, host)
            return False

        if self._searching:
            if isinstance(event, MouseEvent) and self._tab_click(event):
                return True
            if isinstance(event, KeyEvent):
                if event.control and event.key == "c":
                    return False
                if event.control and event.key == "u":
                    self._update_filter("")
                    return True
                if event.alt or event.control or event.meta:
                    return False
                if event.key == "escape":
                    self._searching = False
                    self._update_filter("")
                    return True
                if event.key == "enter":
                    self._searching = False
                    self.invalidate()
                    return True
                if event.key == "backspace":
                    self._update_filter(self._query()[:-1])
                    return True
                if event.key == "space":
                    self._update_filter(self._query() + " ")
                    return True
                if event.key in ("up", "down", "page_up", "page_down", "home", "end"):
                    return super().capture_event(event, host)
                return True
            if isinstance(event, TextEvent) and not (event.alt or event.control or event.meta):
                if event.text.isprintable():
                    self._update_filter(self._query() + event.text)
                return True
            if isinstance(event, PasteEvent):
                self._update_filter(self._query() + _one_line(event.text))
                return True
            return super().capture_event(event, host)

        if self._pending_delete is not None:
            if isinstance(event, TextEvent) and not (event.alt or event.control or event.meta) and event.text == "x":
                target = self._pending_delete
                self._pending_delete = None
                self.invalidate()
                if self._on_delete is not None:
                    self._on_delete(target)
                return True
            if isinstance(event, KeyEvent) and event.key == "escape":
                self._pending_delete = None
                self.invalidate()
                return True
            if isinstance(event, (KeyEvent, TextEvent, PasteEvent)):
                self._pending_delete = None
                self.invalidate()
                return True

        if isinstance(event, KeyEvent) and not (event.alt or event.control or event.meta):
            if event.key == "tab":
                self._show(self.index + 1)
                return True
            if event.key == "backtab":
                self._show(self.index - 1)
                return True
            if event.key == "right":
                self._show(self.index + 1)
                return True
            if event.key == "left":
                self._show(self.index - 1)
                return True
            if event.key == "escape" and self._query():
                self._update_filter("")
                return True
        elif isinstance(event, TextEvent) and not (event.alt or event.control or event.meta):
            if event.text == "/":
                self._searching = True
                self.invalidate()
                return True
            if event.text == "i":
                self._open_preview_for_selected()
                return True
            if self.views[self.index].resolved_kind == "harnesses":
                if event.text == "u" and self._on_unload is not None:
                    self._on_unload()
                    return True
                if event.text == "d" and self._on_default is not None:
                    row = self._selected_row()
                    if row is not None and row.target is not None:
                        self._on_default(row.target)
                    return True
                if event.text == "x" and self._on_delete is not None:
                    row = self._selected_row()
                    if row is not None and row.target is not None and row.target.scope == "workspace":
                        self._pending_delete = row.target
                        self.invalidate()
                    return True
        elif isinstance(event, MouseEvent) and self._tab_click(event):
            return True
        return super().capture_event(event, host)

    def layout(self, rect: Rect) -> None:
        """Reserve chrome for the tab bar, summary/search bar, column headers, and footer."""
        Widget.layout(self, rect)
        if rect.empty:
            self.list.layout(Rect(rect.x, rect.y, 0, 0))
            if self._preview is not None:
                self._preview.widget.layout(Rect(rect.x, rect.y, 0, 0))
            return

        room = max(0, rect.width - 4)
        footer_rows = 2 if rect.height >= 7 else (1 if rect.height >= 4 else 0)
        footer_top = rect.bottom - footer_rows

        if self._preview is not None:
            top = rect.y + 3
            body_height = max(0, footer_top - top)
            self._preview.widget.layout(Rect(rect.x + 2, top, room, body_height))
            return

        target_width = max(20, room)
        if target_width != self._layout_width:
            self._layout_width = target_width
            self._rebuild_rows(preserve_selection=True)

        header_rule = 1 if rect.height >= 9 else 0
        top = rect.y + 5 + header_rule
        height = max(0, footer_top - top)
        self.list.layout(Rect(rect.x + 2, top, room, height))

    def render(self, canvas: Canvas) -> None:
        """Draw the full-screen tabbed browser or its inline detail/file preview."""
        if self.rect.empty:
            self._tab_hitboxes.clear()
            self._tab_row = -1
            return
        theme = self.theme
        bg = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=bg))
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)

        if self._preview is not None:
            self._tab_hitboxes.clear()
            self._tab_row = -1
            self._render_preview(canvas, theme, x, room, bg)
            return

        view = self.views[self.index]
        tabs = tuple(TabItem(v.title, len(v.rows)) for v in self.views)
        state_badge = (
            Span("\u25cf on", Style(foreground=theme.accent_bright, background=bg, bold=True))
            if self.state == "on"
            else Span("\u25cb off", Style(foreground=theme.muted, background=bg))
        )
        footer_rows = 2 if self.rect.height >= 7 else (1 if self.rect.height >= 4 else 0)
        footer_top = self.rect.bottom - footer_rows

        if self.rect.height >= 2:
            self._tab_row = self.rect.y + 1
            draw_tab_bar(
                canvas,
                theme,
                x,
                self._tab_row,
                room,
                title="Harness",
                tabs=tabs,
                active=self.index,
                right_spans=(state_badge,),
                background=bg,
                hitboxes=self._tab_hitboxes,
            )
        else:
            self._tab_hitboxes.clear()
            self._tab_row = -1
        if self.rect.y + 2 < footer_top:
            draw_rule(canvas, theme, x, self.rect.y + 2, room, background=bg)
        if self.rect.y + 3 < footer_top:
            self._render_context_bar(canvas, theme, x, self.rect.y + 3, room, bg, view)
        if self.rect.y + 4 < footer_top:
            self._render_column_headers(canvas, theme, self.rect.y + 4, bg, view)
        if self.rect.height >= 9 and self.rect.y + 5 < footer_top:
            draw_rule(canvas, theme, x, self.rect.y + 5, room, background=bg)

        if self.list.items:
            self.list.render(canvas)
        elif self.list.rect.height > 0 and room > 0:
            if self._query().strip():
                empty = f"No rows match '{self._query().strip()}'."
            else:
                empty = view.empty_message or f"No {view.title.lower()} yet."
            canvas.draw_text(
                x,
                self.list.rect.y,
                truncate(empty, room),
                Style(foreground=theme.muted, background=bg),
                max_width=room,
            )

        if footer_rows >= 2:
            draw_rule(canvas, theme, x, self.rect.bottom - 2, room, background=bg)
        if footer_rows >= 1:
            draw_key_footer(canvas, theme, x, self.rect.bottom - 1, room, self._footer_candidates(), background=bg)

    def _render_context_bar(
        self, canvas: Canvas, theme: Theme, x: int, y: int, room: int, bg: str, view: TableView
    ) -> None:
        if self._pending_delete is not None:
            confirm_spans: tuple[Span, ...] = (
                Span("Delete ", Style(foreground=theme.error, background=bg, bold=True)),
                Span(self._pending_delete.label, Style(foreground=theme.text, background=bg, bold=True)),
                Span("? Press ", Style(foreground=theme.muted, background=bg)),
                Span("x", Style(foreground=theme.error, background=bg, bold=True)),
                Span(" again to confirm · Esc cancel", Style(foreground=theme.muted, background=bg)),
            )
            canvas.draw_spans(x, y, confirm_spans, max_width=room)
            return
        query = self._query()
        if self._searching:
            search_spans: tuple[Span, ...] = (
                Span("/ ", Style(foreground=theme.accent_bright, background=bg, bold=True)),
                Span(query, Style(foreground=theme.text, background=bg)),
                Span("\u2588", Style(foreground=theme.accent_bright, background=bg)),
                Span(f"  ({len(self._visible_rows)}/{len(view.rows)})", Style(foreground=theme.muted, background=bg)),
            )
            canvas.draw_spans(x, y, search_spans, max_width=room)
            return
        if query:
            filter_spans: tuple[Span, ...] = (
                Span("filter ", Style(foreground=theme.accent, background=bg, bold=True)),
                Span(query, Style(foreground=theme.text, background=bg)),
                Span(
                    f"  ({len(self._visible_rows)}/{len(view.rows)} {SEPARATOR} Esc clear)",
                    Style(foreground=theme.muted, background=bg),
                ),
            )
            canvas.draw_spans(x, y, filter_spans, max_width=room)
            return

        shown_dir = _shown(self.directory)
        if self.active_label:
            prefix = f"active {self.active_label}"
            sep = f" {SEPARATOR} "
            dir_room = max(0, room - display_width(prefix) - display_width(sep))
            spans_list: list[Span] = [
                Span("active ", Style(foreground=theme.muted, background=bg)),
                Span(self.active_label, Style(foreground=theme.accent, background=bg, bold=True)),
            ]
            if dir_room >= 8:
                spans_list.append(Span(sep, Style(foreground=theme.muted, background=bg)))
                spans_list.append(Span(tail_text(shown_dir, dir_room), Style(foreground=theme.subtle, background=bg)))
            canvas.draw_spans(x, y, tuple(spans_list), max_width=room)
        else:
            prefix = "unloaded"
            sep = f" {SEPARATOR} "
            dir_room = max(0, room - display_width(prefix) - display_width(sep))
            empty_spans: list[Span] = [Span(prefix, Style(foreground=theme.muted, background=bg))]
            if dir_room >= 8:
                empty_spans.append(Span(sep, Style(foreground=theme.muted, background=bg)))
                empty_spans.append(Span(tail_text(shown_dir, dir_room), Style(foreground=theme.subtle, background=bg)))
            canvas.draw_spans(x, y, tuple(empty_spans), max_width=room)

    def _render_column_headers(self, canvas: Canvas, theme: Theme, y: int, bg: str, view: TableView) -> None:
        style = Style(foreground=theme.muted, background=bg, bold=True)
        w0, w1, w2, _w3 = self._col_widths
        first = self.list.rect.x + self.list.MARKER_WIDTH
        second = first + w0 + COLUMN_GAP
        third = second + w1 + COLUMN_GAP
        fourth = first + w0 + w1 + w2 + 2 * COLUMN_GAP + self.list.COLUMN_GAP
        kind = view.resolved_kind
        for idx, (col_x, label, col_w) in enumerate(
            zip(
                (first, second, third, fourth),
                view.headers[:4],
                (w0, w1, w2, max(0, self.rect.right - 2 - fourth)),
                strict=True,
            )
        ):
            draw_x = col_x + 2 if idx == 0 else col_x
            draw_w = max(0, col_w - 2) if idx == 0 else col_w
            if draw_x >= self.rect.right - 2:
                break
            text = _pad(label, draw_w, right=(kind == "files" and idx == 2)) if idx < 3 else label
            canvas.draw_text(draw_x, y, text, style, max_width=max(0, self.rect.right - 2 - draw_x))

    def _render_preview(self, canvas: Canvas, theme: Theme, x: int, room: int, bg: str) -> None:
        preview = self._preview
        assert preview is not None
        if preview.pairs and preview.rendered_width != room:
            preview.rendered_width = room
            preview.widget.source = StaticLines(_build_detail_lines(preview.heading, preview.pairs, room, theme))

        footer_rows = 2 if self.rect.height >= 7 else (1 if self.rect.height >= 4 else 0)
        footer_top = self.rect.bottom - footer_rows

        if self.rect.height >= 2:
            left = (
                Span("\u2190 ", Style(foreground=theme.accent_bright, background=bg, bold=True)),
                Span(
                    truncate(preview.title, max(8, room // 2)), Style(foreground=theme.text, background=bg, bold=True)
                ),
            )
            used = canvas.draw_spans(x, self.rect.y + 1, left, max_width=room)
            rem = room - used - 2
            if preview.subtitle and rem >= 6:
                sub = tail_text(preview.subtitle, rem)
                canvas.draw_text(
                    x + room - display_width(sub),
                    self.rect.y + 1,
                    sub,
                    Style(foreground=theme.muted, background=bg),
                    max_width=rem,
                )
        if self.rect.y + 2 < footer_top:
            draw_rule(canvas, theme, x, self.rect.y + 2, room, background=bg)
        if preview.widget.rect.height > 0:
            preview.widget.render(canvas)
        if footer_rows >= 2:
            draw_rule(canvas, theme, x, self.rect.bottom - 2, room, background=bg)
        if footer_rows >= 1:
            draw_key_footer(canvas, theme, x, self.rect.bottom - 1, room, self._PREVIEW_FOOTER, background=bg)

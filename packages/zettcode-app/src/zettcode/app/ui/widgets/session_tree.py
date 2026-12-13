"""The terminal's read-only browser for a session tree snapshot."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from zettcode.broker.text import clean_text, clean_title, folder_name, tail_id
from zettcode.sdk.session_tree import SessionTree, TreeRow
from zettcode.tui import SEPARATOR, KeyEvent, Rect, Screen, TextEvent, Theme
from zettcode.tui.core.host import Host
from zettcode.tui.core.keymap import key_id
from zettcode.tui.render import Canvas, Span, Style, contrast, display_width, truncate, wrap_words
from zettcode.tui.widgets import ListItem, ListPage, ListView
from zettcode.tui.widgets.list import Part

from .document_page import DocumentPage

_CORE = ("ID", "HARNESS", "TITLE")
_EXTRA = ("STATE", "MODEL", "WORKSPACE")
_MARKS = 3  # Current, status, and fold. ListView draws its own cursor to the left.
_ID = 6
_GAP = ListView.COLUMN_GAP


def _literal(text: str) -> str:
    return clean_text(text).replace("\n", " ").replace("\t", " ")


def _fit(text: str, width: int) -> str:
    text = truncate(text, width)
    return text + " " * (width - display_width(text))


def _connectors(ancestors: list[bool], more_siblings: bool, width: int) -> str:
    """Keep the nearest ancestors and the row's own branch when the prefix won't fit."""
    joint = "├" if more_siblings else "└"
    if width < 2:
        return "…"[:width]
    if 2 * (len(ancestors) + 1) <= width:
        return "".join("│ " if more else "  " for more in ancestors) + joint + "─"
    if width == 2:
        return "…" + joint
    keep = (width - 3) // 2
    nearest = ancestors[-keep:] if keep else ()
    return "…" + "".join("│ " if more else "  " for more in nearest) + joint + "─"


def _state(row: TreeRow, local_only: bool) -> str:
    if row.issue == "unknown parent":
        return "unknown"
    session = row.session
    if session.active:
        return clean_title(session.status, 24) or "live"
    return "unseen" if local_only and session.status is None else "offline"


def _state_colour(theme: Theme, state: str) -> str:
    if state == "working":
        return theme.accent_bright
    if state in ("starting", "stopping", "unknown", "unseen"):
        return theme.warning
    return theme.text


@dataclass(frozen=True, slots=True)
class _Fields:
    core: tuple[str, str, str]
    extra: tuple[str, str, str]
    effort: str

    @property
    def model_with_effort(self) -> str:
        model = self.extra[1]
        return f"{model} · {self.effort}" if model and self.effort else model

    def extra_width(self, index: int) -> int:
        return display_width(self.model_with_effort if index == 1 else self.extra[index])


def _fields(row: TreeRow, local_only: bool) -> _Fields:
    session = row.session
    label = clean_title(session.title or session.name, 200)
    title = " · ".join(part for part in (row.issue, label) if part)
    return _Fields(
        (tail_id(session.session_id), clean_title(session.harness, 80) or "—", title or "—"),
        (
            _state(row, local_only),
            clean_title(session.telemetry.model, 200),
            clean_title(folder_name(session.workspace or ""), 80),
        ),
        clean_title(session.telemetry.effort, 40),
    )


def _detail_body(row: TreeRow, *, local_only: bool) -> str:
    session = row.session
    telemetry = session.telemetry
    parent_link = None
    if row.tree_parent_id:
        parent_link = "daemon attachment" if session.daemon_parent_session_id else "conversation lineage"
    fields = [
        ("Session ID", session.session_id),
        ("Current", "yes" if row.current else None),
        ("Title", session.title),
        ("Name", session.name),
        ("State", _state(row, local_only)),
        ("Kind", session.kind),
        ("Parent ID", row.tree_parent_id),
        ("Parent link", parent_link),
        ("Lineage note", row.issue),
        ("Workspace (broker display)" if session.workspace_is_display else "Workspace", session.workspace),
        ("Harness", session.harness),
        ("Model", telemetry.model),
        ("Effort", telemetry.effort),
    ]
    if telemetry.context_tokens is not None:
        context = f"{telemetry.context_tokens:,} tokens"
        if telemetry.context_window is not None:
            context = f"{telemetry.context_tokens:,} / {telemetry.context_window:,} tokens"
        fields.append(("Context", context))
    elif telemetry.context_window is not None:
        fields.append(("Context window", f"{telemetry.context_window:,} tokens"))
    if (cache := telemetry.session_cache) is not None and (rate := cache.rate) is not None:
        if cache.scope == "thread":
            coverage = "vendor thread totals; call coverage not reported"
        elif cache.scope == "turn":
            coverage = f"{cache.measured_calls}/{cache.observed_calls} tracked vendor turns measured"
            if not cache.from_start:
                coverage += "; incomplete history"
        else:
            coverage = f"{cache.measured_calls}/{cache.observed_calls} calls measured"
        fields.append(("Session cache hit", f"{rate:.1%} ({coverage})"))
    # Literal values: a title or path is not Markdown, and should not elide its end.
    return "\n".join(f"{label}: {_literal(value)}" for label, value in fields if value)


class _TreeDocument(DocumentPage):
    """Keep at least one line of text visible before spending rows on the title."""

    def __init__(self, text: str, *, title: str) -> None:
        super().__init__(text, title=title, plain=True)
        self._heading = title

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self.title = self._heading if rect.height >= 6 else ""


class SessionTreePage(ListPage):
    """Keep expansion and cursor identity independent of which session is current."""

    def __init__(self, tree: SessionTree, *, on_cancel: Callable[[], None]) -> None:
        self.tree = tree
        self.include_history = False
        self.collapsed: set[str] = set()
        self._views: dict[bool, tuple[str | None, str | None]] = {}  # Cursor and top row, by ID.
        self._rows: tuple[TreeRow, ...] = ()
        self._all_index = {row.session.session_id: i for i, row in enumerate(tree.all)}
        self._max_depth = max((row.depth for row in tree.all), default=0)
        self._fields = {row.session.session_id: _fields(row, bool(tree.broker_error)) for row in tree.all}
        # Core columns don't jump when switching tabs or folding. Only show optional fields available in this tab.
        self._wanted = tuple(
            max(len(heading), max((display_width(fields.core[i]) for fields in self._fields.values()), default=0))
            for i, heading in enumerate(_CORE)
        )
        self._extra = {
            history: tuple(
                max((self._fields[row.session.session_id].extra_width(i) for row in rows), default=0)
                for i in range(len(_EXTRA))
            )
            for history, rows in ((True, tree.all), (False, tree.active))
        }
        self._header = ""
        self._label_width = 0
        self._notice: list[str] = []
        self._notice_clipped = False
        super().__init__((), title="Session tree", on_cancel=on_cancel)
        self._rebuild()

    def _top_id(self) -> str | None:
        return self._rows[self.list.top].session.session_id if self._rows else None

    def _rebuild(self, selected: str | None = None, *, fallback: str | None = None, top: str | None = None) -> None:
        self._rows = tuple(self.tree.rows(include_history=self.include_history, collapsed=self.collapsed))
        self._relabel()
        indices = {row.session.session_id: i for i, row in enumerate(self._rows)}
        for sid in (selected, fallback):
            if sid is not None and sid in indices:
                self.list.select(indices[sid], notify=False)
                break
        else:
            self.list.select(next((i for i, row in enumerate(self._rows) if row.current), 0), notify=False)
        self.list.top = indices.get(top, 0) if top is not None else 0
        self.request_layout()

    def _columns(self, width: int) -> tuple[int, tuple[int, ...], tuple[int, ...]]:
        """Budget for branches and core fields first, then progressively add secondary fields."""
        room = max(0, width - _MARKS)
        full_prefix = 2 * self._max_depth
        prefix = min(room, full_prefix, 15, max(3, room - 26))
        room -= prefix
        # Reserve three cells per core label (one wide glyph plus an ellipsis) and three field gaps.
        identity = min(_ID, max(0, room - 9))
        if identity:
            room -= identity + 1
        labels = max(0, room - 2)  # Gaps before harness and title.
        harness = min(self._wanted[1], 16, labels - min(10, labels // 2))
        title_room = max(0, room - 1 - (harness + 1 if harness else 0))
        spare = title_room - min(self._wanted[2], 24)
        extra = []
        for key, wanted, minimum, limit in zip(
            _EXTRA, self._extra[self.include_history], (5, 12, 9), (12, 24, 24), strict=True
        ):
            budget = min(max(wanted, len(key)), limit, spare - _GAP)
            size = budget if wanted and budget >= min(minimum, max(wanted, len(key))) else 0
            extra.append(size)
            if size:
                spare -= size + _GAP
                title_room -= size + _GAP
        title = min(self._wanted[2], 48, title_room)
        return prefix, (identity, harness, title), tuple(extra)

    def _relabel(self) -> None:
        width = max(0, self.list.rect.width - self.list.MARKER_WIDTH)
        prefix, columns, extra = self._columns(width)
        header = " " * (prefix + _MARKS) + self._format_core(_CORE, columns)
        self._label_width = display_width(header)
        self._header = header + "".join(
            " " * _GAP + _fit(field, size) for field, size in zip(_EXTRA, extra, strict=True) if size
        )
        # Visible siblings determine whether a vertical line should continue in this view.
        last_child = {row.tree_parent_id: row.session.session_id for row in self._rows if row.depth}
        ancestors: list[bool] = []
        items = []
        for row in self._rows:
            session = row.session
            sid = session.session_id
            mark = "*" if row.current else " "
            fields = self._fields[sid]
            state = "●" if session.active else "○" if fields.extra[0] == "offline" else "?"
            fold = ("▸" if sid in self.collapsed else "▾") if row.has_children else "·"
            del ancestors[max(0, row.depth - 1) :]
            branch = ""
            if row.depth:
                more = last_child[row.tree_parent_id] != sid
                branch = _connectors(ancestors, more, prefix)
                ancestors.append(more)
            # Keep the distinguishable tail of an ID even when its column shrinks.
            text = branch + mark + state + fold + " " * (prefix - len(branch))
            text += self._format_core((fields.core[0][-columns[0] :], *fields.core[1:]), columns)
            state_text, model, workspace = fields.extra
            combined = fields.model_with_effort
            if display_width(combined) <= extra[1]:
                model = combined
            cells = tuple(
                (heading, _fit(cell or "—", size))
                for heading, cell, size in zip(_EXTRA, (state_text, model, workspace), extra, strict=True)
                if size
            )

            def parts(
                theme: Theme, cells: tuple[tuple[str, str], ...] = cells, state_text: str = state_text
            ) -> tuple[Part, ...]:
                return tuple(
                    (
                        (" " * _GAP if i else "") + piece,
                        _state_colour(theme, state_text) if name == "STATE" else theme.text,
                    )
                    for i, (name, piece) in enumerate(cells)
                )

            label = text[:width] if width < _MARKS else text.rstrip()
            items.append(
                ListItem(row, label, (" " * _GAP).join(cell for _, cell in cells), parts=parts, current=row.current)
            )
        index, top = self.list.selected, self.list.top
        self.list.set_items(items)
        self.list.select(index, notify=False)
        self.list.top = top

    @staticmethod
    def _format_core(fields: tuple[str, ...], columns: tuple[int, ...]) -> str:
        return "".join(" " + _fit(field, size) for field, size in zip(fields, columns, strict=True) if size)

    def layout(self, rect: Rect) -> None:
        resized = self.rect.width != rect.width
        super().layout(rect)
        room = max(0, rect.width - 4)
        self._notice = wrap_words(_literal(self.tree.broker_error), room) if room and self.tree.broker_error else []
        # Leave a body row when a short terminal has to clip the notice. The footer then offers the full reason.
        limit = max(0, rect.height - 6)
        self._notice_clipped = len(self._notice) > limit
        if self._notice_clipped:
            self._notice = self._notice[:limit]
            if limit:
                self._notice[-1] = truncate(self._notice[-1] + "…", room)
        top = 4 + len(self._notice)
        self.list.layout(Rect(rect.x + 2, rect.y + top, room, max(0, rect.height - top - 1)))
        if resized:
            self._relabel()

    def _summary(self) -> str:
        total = len(self.tree.all if self.include_history else self.tree.active)
        if not total:
            return "No indexed sessions" if self.include_history else "No active sessions"
        folded = total - len(self._rows)
        count = f"{total} {'session' if total == 1 else 'sessions'}"
        if folded:
            count = f"{len(self._rows)} of {total} shown · {folded} folded"
        return count

    def _draw_tabs(self, canvas: Canvas, x: int, y: int, room: int) -> None:
        theme = self.theme
        heading = Style(foreground=theme.text, background=theme.surface_alt, bold=True)
        ink = theme.surface_alt
        if contrast(ink, theme.accent) < 4.5:
            ink = max(("#ffffff", "#000000"), key=lambda colour: contrast(colour, theme.accent))
        selected = Style(foreground=ink, background=theme.accent, bold=True)
        active = Span("Active", heading) if self.include_history else Span(" Active ", selected)
        history = Span(" All ", selected) if self.include_history else Span("All", heading)
        gap = "  "
        tab_room = len(active.text) + len(gap) + len(history.text)
        if room < tab_room:
            canvas.draw_spans(x, y, (history if self.include_history else active,), max_width=room)
            return
        for title, after in ((self.title, 3), ("Tree", 2)):
            if len(title) + after + tab_room <= room:
                used = canvas.draw_text(x, y, title, heading) + after
                x, room = x + used, room - used
                break
        canvas.draw_spans(x, y, (active, Span(gap, heading), history), max_width=room)

    def _draw_footer(self, canvas: Canvas, x: int, room: int) -> None:
        theme = self.theme
        key = Style(foreground=theme.accent_bright, background=theme.surface_alt, bold=True)
        hint = Style(foreground=theme.text, background=theme.surface_alt)
        common = (("Tab", " tabs"), ("Esc", " back"))
        broker = (("b", " broker"),) if self._notice_clipped else ()
        details = (("i", " details"),) if self._rows else ()
        base = (*broker, *details, *common)
        bare = tuple((name, "") for name, _ in base)
        candidates: tuple[tuple[tuple[str, str], ...], ...] = (base, bare)
        if details:
            full = (*broker, *details, ("↑↓", " move"), ("←→/Enter", " fold"), ("Shift+←/→", " subtree"), *common)
            short = (*broker, *details, ("←→", " fold"), *common)
            candidates = (full, short, *candidates)
        for groups in candidates:
            if display_width(f" {SEPARATOR} ".join(name + label for name, label in groups)) <= room:
                break
        spans: list[Span] = []
        for name, label in groups:
            if spans:
                spans.append(Span(f" {SEPARATOR} ", hint))
            spans.extend((Span(name, key), Span(label, hint)))
        canvas.draw_spans(x, self.rect.bottom - 1, tuple(spans), max_width=room)

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        rect = self.rect
        surface = Style(background=theme.surface_alt)
        canvas.fill(rect.x, rect.y, rect.width, rect.height, surface)
        x, room = rect.x + 2, self.list.rect.width
        if rect.height > 2:
            self._draw_tabs(canvas, x, rect.y + 1, room)
        unmatched_summary = ""
        if rect.height > 3:
            summary = self._summary()
            if self.tree.broker_error:
                warning = Style(foreground=theme.warning, background=theme.surface_alt, bold=True)
                local = "Local records only"
                combined = f"{local} {SEPARATOR} {summary}"
                if display_width(combined) > room:
                    unmatched_summary, combined = summary, local
                canvas.draw_text(x, rect.y + 2, truncate(combined, room), warning)
                for line, notice in enumerate(self._notice, 3):
                    canvas.draw_text(x, rect.y + line, notice, warning, max_width=room)
            else:
                secondary = Style(foreground=theme.subtle, background=theme.surface_alt)
                canvas.draw_text(x, rect.y + 2, truncate(summary, room), secondary)
                legend = "* current · ● live · ○ offline · ? unknown"
                if display_width(summary) + 3 + display_width(legend) <= room:
                    canvas.draw_text(x + display_width(summary) + 3, rect.y + 2, legend, secondary)
        if self.list.rect.height:
            if self._rows:
                canvas.draw_text(
                    x + self.list.MARKER_WIDTH,
                    self.list.rect.y - 1,
                    self._header,
                    Style(foreground=theme.text, background=theme.surface_alt, bold=True),
                    max_width=max(0, room - self.list.MARKER_WIDTH),
                )
                self.list.render_rows(canvas, self.list.items, column=self._label_width)
            elif unmatched_summary:
                canvas.draw_text(x, self.list.rect.y, truncate(unmatched_summary, room), Style(foreground=theme.text))
        self._draw_footer(canvas, x, room)

    def _toggle_view(self, cursor: str | None) -> None:
        self._views[self.include_history] = cursor, self._top_id()
        self.include_history = not self.include_history
        view_cursor, view_top = self._views.get(self.include_history, (None, None))
        self._rebuild(view_cursor, fallback=cursor, top=view_top)

    def _fold_subtree(self, sid: str, *, collapse: bool) -> None:
        index = self._all_index[sid]
        depth = self.tree.all[index].depth
        update = self.collapsed.add if collapse else self.collapsed.discard
        # Use the validated All preorder, so an Active leaf can still fold its historical descendants.
        for i in range(index, len(self.tree.all)):
            row = self.tree.all[i]
            if i > index and row.depth <= depth:
                break
            if row.has_children:
                update(row.session.session_id)
        self._rebuild(sid, top=self._top_id())

    def capture_event(self, event: object, host: Host) -> bool:
        if isinstance(event, KeyEvent):
            key = key_id(event)
        elif isinstance(event, TextEvent) and not (event.alt or event.control or event.meta):
            key = event.text
        else:
            return super().capture_event(event, host)
        if key == "b" and self.tree.broker_error and self.app is not None:
            notice = _TreeDocument(_literal(self.tree.broker_error), title="Broker status")
            self.app.push_screen(Screen(notice, modal=True))
            return True
        selection = self.list.current
        row = selection.value if selection is not None else None
        if key in ("tab", "backtab", "shift_tab"):
            self._toggle_view(row.session.session_id if isinstance(row, TreeRow) else None)
            return True
        if isinstance(row, TreeRow):
            sid = row.session.session_id
            if key == "i" and self.app is not None:
                body = _detail_body(row, local_only=bool(self.tree.broker_error))
                self.app.push_screen(Screen(_TreeDocument(body, title="Session tree · Row details"), modal=True))
                return True
            if key in ("shift_left", "shift_right"):
                self._fold_subtree(sid, collapse=key == "shift_left")
                return True
            if key in ("left", "right", "enter"):
                if row.has_children and sid in self.collapsed and key in ("right", "enter"):
                    self.collapsed.remove(sid)
                    self._rebuild(sid, top=self._top_id())
                elif row.has_children and sid not in self.collapsed and key in ("left", "enter"):
                    self.collapsed.add(sid)
                    self._rebuild(sid, top=self._top_id())
                elif key == "left" and row.tree_parent_id is not None:
                    self._rebuild(row.tree_parent_id, top=self._top_id())
                elif key == "right" and row.has_children:
                    self.list.move(1)
                    self.invalidate()
                return True
        return super().capture_event(event, host)

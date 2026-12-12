"""The terminal's read-only browser for a session tree snapshot."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.broker.text import clean_title, folder_name, tail_id
from zettcode.sdk.session_tree import SessionTree, TreeRow
from zettcode.tui import KeyEvent, Rect
from zettcode.tui.core.host import Host
from zettcode.tui.core.keymap import key_id
from zettcode.tui.render import Canvas, Style, display_width, truncate
from zettcode.tui.widgets import ListItem, ListPage

_HEADINGS = ("ID", "HARNESS", "TITLE", "WORKSPACE")
_MARKS = 3  # Current, status, and fold. ListView draws its own cursor to the left.
_ID = 6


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
        self._fields: dict[str, tuple[str, str, str, str]] = {}
        for row in tree.all:
            session = row.session
            label = clean_title(session.title or session.name, 200)
            title = " · ".join(part for part in (row.issue, label) if part)
            self._fields[session.session_id] = (
                tail_id(session.session_id),
                clean_title(session.harness, 80) or "—",
                title or "—",
                clean_title(folder_name(session.workspace or ""), 80) or "—",
            )
        # Take widths from the snapshot, not the visible rows. Folding and Tab don't move the columns.
        self._wanted = tuple(
            max(len(heading), max((display_width(fields[i]) for fields in self._fields.values()), default=0))
            for i, heading in enumerate(_HEADINGS)
        )
        self._header = ""
        super().__init__(
            (),
            title="",
            footer="Tab switch · Esc back · ↑↓ move · ←→/Enter fold · Shift+←/→ subtree",
            on_cancel=on_cancel,
        )
        self._rebuild()

    def _top_id(self) -> str | None:
        return self._rows[self.list.top].session.session_id if self._rows else None

    def _rebuild(self, selected: str | None = None, *, fallback: str | None = None, top: str | None = None) -> None:
        self.title = f"{'All' if self.include_history else 'Active'} · Session tree"
        self._rows = tuple(self.tree.rows(include_history=self.include_history, collapsed=self.collapsed))
        if self.tree.broker_error:
            self.subtitle = "Broker unavailable · local records only"
        elif not self._rows:
            self.subtitle = "No indexed sessions" if self.include_history else "No active sessions"
        else:
            self.subtitle = "* current · ● live · ○ offline · ? unknown"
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

    def _columns(self, width: int) -> tuple[int, tuple[int, ...]]:
        """Budget for branches and core fields first; spend spare cells on the workspace."""
        room = max(0, width - _MARKS)
        # Keep the branch and, if needed, one cell for its elided ancestors. Cap the indent even on wide screens.
        full_prefix = 2 * self._max_depth
        prefix = min(room, full_prefix, 15, max(3, room - 26))
        room -= prefix
        # Reserve three cells per core label (one wide glyph plus an ellipsis) and three field gaps.
        identity = min(_ID, max(0, room - 9))
        if identity:
            room -= identity + 1
        # Split tight space between harness and title; a long harness must leave room for a title.
        labels = max(0, room - 2)  # Gaps before harness and title.
        harness = min(self._wanted[1], 16, labels - min(10, labels // 2))
        title_room = max(0, room - 1 - (harness + 1 if harness else 0))
        # Only add the workspace after a useful title, or the full title if it is short.
        workspace = min(self._wanted[3], 24, max(0, title_room - min(self._wanted[2], 24) - 1))
        if workspace < 6:
            workspace = 0
        title = min(self._wanted[2], title_room - (workspace + 1 if workspace else 0))
        return prefix, (identity, harness, title, workspace)

    def _relabel(self) -> None:
        width = max(0, self.list.rect.width - self.list.MARKER_WIDTH)
        prefix, columns = self._columns(width)
        self._header = " " * (prefix + _MARKS) + self._format_fields(_HEADINGS, columns)
        # Visible siblings determine whether a vertical line should continue in this view.
        last_child = {row.tree_parent_id: row.session.session_id for row in self._rows if row.depth}
        ancestors: list[bool] = []
        items = []
        for row in self._rows:
            session = row.session
            sid = session.session_id
            mark = "*" if row.current else " "
            state = "?" if row.issue == "unknown parent" else "●" if session.active else "○"
            fold = ("▸" if sid in self.collapsed else "▾") if row.has_children else "·"
            del ancestors[max(0, row.depth - 1) :]
            branch = ""
            if row.depth:
                more = last_child[row.tree_parent_id] != sid
                branch = _connectors(ancestors, more, prefix)
                ancestors.append(more)
            fields = self._fields[sid]
            # Keep the distinguishable tail of an ID even when its column shrinks.
            text = branch + mark + state + fold + " " * (prefix - len(branch))
            text += self._format_fields((fields[0][-columns[0] :], *fields[1:]), columns)
            items.append(ListItem(row, text[:width] if width < _MARKS else text.rstrip(), current=row.current))
        index, top = self.list.selected, self.list.top
        self.list.set_items(items)
        self.list.select(index, notify=False)
        self.list.top = top

    @staticmethod
    def _format_fields(fields: tuple[str, ...], columns: tuple[int, ...]) -> str:
        return "".join(" " + _fit(field, size) for field, size in zip(fields, columns, strict=True) if size)

    def layout(self, rect: Rect) -> None:
        resized = self.rect.width != rect.width
        super().layout(rect)
        if resized:
            self._relabel()

    def render(self, canvas: Canvas) -> None:
        super().render(canvas)
        if self._rows and self.list.rect.height:
            x = self.list.rect.x + self.list.MARKER_WIDTH
            canvas.draw_text(
                x,
                self.list.rect.y - 1,
                self._header,
                Style(foreground=self.theme.muted, background=self.theme.surface_alt, bold=True),
                max_width=max(0, self.list.rect.width - self.list.MARKER_WIDTH),
            )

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
        if not isinstance(event, KeyEvent):
            return super().capture_event(event, host)
        key = key_id(event)
        selection = self.list.current
        row = selection.value if selection is not None else None
        if key == "tab":
            self._toggle_view(row.session.session_id if isinstance(row, TreeRow) else None)
            return True
        if isinstance(row, TreeRow):
            sid = row.session.session_id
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

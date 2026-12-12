"""The terminal's read-only browser for a session tree snapshot."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.broker.text import clean_title, folder_name, tail_id
from zettcode.sdk.session_tree import SessionTree, TreeRow
from zettcode.tui import KeyEvent, Rect
from zettcode.tui.core.host import Host
from zettcode.tui.widgets import ListItem, ListPage


class SessionTreePage(ListPage):
    """Keep expansion and cursor identity independent of which session is current."""

    def __init__(self, tree: SessionTree, *, on_cancel: Callable[[], None]) -> None:
        self.tree = tree
        self.include_history = False
        self.collapsed: set[str] = set()
        self._cursor: dict[bool, str] = {}
        self._rows: tuple[TreeRow, ...] = ()
        super().__init__((), title="", footer="Tab switch · Esc back · ↑↓ move · ←→/Enter fold", on_cancel=on_cancel)
        self._rebuild(prefer_current=True)

    def _rebuild(self, selected: str | None = None, *, prefer_current: bool = False) -> None:
        self.title = f"{'All' if self.include_history else 'Active'} · Session tree"
        self._rows = tuple(self.tree.rows(include_history=self.include_history, collapsed=self.collapsed))
        if self.tree.broker_error:
            self.subtitle = "Broker unavailable · local records only"
        elif not self._rows:
            self.subtitle = "No indexed sessions" if self.include_history else "No active sessions"
        else:
            self.subtitle = "* current · ○ offline · ? unknown"
        self._relabel()
        for i, row in enumerate(self._rows):
            if row.session.session_id == selected or (prefer_current and row.current):
                self.list.select(i, notify=False)
                break
        self.request_layout()

    def _relabel(self) -> None:
        """Reserve the identity and status columns before giving space to deep indentation and labels."""
        width = self.rect.width
        items = []
        for row in self._rows:
            session = row.session
            sid = session.session_id
            mark = "*" if row.current else " "
            state = "?" if row.issue == "unknown parent" else "●" if session.active else "○"
            fold = ("▸" if sid in self.collapsed else "▾") if row.has_children else "·"
            max_indent = min(14, max(0, (width - 23) // 3))
            indent = " " * min(row.depth, max_indent)
            if row.depth > max_indent:
                indent += f"{row.depth}· "
            label = clean_title(session.title or session.name, 200)
            if row.issue:
                label = f"{row.issue}{' · ' + label if label else ''}"
            workspace = clean_title(folder_name(session.workspace or ""), 80)
            detail = " · ".join(part for part in (label, workspace) if part)
            text = f"{mark}{state}{fold} {indent}{tail_id(sid)} {detail}".rstrip()
            items.append(ListItem(row, text, current=row.current))
        index = self.list.selected
        top = self.list.top
        self.list.set_items(items)
        self.list.select(index, notify=False)
        self.list.top = top

    def layout(self, rect: Rect) -> None:
        resized = self.rect.width != rect.width
        super().layout(rect)
        if resized:
            self._relabel()

    def capture_event(self, event: object, host: Host) -> bool:
        if not isinstance(event, KeyEvent) or event.control or event.alt or event.shift or event.meta:
            return super().capture_event(event, host)
        selection = self.list.current
        row = selection.value if selection is not None else None
        if event.key == "tab":
            if isinstance(row, TreeRow):
                self._cursor[self.include_history] = row.session.session_id
            self.include_history = not self.include_history
            visible = {
                item.session.session_id
                for item in self.tree.rows(include_history=self.include_history, collapsed=self.collapsed)
            }
            selected = self._cursor.get(self.include_history)
            if selected not in visible:
                selected = (
                    row.session.session_id if isinstance(row, TreeRow) and row.session.session_id in visible else None
                )
            self._rebuild(selected, prefer_current=selected is None)
            return True
        if isinstance(row, TreeRow) and event.key in ("left", "right", "enter"):
            sid = row.session.session_id
            if row.has_children and sid in self.collapsed and event.key in ("right", "enter"):
                self.collapsed.remove(sid)
                self._rebuild(sid)
            elif row.has_children and sid not in self.collapsed and event.key in ("left", "enter"):
                self.collapsed.add(sid)
                self._rebuild(sid)
            elif event.key == "left" and row.tree_parent_id is not None:
                self._rebuild(row.tree_parent_id)
            elif event.key == "right" and row.has_children:
                self.list.move(1)
                self.invalidate()
            return True
        return super().capture_event(event, host)

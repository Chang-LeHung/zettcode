"""The terminal's browser for a session tree snapshot."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from zettcode.broker.text import clean_text, clean_title, folder_name, tail_id
from zettcode.sdk.harnesses import external_harness_title
from zettcode.sdk.session_tree import SessionTree, TreeRow
from zettcode.tui import SEPARATOR, KeyEvent, PasteEvent, Rect, Screen, Span, TextEvent, Theme
from zettcode.tui.core.host import Host
from zettcode.tui.core.keymap import key_id
from zettcode.tui.render import Canvas, Style, display_width, truncate, wrap_words
from zettcode.tui.widgets import ListItem, ListPage, ListView
from zettcode.tui.widgets.list import Part
from zettcode.wire import HARNESS_ZETTCODE

from .chrome import (
    EMPTY_VALUE,
    DetailPage,
    DetailSection,
    KeyHint,
    TabItem,
    context_colour,
    draw_key_footer,
    draw_rule,
    draw_tab_bar,
    state_colour,
    state_glyph,
    tail_text,
)
from .document_page import DocumentPage

_EXTRA = ("STATE", "HARNESS", "MODEL", "CTX", "WORKSPACE", "ID")
_RIGHT_EXTRA = frozenset({"CTX", "ID"})
_GAP = ListView.COLUMN_GAP


def _literal(text: str) -> str:
    return clean_text(text).replace("\n", " ").replace("\t", " ")


def _align(name: str, text: str, width: int) -> str:
    text = truncate(text, width)
    pad = " " * max(0, width - display_width(text))
    return pad + text if name in _RIGHT_EXTRA else text + pad


def _harness_label(harness: str | None, *, compact: bool = True) -> str:
    if not harness:
        return EMPTY_VALUE
    if harness == HARNESS_ZETTCODE:
        return "ZettCode"
    label = clean_title(external_harness_title(harness) or harness, 80) or EMPTY_VALUE
    if compact and " (" in label and label.endswith(")"):
        label = label.split(" (", 1)[0].strip()
    return label


def _connectors(ancestors: list[bool], more_siblings: bool, width: int) -> str:
    """Keep the nearest ancestors and the row's own branch when the prefix won't fit."""
    joint = "\u251c" if more_siblings else "\u2514"
    if width < 2:
        return "\u2026"[:width]
    if 2 * (len(ancestors) + 1) <= width:
        return "".join("\u2502 " if more else "  " for more in ancestors) + joint + "\u2500"
    if width == 2:
        return "\u2026" + joint
    keep = (width - 3) // 2
    nearest = ancestors[-keep:] if keep else ()
    return "\u2026" + "".join("\u2502 " if more else "  " for more in nearest) + joint + "\u2500"


def _state(row: TreeRow, local_only: bool) -> str:
    if row.issue == "unknown parent":
        return "unknown"
    session = row.session
    if session.active:
        return clean_title(session.status, 24) or "live"
    return "unseen" if local_only and session.status is None else "offline"


def _ctx_percent(row: TreeRow) -> tuple[str, float | None]:
    tokens = row.session.telemetry.context_tokens
    window = row.session.telemetry.context_window
    if tokens is None or window is None or window <= 0:
        return "", None
    pct = 100.0 * tokens / window
    return f"{pct:.0f}%", pct


@dataclass(frozen=True, slots=True)
class _Fields:
    title: str
    state: str
    harness: str
    model: str
    effort: str
    ctx_text: str
    ctx_pct: float | None
    workspace: str
    short_id: str
    search_blob: str

    @property
    def model_with_effort(self) -> str:
        return f"{self.model} \u00b7 {self.effort}" if self.model and self.effort else self.model

    def extra_value(self, index: int) -> str:
        if index == 0:
            return self.state
        if index == 1:
            return self.harness
        if index == 2:
            return self.model_with_effort
        if index == 3:
            return self.ctx_text
        if index == 4:
            return self.workspace
        return self.short_id

    def extra_width(self, index: int) -> int:
        return display_width(self.extra_value(index))


def _fields(row: TreeRow, local_only: bool) -> _Fields:
    session = row.session
    label = clean_title(session.title or session.name, 200)
    title = " \u00b7 ".join(part for part in (row.issue, label) if part) or EMPTY_VALUE
    state = _state(row, local_only)
    harness = _harness_label(session.harness)
    model = clean_title(session.telemetry.model, 200)
    effort = clean_title(session.telemetry.effort, 40)
    ctx_text, ctx_pct = _ctx_percent(row)
    workspace = clean_title(folder_name(session.workspace or ""), 80)
    short_id = tail_id(session.session_id)
    blob = " ".join(
        part
        for part in (
            session.session_id,
            session.title or "",
            session.name or "",
            row.issue or "",
            state,
            harness,
            session.harness or "",
            model,
            effort,
            workspace,
            session.workspace or "",
        )
        if part
    ).lower()
    return _Fields(title, state, harness, model, effort, ctx_text, ctx_pct, workspace, short_id, blob)


def _detail_sections(row: TreeRow, *, local_only: bool) -> tuple[DetailSection, ...]:
    session = row.session
    telemetry = session.telemetry
    parent_link = None
    if row.tree_parent_id:
        parent_link = "daemon attachment" if session.daemon_parent_session_id else "conversation lineage"
    identity = [
        (label, value)
        for label, value in (
            ("Session ID", session.session_id),
            ("Current", "yes" if row.current else None),
            ("Title", session.title),
            ("Name", session.name),
            ("State", _state(row, local_only)),
            ("Kind", session.kind),
            ("Workspace (broker display)" if session.workspace_is_display else "Workspace", session.workspace),
        )
        if value
    ]
    lineage = [
        (label, value)
        for label, value in (
            ("Parent ID", row.tree_parent_id),
            ("Parent link", parent_link),
            ("Lineage note", row.issue),
        )
        if value
    ]
    model_fields: list[tuple[str, str]] = [
        (label, value)
        for label, value in (
            ("Harness", _harness_label(session.harness, compact=False) if session.harness else None),
            ("Model", telemetry.model),
            ("Effort", telemetry.effort),
        )
        if value
    ]
    if telemetry.context_tokens is not None:
        context = f"{telemetry.context_tokens:,} tokens"
        if telemetry.context_window is not None:
            pct = 100.0 * telemetry.context_tokens / telemetry.context_window if telemetry.context_window > 0 else 0.0
            context = f"{telemetry.context_tokens:,} / {telemetry.context_window:,} tokens ({pct:.1f}%)"
        model_fields.append(("Context", context))
    elif telemetry.context_window is not None:
        model_fields.append(("Context window", f"{telemetry.context_window:,} tokens"))
    if (cache := telemetry.session_cache) is not None and (rate := cache.rate) is not None:
        if cache.scope == "thread":
            coverage = "vendor thread totals; call coverage not reported"
        elif cache.scope == "turn":
            coverage = f"{cache.measured_calls}/{cache.observed_calls} tracked vendor turns measured"
            if not cache.from_start:
                coverage += "; incomplete history"
        else:
            coverage = f"{cache.measured_calls}/{cache.observed_calls} calls measured"
        model_fields.append(("Session cache hit", f"{rate:.1%} ({coverage})"))
    return (
        ("Identity", identity),
        ("Lineage", lineage),
        ("Model & usage", model_fields),
    )


class _TreeDocument(DocumentPage):
    """Keep at least one line of text visible before spending rows on the title."""

    def __init__(self, text: str, *, title: str) -> None:
        super().__init__(text, title=title, plain=True)
        self._heading = title

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self.title = self._heading if rect.height >= 6 else ""


class SessionTreePage(ListPage):
    """Keep expansion, search, and cursor identity independent of which session is current."""

    def __init__(self, tree: SessionTree, *, on_cancel: Callable[[], None]) -> None:
        self.tree = tree
        self.include_history = False
        self.collapsed: set[str] = set()
        self.query = ""
        self.searching = False
        self._views: dict[bool, tuple[str | None, str | None]] = {}
        self._rows: tuple[TreeRow, ...] = ()
        self._all_index = {row.session.session_id: i for i, row in enumerate(tree.all)}
        self._max_depth = max((row.depth for row in tree.all), default=0)
        self._fields = {row.session.session_id: _fields(row, bool(tree.broker_error)) for row in tree.all}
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
        self._show_rule = True
        self._folded = 0
        super().__init__((), title="Session tree", on_cancel=on_cancel)
        self._rebuild()

    def _top_id(self) -> str | None:
        return self._rows[self.list.top].session.session_id if self._rows else None

    def _filtered_rows(self) -> tuple[TreeRow, ...]:
        words = self.query.lower().split()
        # Expand collapsed branches while a filter is active so hidden descendants remain searchable.
        raw = tuple(self.tree.rows(include_history=self.include_history, collapsed=() if words else self.collapsed))
        if not words:
            return raw
        by_id = {row.session.session_id: row for row in raw}
        keep: set[str] = set()
        for row in raw:
            sid = row.session.session_id
            blob = self._fields[sid].search_blob
            if all(word in blob for word in words):
                keep.add(sid)
                parent_id = row.tree_parent_id
                while parent_id is not None and parent_id in by_id and parent_id not in keep:
                    keep.add(parent_id)
                    parent_id = by_id[parent_id].tree_parent_id
        return tuple(row for row in raw if row.session.session_id in keep)

    def _rebuild(self, selected: str | None = None, *, fallback: str | None = None, top: str | None = None) -> None:
        total = len(self.tree.all if self.include_history else self.tree.active)
        visible_unfiltered = tuple(self.tree.rows(include_history=self.include_history, collapsed=self.collapsed))
        self._folded = total - len(visible_unfiltered)
        self._rows = self._filtered_rows()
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

    def _columns(self, width: int) -> tuple[int, int, tuple[int, ...]]:
        """Allocate hierarchy-first SESSION column, then progressively add secondary telemetry columns."""
        full_prefix = 2 * self._max_depth
        prefix = min(max(2 if width >= 6 else 0, width - 8), full_prefix, 14, max(3, width - 24))
        # Specs: (heading, min_width, max_width)
        specs = (
            ("STATE", 5, 10),
            ("HARNESS", 7, 13),
            ("MODEL", 10, 22),
            ("CTX", 4, 5),
            ("WORKSPACE", 9, 18),
            ("ID", 6, 6),
        )
        # Keep the SESSION column generous so the hierarchy + title always reads naturally.
        min_session = min(width, max(24, prefix + 20))
        spare = max(0, width - min_session)
        extra: list[int] = []
        for idx, (heading, minimum, limit) in enumerate(specs):
            wanted = self._extra[self.include_history][idx]
            if not wanted:
                extra.append(0)
                continue
            need = min(max(wanted, len(heading)), limit)
            if heading == "MODEL" and wanted > limit:
                # If model+effort exceeds the cap, fit the bare model names instead of leaving trailing blanks.
                rows = self.tree.all if self.include_history else self.tree.active
                bare = max((display_width(self._fields[r.session.session_id].model) for r in rows), default=0)
                fitting = max(
                    (
                        display_width(self._fields[r.session.session_id].model_with_effort)
                        for r in rows
                        if display_width(self._fields[r.session.session_id].model_with_effort) <= limit
                    ),
                    default=0,
                )
                need = min(max(bare, fitting, len(heading)), limit)
            budget = min(need, spare - _GAP)
            if budget >= min(minimum, need):
                extra.append(budget)
                spare -= budget + _GAP
            else:
                extra.append(0)
        used_extra = sum(size + _GAP for size in extra if size)
        session_col = max(0, width - used_extra)
        return prefix, session_col, tuple(extra)

    def _relabel(self) -> None:
        width = max(0, self.list.rect.width - self.list.MARKER_WIDTH)
        prefix, session_col, extra = self._columns(width)
        self._label_width = session_col
        session_head = _align("SESSION", "SESSION", session_col)
        extra_heads = "".join(
            " " * _GAP + _align(name, name, size) for name, size in zip(_EXTRA, extra, strict=True) if size
        )
        self._header = session_head + extra_heads

        last_child = {row.tree_parent_id: row.session.session_id for row in self._rows if row.depth}
        ancestors: list[bool] = []
        items: list[ListItem] = []
        for row in self._rows:
            session = row.session
            sid = session.session_id
            fields = self._fields[sid]
            del ancestors[max(0, row.depth - 1) :]
            branch = ""
            if row.depth:
                more = last_child[row.tree_parent_id] != sid
                branch = _connectors(ancestors, more, prefix)
                ancestors.append(more)
            fold = (
                ("\u25b8" if sid in self.collapsed and not self.query else "\u25be") if row.has_children else "\u00b7"
            )
            glyph = state_glyph(fields.state)
            lead = f"{branch} {fold} {glyph} " if branch else f"{fold} {glyph} "
            suffix = " *" if row.current else ""
            title_budget = max(0, session_col - display_width(lead) - display_width(suffix))
            title_text = truncate(fields.title, title_budget) if title_budget else ""
            label = truncate(lead + title_text + suffix, session_col)

            cells: list[tuple[str, str]] = []
            for idx, (name, size) in enumerate(zip(_EXTRA, extra, strict=True)):
                if not size:
                    continue
                if name == "MODEL":
                    combined = fields.model_with_effort
                    raw = combined if display_width(combined) <= size else fields.model
                else:
                    raw = fields.extra_value(idx)
                cells.append((name, _align(name, raw or EMPTY_VALUE, size)))

            def parts(
                theme: Theme,
                cells: tuple[tuple[str, str], ...] = tuple(cells),
                fields: _Fields = fields,
            ) -> tuple[Part, ...]:
                rendered: list[Part] = []
                for idx, (name, piece) in enumerate(cells):
                    gap = " " * _GAP if idx else ""
                    if name == "STATE":
                        rendered.append((gap + piece, state_colour(theme, fields.state)))
                    elif name == "CTX":
                        rendered.append((gap + piece, context_colour(theme, fields.ctx_pct)))
                    elif name == "MODEL":
                        model, sep, effort = piece.partition(" \u00b7 ")
                        if sep:
                            rendered.append((gap + model, theme.text))
                            rendered.append((sep + effort, theme.subtle))
                        else:
                            colour = theme.muted if piece.strip() == EMPTY_VALUE else theme.text
                            rendered.append((gap + piece, colour))
                    elif name == "ID":
                        rendered.append((gap + piece, theme.muted))
                    else:
                        colour = theme.muted if piece.strip() == EMPTY_VALUE else theme.subtle
                        rendered.append((gap + piece, colour))
                return tuple(rendered)

            items.append(
                ListItem(
                    row,
                    label,
                    (" " * _GAP).join(piece for _, piece in cells),
                    parts=parts,
                    current=row.current,
                )
            )
        index, top = self.list.selected, self.list.top
        self.list.set_items(items)
        self.list.select(index, notify=False)
        self.list.top = top

    def layout(self, rect: Rect) -> None:
        resized = self.rect.width != rect.width
        super().layout(rect)
        room = max(0, rect.width - 4)
        self._notice = wrap_words(_literal(self.tree.broker_error), room) if room and self.tree.broker_error else []
        self._show_rule = rect.height >= 7
        limit = max(0, rect.height - (7 if self._show_rule else 6))
        self._notice_clipped = len(self._notice) > limit
        if self._notice_clipped:
            self._notice = self._notice[:limit]
            if limit:
                self._notice[-1] = truncate(self._notice[-1] + "\u2026", room)
        # Rows: 0 blank, 1 tabs, 2 subheader/search, [notice...], header, [rule], list..., footer.
        top = (5 if self._show_rule else 4) + len(self._notice)
        self.list.layout(Rect(rect.x + 2, rect.y + top, room, max(0, rect.height - top - 1)))
        if resized:
            self._relabel()

    def _status_spans(self, theme: Theme) -> tuple[Span, ...]:
        rows = self.tree.all if self.include_history else self.tree.active
        total = len(rows)
        fill = theme.surface_alt
        muted = Style(foreground=theme.muted, background=fill)
        if not total:
            return (Span("No indexed sessions" if self.include_history else "No active sessions", muted),)
        working = sum(1 for row in rows if self._fields[row.session.session_id].state == "working")
        folded = self._folded
        spans: list[Span] = []
        if working:
            spans.append(
                Span(f"{state_glyph('working')} ", Style(foreground=theme.accent_bright, background=fill, bold=True))
            )
            spans.append(Span(f"{working} working", Style(foreground=theme.text, background=fill, bold=True)))
            spans.append(Span(f" {SEPARATOR} ", muted))
        spans.append(
            Span(f"{total} {'session' if total == 1 else 'sessions'}", Style(foreground=theme.subtle, background=fill))
        )
        if folded:
            spans.append(Span(f" {SEPARATOR} {folded} folded", muted))
        return tuple(spans)

    def _footer_candidates(self) -> list[list[KeyHint]]:
        if self.searching:
            return [
                [("type", "filter"), ("Enter", "keep"), ("Esc", "clear")],
                [("Enter", "keep"), ("Esc", "clear")],
            ]
        esc = ("Esc", "clear" if self.query else "back")
        broker: list[KeyHint] = [("b", "broker")] if self._notice_clipped else []
        details: list[KeyHint] = [("i", "details")] if self._rows else []
        common: list[KeyHint] = [("/", "search"), ("Tab", "tabs"), esc]
        if details:
            return [
                [
                    *broker,
                    *details,
                    ("\u2191\u2193", "move"),
                    ("\u2190\u2192/Enter", "fold"),
                    ("Shift+\u2190/\u2192", "subtree"),
                    *common,
                ],
                [*broker, *details, ("\u2190\u2192", "fold"), *common],
                [*broker, *details, ("Tab", "tabs"), esc],
                [*broker, ("i", ""), ("Tab", ""), ("Esc", "")],
            ]
        return [[*broker, *common], [*broker, ("Tab", "tabs"), esc]]

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        rect = self.rect
        surface = Style(background=theme.surface_alt)
        canvas.fill(rect.x, rect.y, rect.width, rect.height, surface)
        x, room = rect.x + 2, self.list.rect.width
        if rect.height > 2:
            tabs = (
                TabItem("Active", len(self.tree.active)),
                TabItem("All", len(self.tree.all)),
            )
            draw_tab_bar(
                canvas,
                theme,
                x,
                rect.y + 1,
                room,
                title="Session tree",
                short_title="Tree",
                tabs=tabs,
                active=1 if self.include_history else 0,
                right_spans=self._status_spans(theme),
            )
        if rect.height > 3:
            if self.searching or self.query:
                notice = Style(foreground=theme.accent_bright, background=theme.surface_alt, bold=True)
                quiet = Style(foreground=theme.muted, background=theme.surface_alt)
                total = len(self.tree.all if self.include_history else self.tree.active)
                count = f"  {len(self._rows)} of {total}"
                keep_count = room - display_width(count) >= 8
                cursor = "\u258f" if self.searching else ""
                typed = tail_text(self.query + cursor, room - 2 - (display_width(count) if keep_count else 0))
                prompt = f"/ {typed}"
                used = canvas.draw_text(x, rect.y + 2, prompt, notice, max_width=room)
                if keep_count:
                    canvas.draw_text(x + used, rect.y + 2, count, quiet, max_width=room - used)
            elif self.tree.broker_error:
                warning = Style(foreground=theme.warning, background=theme.surface_alt, bold=True)
                canvas.draw_text(x, rect.y + 2, truncate("Local records only", room), warning, max_width=room)
            else:
                secondary = Style(foreground=theme.muted, background=theme.surface_alt)
                legend = (
                    f"* current {SEPARATOR} {state_glyph('working')} working {SEPARATOR} "
                    f"{state_glyph('idle')} idle {SEPARATOR} {state_glyph('offline')} offline {SEPARATOR} ? unknown"
                )
                canvas.draw_text(x, rect.y + 2, truncate(legend, room), secondary, max_width=room)
            if self.tree.broker_error and self._notice:
                warning = Style(foreground=theme.warning, background=theme.surface_alt, bold=True)
                for line, notice_line in enumerate(self._notice, 3):
                    canvas.draw_text(x, rect.y + line, notice_line, warning, max_width=room)
        if self.list.rect.height:
            header_y = self.list.rect.y - (2 if self._show_rule else 1)
            rule_y = self.list.rect.y - 1
            if self._rows:
                canvas.draw_text(
                    x + self.list.MARKER_WIDTH,
                    header_y,
                    self._header,
                    Style(foreground=theme.subtle, background=theme.surface_alt, bold=True),
                    max_width=max(0, room - self.list.MARKER_WIDTH),
                )
                if self._show_rule:
                    draw_rule(canvas, theme, x, rule_y, room)
                self.list.render_rows(canvas, self.list.items, column=self._label_width)
            elif self.query:
                if self._show_rule:
                    draw_rule(canvas, theme, x, rule_y, room)
                canvas.draw_text(
                    x + 2,
                    self.list.rect.y,
                    truncate(f"nothing matches \u201c{self.query}\u201d", max(0, room - 2)),
                    Style(foreground=theme.muted, background=theme.surface_alt),
                )
            else:
                canvas.draw_text(
                    x,
                    self.list.rect.y,
                    truncate("No indexed sessions" if self.include_history else "No active sessions", room),
                    Style(foreground=theme.muted, background=theme.surface_alt),
                )
        draw_key_footer(canvas, theme, x, rect.bottom - 1, room, self._footer_candidates())

    def _toggle_view(self, cursor: str | None) -> None:
        self._views[self.include_history] = cursor, self._top_id()
        self.include_history = not self.include_history
        view_cursor, view_top = self._views.get(self.include_history, (None, None))
        self._rebuild(view_cursor, fallback=cursor, top=view_top)

    def _fold_subtree(self, sid: str, *, collapse: bool) -> None:
        index = self._all_index[sid]
        depth = self.tree.all[index].depth
        update = self.collapsed.add if collapse else self.collapsed.discard
        for i in range(index, len(self.tree.all)):
            row = self.tree.all[i]
            if i > index and row.depth <= depth:
                break
            if row.has_children:
                update(row.session.session_id)
        self._rebuild(sid, top=self._top_id())

    def _set_query(self, query: str) -> None:
        selection = self.list.current
        cursor = (
            selection.value.session.session_id
            if selection is not None and isinstance(selection.value, TreeRow)
            else None
        )
        self.query = query
        self._rebuild(cursor)

    def capture_event(self, event: object, host: Host) -> bool:
        if isinstance(event, PasteEvent) and self.searching:
            text = _literal(event.text)
            if text:
                self._set_query(self.query + text)
            return True
        if isinstance(event, KeyEvent):
            key = key_id(event)
        elif isinstance(event, TextEvent) and not (event.alt or event.control or event.meta):
            key = event.text
        else:
            return super().capture_event(event, host)
        if self.searching:
            if key == "escape":
                self.searching = False
                self._set_query("")
                return True
            if key == "enter":
                self.searching = False
                self.invalidate()
                return True
            if key == "backspace":
                self._set_query(self.query[:-1])
                return True
            if key == "space":
                self._set_query(self.query + " ")
                return True
            if isinstance(event, TextEvent) and event.text and event.text.isprintable():
                self._set_query(self.query + event.text)
                return True
            if isinstance(event, KeyEvent) and not (event.control or event.alt or event.meta) and len(key) == 1:
                self._set_query(self.query + key)
                return True
            if key in ("up", "down", "page_up", "page_down", "home", "end"):
                return super().capture_event(event, host)
            return True
        if key == "escape" and self.query:
            self._set_query("")
            return True
        if key == "/":
            self.searching = True
            self.invalidate()
            return True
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
                sections = _detail_sections(row, local_only=bool(self.tree.broker_error))
                self.app.push_screen(Screen(DetailPage(sections, title="Session tree \u00b7 Row details"), modal=True))
                return True
            if key in ("shift_left", "shift_right") and not self.query:
                self._fold_subtree(sid, collapse=key == "shift_left")
                return True
            if key in ("left", "right", "enter") and not self.query:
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

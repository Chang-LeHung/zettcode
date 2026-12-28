"""The terminal's browser for a session tree snapshot."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from zettcode.broker.text import clean_text, clean_title, folder_name, tail_id
from zettcode.presenters.usage_charts import compact
from zettcode.sdk.harnesses import external_harness_title
from zettcode.sdk.session_tree import SessionTree, TreeRow, TreeSort
from zettcode.tui import SEPARATOR, KeyEvent, MouseAction, MouseEvent, PasteEvent, Rect, Screen, Span, TextEvent, Theme
from zettcode.tui.core.host import Host
from zettcode.tui.core.keymap import key_id
from zettcode.tui.render import Canvas, Style, blend, display_width, truncate, wrap_words
from zettcode.tui.widgets import ListItem, ListPage, ListView
from zettcode.tui.widgets.list import Part, draw_parts
from zettcode.wire import HARNESS_ZETTCODE

from .chrome import (
    EMPTY_VALUE,
    DetailPage,
    DetailSection,
    KeyHint,
    TabHitbox,
    TabItem,
    cache_colour,
    context_colour,
    draw_key_footer,
    draw_rule,
    draw_tab_bar,
    state_colour,
    state_glyph,
    tail_text,
)
from .document_page import DocumentPage

_EXTRA = ("STATE", "UPDATED", "HARNESS", "MODEL", "CTX", "WORKSPACE", "ID")
_RIGHT_EXTRA = frozenset({"UPDATED", "CTX", "ID"})
_GAP = ListView.COLUMN_GAP
_SORT_CYCLE: tuple[TreeSort, ...] = ("recent", "oldest", "title")
_SORT_LABELS: dict[TreeSort, str] = {
    "recent": "\u2193 Recent",
    "oldest": "\u2191 Oldest",
    "title": "A\u2013Z Title",
}
_SCROLLBAR_COLS = 2


def _literal(text: str) -> str:
    return clean_text(text).replace("\n", " ").replace("\t", " ")


def _align(name: str, text: str, width: int) -> str:
    text = truncate(text, width)
    pad = " " * max(0, width - display_width(text))
    return pad + text if name in _RIGHT_EXTRA else text + pad


def _harness_label(harness: str | None, *, compact_name: bool = True) -> str:
    if not harness:
        return EMPTY_VALUE
    if harness == HARNESS_ZETTCODE:
        return "ZettCode"
    label = clean_title(external_harness_title(harness) or harness, 80) or EMPTY_VALUE
    if compact_name and " (" in label and label.endswith(")"):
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


def _format_relative(updated_at: float | None, *, now: float) -> tuple[str, float | None]:
    if updated_at is None or not math.isfinite(updated_at):
        return "", None
    age = max(0.0, now - updated_at)
    seconds = int(age)
    if seconds < 60:
        return "just now", age
    if seconds < 3600:
        return f"{seconds // 60}m ago", age
    if seconds < 86_400:
        return f"{seconds // 3600}h ago", age
    days = seconds // 86_400
    if days < 30:
        return f"{days}d ago", age
    months = days // 30
    if months < 12:
        return f"{months}mo ago", age
    return f"{days // 365}y ago", age


def _format_activity_detail(updated_at: float | None, *, now: float) -> str | None:
    if updated_at is None or not math.isfinite(updated_at):
        return None
    rel, _ = _format_relative(updated_at, now=now)
    try:
        stamp = datetime.fromtimestamp(updated_at).astimezone().strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return rel or None
    return f"{stamp} ({rel})" if rel else stamp


def _age_colour(theme: Theme, age_seconds: float | None) -> str:
    if age_seconds is None:
        return theme.muted
    if age_seconds < 3600:
        return theme.accent
    if age_seconds < 86_400:
        return theme.text
    if age_seconds < 86_400 * 7:
        return theme.subtle
    return theme.muted


def _descendant_counts(rows: tuple[TreeRow, ...]) -> dict[str, int]:
    """Iteratively count descendants for each row in ``rows``."""
    counts = {row.session.session_id: 0 for row in rows}
    for row in reversed(rows):
        parent = row.tree_parent_id
        if parent is not None and parent in counts:
            counts[parent] += 1 + counts[row.session.session_id]
    return counts


@dataclass(frozen=True, slots=True)
class _Fields:
    title: str
    raw_label: str
    state: str
    updated_text: str
    age_seconds: float | None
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
            return self.updated_text
        if index == 2:
            return self.harness
        if index == 3:
            return self.model_with_effort
        if index == 4:
            return self.ctx_text
        if index == 5:
            return self.workspace
        return self.short_id

    def extra_width(self, index: int) -> int:
        return display_width(self.extra_value(index))


def _fields(row: TreeRow, local_only: bool, *, now: float) -> _Fields:
    session = row.session
    raw_label = clean_title(session.title or session.name, 200)
    title = " \u00b7 ".join(part for part in (row.issue, raw_label) if part) or EMPTY_VALUE
    state = _state(row, local_only)
    updated_text, age_seconds = _format_relative(session.updated_at, now=now)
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
    return _Fields(
        title,
        raw_label,
        state,
        updated_text,
        age_seconds,
        harness,
        model,
        effort,
        ctx_text,
        ctx_pct,
        workspace,
        short_id,
        blob,
    )


def _clip_styled_segments(segments: list[tuple[str, str]], limit: int) -> list[tuple[str, str]]:
    """Truncate styled ``(text, role)`` pieces to ``limit`` cells while keeping exact joined text."""
    if limit <= 0:
        return []
    full = "".join(text for text, _ in segments)
    if display_width(full) <= limit:
        return segments
    target = truncate(full, limit)
    out: list[tuple[str, str]] = []
    pos = 0
    total = len(target)
    has_ellipsis = target.endswith("\u2026")
    keep_len = total - 1 if has_ellipsis else total
    for text, role in segments:
        if pos >= keep_len:
            break
        take = text[: keep_len - pos]
        if take:
            out.append((take, role))
            pos += len(take)
    if has_ellipsis:
        role = out[-1][1] if out else (segments[0][1] if segments else "title")
        out.append(("\u2026", role))
    return out


def _detail_sections(
    row: TreeRow,
    *,
    local_only: bool,
    now: float,
    descendants: int = 0,
) -> tuple[DetailSection, ...]:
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
            ("Last activity", _format_activity_detail(session.updated_at, now=now)),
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
            ("Descendants", str(descendants) if descendants else None),
            ("Lineage note", row.issue),
        )
        if value
    ]
    model_fields: list[tuple[str, str]] = [
        (label, value)
        for label, value in (
            ("Harness", _harness_label(session.harness, compact_name=False) if session.harness else None),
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
    """Keep expansion, search, sorting, and cursor identity independent of which session is current."""

    opaque = True

    def __init__(
        self,
        tree: SessionTree,
        *,
        on_cancel: Callable[[], None],
        now: float | None = None,
    ) -> None:
        self.tree = tree
        self.include_history = False
        self.sort_order: TreeSort = "recent"
        self.collapsed: set[str] = set()
        self.query = ""
        self.searching = False
        self._now = time.time() if now is None else now
        self._views: dict[bool, tuple[str | None, str | None]] = {}
        self._rows: tuple[TreeRow, ...] = ()
        self._all_index = {row.session.session_id: i for i, row in enumerate(tree.all)}
        self._descendants = {
            True: _descendant_counts(tree.all),
            False: _descendant_counts(tree.active),
        }
        self._max_depth = max((row.depth for row in tree.all), default=0)
        self._fields = {
            row.session.session_id: _fields(row, bool(tree.broker_error), now=self._now) for row in tree.all
        }
        self._row_session_body = {
            history: tuple(
                (
                    row.session.session_id,
                    row.depth,
                    4 + display_width(self._fields[row.session.session_id].title) + (2 if row.current else 0),
                    (
                        display_width(f" (+{self._descendants[history].get(row.session.session_id, 0)})")
                        if row.has_children and self._descendants[history].get(row.session.session_id, 0) > 0
                        else 0
                    ),
                )
                for row in rows
            )
            for history, rows in ((True, tree.all), (False, tree.active))
        }
        self._extra = {
            history: tuple(
                max((self._fields[row.session.session_id].extra_width(i) for row in rows), default=0)
                for i in range(len(_EXTRA))
            )
            for history, rows in ((True, tree.all), (False, tree.active))
        }
        self._header_cells: tuple[tuple[str, str], ...] = ()
        self._label_width = 0
        self._fold_columns: tuple[int, ...] = ()
        self._notice: list[str] = []
        self._notice_clipped = False
        self._show_rule = True
        self._show_inspector = False
        self._show_scrollbar = False
        self._folded = 0
        self._tab_hitboxes: list[TabHitbox] = []
        self._sort_hitbox: tuple[int, int] | None = None
        self._load_tasks: tuple[object, ...] = ()
        self._closed = False
        super().__init__((), title="Session tree", on_cancel=on_cancel)
        self._rebuild()

    def set_tree(self, tree: SessionTree) -> None:
        """Swap in a freshly read ``SessionTree`` while preserving filters, sort, selection, and scroll."""
        if self._closed:
            return
        selection = self.list.current
        selected = (
            selection.value.session.session_id
            if selection is not None and isinstance(selection.value, TreeRow)
            else None
        )
        top = self._top_id()
        self.tree = tree
        self._now = time.time()
        self._all_index = {row.session.session_id: i for i, row in enumerate(tree.all)}
        self._descendants = {
            True: _descendant_counts(tree.all),
            False: _descendant_counts(tree.active),
        }
        self._max_depth = max((row.depth for row in tree.all), default=0)
        self._fields = {
            row.session.session_id: _fields(row, bool(tree.broker_error), now=self._now) for row in tree.all
        }
        self._row_session_body = {
            history: tuple(
                (
                    row.session.session_id,
                    row.depth,
                    4 + display_width(self._fields[row.session.session_id].title) + (2 if row.current else 0),
                    (
                        display_width(f" (+{self._descendants[history].get(row.session.session_id, 0)})")
                        if row.has_children and self._descendants[history].get(row.session.session_id, 0) > 0
                        else 0
                    ),
                )
                for row in rows
            )
            for history, rows in ((True, tree.all), (False, tree.active))
        }
        self._extra = {
            history: tuple(
                max((self._fields[row.session.session_id].extra_width(i) for row in rows), default=0)
                for i in range(len(_EXTRA))
            )
            for history, rows in ((True, tree.all), (False, tree.active))
        }
        self._rebuild(selected, top=top)
        if self.app is not None:
            self.app.invalidate()

    def attach_loader(self, *tasks: object) -> None:
        """Bind background loader tasks so closing the page cancels all of them."""
        self._load_tasks = tuple(task for task in tasks if task is not None)

    def on_unmount(self) -> None:
        self._closed = True
        tasks, self._load_tasks = self._load_tasks, ()
        for task in tasks:
            cancel = getattr(task, "cancel", None)
            if callable(cancel):
                cancel()
        super().on_unmount()

    def _top_id(self) -> str | None:
        return self._rows[self.list.top].session.session_id if self._rows else None

    def _filtered_rows(self) -> tuple[TreeRow, ...]:
        words = self.query.lower().split()
        # Expand collapsed branches while a filter is active so hidden descendants remain searchable.
        raw = tuple(
            self.tree.rows(
                include_history=self.include_history,
                collapsed=() if words else self.collapsed,
                order=self.sort_order,
            )
        )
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
        if self.query.strip():
            visible_unfiltered = tuple(
                self.tree.rows(include_history=self.include_history, collapsed=self.collapsed, order="recent")
            )
            self._folded = total - len(visible_unfiltered)
            self._rows = self._filtered_rows()
        else:
            self._rows = tuple(
                self.tree.rows(include_history=self.include_history, collapsed=self.collapsed, order=self.sort_order)
            )
            self._folded = total - len(self._rows)
        if not self.rect.empty:
            self._layout_list(self.rect)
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

    def _session_natural_width(self, prefix: int) -> int:
        """Return the display width needed to show every row's hierarchy, glyphs, and title without truncation."""
        rows = self._row_session_body[self.include_history]
        if not rows:
            return len("SESSION")
        widest = len("SESSION")
        collapsed = self.collapsed
        filtering = bool(self.query)
        for sid, depth, body_w, badge_w in rows:
            branch_w = (min(2 * depth, prefix) + 1) if depth else 0
            total = branch_w + body_w + (badge_w if not filtering and sid in collapsed else 0)
            if total > widest:
                widest = total
        return widest

    def _columns(self, width: int) -> tuple[int, int, tuple[int, ...]]:
        """Allocate hierarchy-first SESSION column, progressively add telemetry, and expand capped columns into surplus."""
        full_prefix = 2 * self._max_depth
        prefix = min(max(2 if width >= 6 else 0, width - 8), full_prefix, 14, max(3, width - 24))
        session_natural = self._session_natural_width(prefix)
        # Specs: (heading, min_width, base_limit, expanded_limit)
        specs = (
            ("STATE", 5, 10, 18),
            ("UPDATED", 7, 9, 10),
            ("HARNESS", 7, 13, 24),
            ("MODEL", 10, 22, 42),
            ("CTX", 4, 5, 5),
            ("WORKSPACE", 9, 18, 36),
            ("ID", 6, 6, 6),
        )
        # Keep the SESSION column generous so hierarchy + title reads naturally without starving on medium screens.
        base_min_session = max(24, prefix + 20)
        if width >= 92:
            base_min_session = max(base_min_session, min(session_natural, width * 30 // 100))
        min_session = min(width, base_min_session)
        spare = max(0, width - min_session)
        extra: list[int] = []
        for idx, (heading, minimum, limit, _) in enumerate(specs):
            wanted = self._extra[self.include_history][idx]
            if not wanted:
                extra.append(0)
                continue
            need = min(max(wanted, len(heading), minimum), limit)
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
                need = min(max(bare, fitting, len(heading), minimum), limit)
            budget = min(need, spare - _GAP)
            if budget >= minimum:
                extra.append(budget)
                spare -= budget + _GAP
            else:
                extra.append(0)
        used_extra = sum(size + _GAP for size in extra if size)
        session_col = max(0, width - used_extra)

        # On wide terminals where SESSION already has generous width (capped so one outlier
        # title cannot starve telemetry columns across the whole screen), give surplus width
        # to admitted columns that were capped below their natural content width.
        session_claim = min(session_natural, max(44, width * 38 // 100))
        surplus = max(0, session_col - max(min_session, session_claim))
        if surplus > 0:
            for idx in (3, 5, 2, 0, 1):  # MODEL, WORKSPACE, HARNESS, STATE, UPDATED
                if surplus <= 0:
                    break
                if extra[idx] <= 0:
                    continue
                wanted = self._extra[self.include_history][idx]
                expanded_limit = specs[idx][3]
                target = min(max(wanted, extra[idx]), expanded_limit)
                grow = min(surplus, max(0, target - extra[idx]))
                if grow > 0:
                    extra[idx] += grow
                    session_col -= grow
                    surplus -= grow

        return prefix, session_col, tuple(extra)

    def _relabel(self) -> None:
        width = max(0, self.list.rect.width - self.list.MARKER_WIDTH)
        prefix, session_col, extra = self._columns(width)
        self._label_width = session_col
        header_cells: list[tuple[str, str]] = [("SESSION", _align("SESSION", "SESSION", session_col))]
        for name, size in zip(_EXTRA, extra, strict=True):
            if size:
                header_cells.append((name, _align(name, name, size)))
        self._header_cells = tuple(header_cells)

        last_child = {row.tree_parent_id: row.session.session_id for row in self._rows if row.depth}
        descendants = self._descendants[self.include_history]
        ancestors: list[bool] = []
        items: list[ListItem] = []
        fold_columns: list[int] = []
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
            is_collapsed = row.has_children and sid in self.collapsed and not self.query
            fold = ("\u25b8" if is_collapsed else "\u25be") if row.has_children else "\u00b7"
            fold_role = "fold_closed" if is_collapsed else ("fold_open" if row.has_children else "fold_leaf")
            glyph = state_glyph(fields.state)

            lead_segments: list[tuple[str, str]] = []
            fold_col = self.list.MARKER_WIDTH
            if branch:
                lead_segments.append((branch, "branch"))
                lead_segments.append((" ", "plain"))
                fold_col += display_width(branch) + 1
            lead_segments.append((fold, fold_role))
            lead_segments.append((" ", "plain"))
            lead_segments.append((glyph, "glyph"))
            lead_segments.append((" ", "plain"))
            fold_columns.append(fold_col)

            lead_text = "".join(text for text, _ in lead_segments)
            suffix = " *" if row.current else ""
            hidden_count = descendants.get(sid, 0) if is_collapsed else 0
            badge = f" (+{hidden_count})" if hidden_count > 0 else ""

            lead_w = display_width(lead_text)
            suffix_w = display_width(suffix)
            badge_w = display_width(badge)
            if badge and session_col - lead_w - suffix_w - badge_w < 8:
                badge = ""
                badge_w = 0
            title_budget = max(0, session_col - lead_w - suffix_w - badge_w)

            title_segments: list[tuple[str, str]] = []
            if title_budget > 0:
                title_role = "title_current" if row.current else ("title_active" if session.active else "title_offline")
                raw_title_segments: list[tuple[str, str]] = []
                if row.issue and fields.raw_label:
                    raw_title_segments.append((row.issue, "issue"))
                    raw_title_segments.append((" \u00b7 ", "sep"))
                    raw_title_segments.append((fields.raw_label, title_role))
                elif row.issue:
                    raw_title_segments.append((row.issue, "issue"))
                elif fields.raw_label:
                    raw_title_segments.append((fields.raw_label, title_role))
                else:
                    raw_title_segments.append((EMPTY_VALUE, "muted"))
                title_segments = _clip_styled_segments(raw_title_segments, title_budget)

            full_segments = [*lead_segments, *title_segments]
            if suffix:
                full_segments.append((suffix, "current"))
            if badge:
                full_segments.append((badge, "badge"))
            clipped_segments = tuple(_clip_styled_segments(full_segments, session_col))
            label = "".join(text for text, _ in clipped_segments)

            def label_parts(
                theme: Theme,
                segments: tuple[tuple[str, str], ...] = clipped_segments,
                state_name: str = fields.state,
            ) -> tuple[Part, ...]:
                offline_title = blend(theme.subtle, theme.text, 0.55)
                out: list[Part] = []
                for text, role in segments:
                    if role == "branch":
                        colour: str | None = theme.subtle
                    elif role == "fold_closed":
                        colour = theme.accent
                    elif role == "fold_open":
                        colour = theme.subtle
                    elif role == "fold_leaf":
                        colour = theme.subtle
                    elif role == "glyph":
                        colour = state_colour(theme, state_name)
                    elif role == "issue":
                        colour = theme.warning
                    elif role == "sep":
                        colour = theme.muted
                    elif role == "title_current":
                        colour = theme.accent_bright
                    elif role == "title_active":
                        colour = None
                    elif role == "title_offline":
                        colour = offline_title
                    elif role == "current":
                        colour = theme.accent_bright
                    elif role == "badge":
                        colour = theme.accent
                    elif role == "muted":
                        colour = theme.muted
                    else:
                        colour = None
                    out.append((text, colour))
                return tuple(out)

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
                    elif name == "UPDATED":
                        colour = theme.muted if piece.strip() == EMPTY_VALUE else _age_colour(theme, fields.age_seconds)
                        rendered.append((gap + piece, colour))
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
                    label_parts=label_parts,
                )
            )
        self._fold_columns = tuple(fold_columns)
        index, top = self.list.selected, self.list.top
        self.list.set_items(items)
        self.list.select(index, notify=False)
        self.list.top = top

    def _layout_list(self, rect: Rect) -> None:
        room = max(0, rect.width - 4)
        self._notice = wrap_words(_literal(self.tree.broker_error), room) if room and self.tree.broker_error else []
        self._show_rule = rect.height >= 7
        limit = max(0, rect.height - (7 if self._show_rule else 6))
        self._notice_clipped = len(self._notice) > limit
        if self._notice_clipped:
            self._notice = self._notice[:limit]
            if limit:
                self._notice[-1] = truncate(self._notice[-1] + "\u2026", room)
        # Rows: 0 blank, 1 tabs, 2 subheader/search, [notice...], header, [rule], list..., [inspector...], footer.
        top = (5 if self._show_rule else 4) + len(self._notice)
        self._show_inspector = rect.height >= 14 and room >= 44 and not self.tree.broker_error and bool(self._rows)
        bottom_reserved = 3 if self._show_inspector else 1
        list_height = max(0, rect.height - top - bottom_reserved)
        self._show_scrollbar = list_height > 0 and len(self._rows) > list_height and room > _SCROLLBAR_COLS + 16
        list_width = max(0, room - (_SCROLLBAR_COLS if self._show_scrollbar else 0))
        self.list.layout(Rect(rect.x + 2, rect.y + top, list_width, list_height))

    def layout(self, rect: Rect) -> None:
        previous_width = self.list.rect.width
        previous_scrollbar = self._show_scrollbar
        self._tab_hitboxes.clear()
        self._sort_hitbox = None
        super().layout(rect)
        self._layout_list(rect)
        if self.list.rect.width != previous_width or self._show_scrollbar != previous_scrollbar:
            self._relabel()

    def _status_spans(self, theme: Theme, *, budget: int | None = None) -> tuple[Span, ...]:
        rows = self.tree.all if self.include_history else self.tree.active
        total = len(rows)
        fill = theme.surface_alt
        muted = Style(foreground=theme.muted, background=fill)
        if not total:
            full = (Span("No indexed sessions" if self.include_history else "No active sessions", muted),)
            if budget is None or sum(display_width(s.text) for s in full) <= budget:
                return full
            return (Span("0", muted),) if budget >= 1 else ()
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
        if budget is None or sum(display_width(s.text) for s in spans) <= budget:
            return tuple(spans)
        compact_spans: list[Span] = []
        if working:
            compact_spans.append(
                Span(f"{state_glyph('working')} ", Style(foreground=theme.accent_bright, background=fill, bold=True))
            )
            compact_spans.append(Span(str(working), Style(foreground=theme.text, background=fill, bold=True)))
            compact_spans.append(Span(f" {SEPARATOR} ", muted))
        compact_spans.append(Span(str(total), Style(foreground=theme.subtle, background=fill)))
        if sum(display_width(s.text) for s in compact_spans) <= budget:
            return tuple(compact_spans)
        return (Span(str(total), Style(foreground=theme.subtle, background=fill)),) if budget >= len(str(total)) else ()

    def _footer_candidates(self) -> list[list[KeyHint]]:
        if self.searching:
            return [
                [("type", "filter"), ("Enter", "keep"), ("Esc", "clear")],
                [("Enter", "keep"), ("Esc", "clear")],
            ]
        esc = ("Esc", "clear" if self.query else "back")
        broker: list[KeyHint] = [("b", "broker")] if self._notice_clipped else []
        details: list[KeyHint] = [("i", "details")] if self._rows else []
        sort_hint: list[KeyHint] = [("s", "sort")] if len(self._rows) > 1 else []
        common: list[KeyHint] = [("/", "search"), ("Tab", "tabs"), esc]
        if details:
            return [
                [
                    *broker,
                    *details,
                    ("\u2191\u2193/wheel", "move"),
                    ("\u2190\u2192/Enter", "fold"),
                    ("Shift+\u2190/\u2192", "subtree"),
                    *sort_hint,
                    *common,
                ],
                [*broker, *details, ("\u2190\u2192", "fold"), *sort_hint, *common],
                [*broker, *details, ("Tab", "tabs"), esc],
                [*broker, ("i", ""), ("Tab", ""), ("Esc", "")],
            ]
        return [[*broker, *common], [*broker, ("Tab", "tabs"), esc]]

    def _draw_sort_right(self, canvas: Canvas, theme: Theme, x: int, y: int, room: int, *, min_left: int) -> int:
        """Draw right-aligned position + sort pill when space allows; return columns reserved on the right."""
        fill = theme.surface_alt
        muted = Style(foreground=theme.muted, background=fill)
        sep = Style(foreground=theme.muted, background=fill)
        sort_label = _SORT_LABELS[self.sort_order]
        pos_text = ""
        if self._rows and self.list.rect.height and len(self._rows) > self.list.rect.height:
            pos_text = f"{self.list.selected + 1}/{len(self._rows)}"
        right_spans: list[Span] = []
        if pos_text:
            right_spans.append(Span(pos_text, muted))
            right_spans.append(Span(f" {SEPARATOR} ", sep))
        right_spans.append(Span(sort_label, Style(foreground=theme.subtle, background=fill)))
        right_width = sum(display_width(span.text) for span in right_spans)
        if room < right_width + min_left + 2:
            return 0
        right_x = x + room - right_width
        canvas.draw_spans(right_x, y, tuple(right_spans), max_width=right_width)
        sort_w = display_width(sort_label)
        self._sort_hitbox = (x + room - sort_w, x + room)
        return right_width + 2

    def _draw_legend_and_sort(self, canvas: Canvas, theme: Theme, x: int, y: int, room: int) -> None:
        self._sort_hitbox = None
        fill = theme.surface_alt
        muted = Style(foreground=theme.muted, background=fill)
        sep_text = f" {SEPARATOR} "
        sep_w = display_width(sep_text)
        sep = Span(sep_text, Style(foreground=theme.muted, background=fill))

        items: tuple[tuple[Span, Span], ...] = (
            (Span("*", Style(foreground=theme.accent_bright, background=fill, bold=True)), Span(" current", muted)),
            (
                Span(state_glyph("working"), Style(foreground=state_colour(theme, "working"), background=fill)),
                Span(" working", muted),
            ),
            (
                Span(state_glyph("idle"), Style(foreground=state_colour(theme, "idle"), background=fill)),
                Span(" idle", muted),
            ),
            (
                Span(state_glyph("offline"), Style(foreground=state_colour(theme, "offline"), background=fill)),
                Span(" offline", muted),
            ),
            (
                Span("?", Style(foreground=state_colour(theme, "unknown"), background=fill)),
                Span(" unknown", muted),
            ),
        )
        reserved = self._draw_sort_right(canvas, theme, x, y, room, min_left=10)
        available = max(0, room - reserved)
        fitted: list[Span] = []
        used = 0
        for item in items:
            item_w = sum(display_width(span.text) for span in item)
            extra_w = (sep_w if fitted else 0) + item_w
            if used + extra_w > available:
                break
            if fitted:
                fitted.append(sep)
            fitted.extend(item)
            used += extra_w
        if fitted:
            canvas.draw_spans(x, y, tuple(fitted), max_width=available)

    def _draw_header(self, canvas: Canvas, theme: Theme, x: int, y: int, width: int) -> None:
        if not self._header_cells or width <= 0:
            return
        fill = theme.surface_alt
        accent_head = blend(theme.subtle, theme.accent, 0.35)
        parts: list[Part] = []
        for idx, (name, text) in enumerate(self._header_cells):
            gap = " " * _GAP if idx else ""
            if name == "SESSION":
                colour: str | None = theme.text
            elif name in ("STATE", "UPDATED"):
                colour = accent_head
            else:
                colour = theme.subtle
            parts.append((gap + text, colour))
        draw_parts(
            canvas,
            x,
            y,
            parts,
            Style(foreground=theme.subtle, background=fill, bold=True),
            max_width=width,
        )

    def _draw_scrollbar(self, canvas: Canvas, theme: Theme) -> None:
        if not self._show_scrollbar:
            return
        height = self.list.rect.height
        total = len(self._rows)
        if height <= 0 or total <= height:
            return
        bar_x = self.list.rect.right + 1
        bar_y = self.list.rect.y
        fill = theme.surface_alt
        track = Style(foreground=theme.muted, background=fill)
        thumb = Style(foreground=theme.accent, background=fill)
        thumb_h = max(1, round(height * height / total))
        max_top = max(1, total - height)
        thumb_y = min(height - thumb_h, round((height - thumb_h) * (self.list.top / max_top)))
        for row in range(height):
            in_thumb = thumb_y <= row < thumb_y + thumb_h
            canvas.draw_text(bar_x, bar_y + row, "\u2503" if in_thumb else "\u2502", thumb if in_thumb else track)

    def _draw_inspector(self, canvas: Canvas, theme: Theme, x: int, y: int, room: int) -> None:
        selection = self.list.current
        if selection is None or not isinstance(selection.value, TreeRow) or room <= 0:
            return
        row = selection.value
        session = row.session
        telemetry = session.telemetry
        fields = self._fields[session.session_id]
        fill = theme.surface_alt
        muted = Style(foreground=theme.muted, background=fill)
        subtle = Style(foreground=theme.subtle, background=fill)
        sep_text = f" {SEPARATOR} "
        sep_w = display_width(sep_text)
        sep = Span(sep_text, Style(foreground=theme.muted, background=fill))

        meta_items: list[tuple[str, Style, bool]] = []
        if fields.harness != EMPTY_VALUE:
            meta_items.append((fields.harness, subtle, False))
        if fields.model_with_effort:
            meta_items.append((fields.model_with_effort, Style(foreground=theme.text, background=fill), False))
        if telemetry.context_tokens is not None and telemetry.context_window and telemetry.context_window > 0:
            pct = 100.0 * telemetry.context_tokens / telemetry.context_window
            ctx_label = f"ctx {pct:.0f}% ({compact(telemetry.context_tokens)}/{compact(telemetry.context_window)})"
            meta_items.append((ctx_label, Style(foreground=context_colour(theme, pct), background=fill), False))
        if (cache := telemetry.session_cache) is not None and (rate := cache.rate) is not None:
            meta_items.append(
                (f"cache {rate:.0%}", Style(foreground=cache_colour(theme, rate), background=fill), False)
            )
        if fields.updated_text:
            meta_items.append(
                (fields.updated_text, Style(foreground=_age_colour(theme, fields.age_seconds), background=fill), False)
            )
        ws_text = clean_title(session.workspace, max(60, room)) if session.workspace else ""
        if ws_text:
            meta_items.append((ws_text, muted, True))
        if fields.short_id:
            meta_items.append((fields.short_id, muted, False))
        meta_full = sum(sep_w + display_width(text) for text, _, _ in meta_items)
        title_budget = max(12, min(room - 4, max(room // 3, room - 2 - meta_full)))
        head_title = truncate(fields.title, title_budget)
        spans: list[Span] = [
            Span(
                state_glyph(fields.state),
                Style(foreground=state_colour(theme, fields.state), background=fill, bold=True),
            ),
            Span(" ", muted),
            Span(head_title, Style(foreground=theme.text, background=fill, bold=True)),
        ]
        used = sum(display_width(span.text) for span in spans)

        def add(text: str, style: Style, *, tail_clip: bool = False) -> bool:
            nonlocal used
            if not text:
                return False
            remaining = room - used - sep_w
            if remaining <= 0:
                return False
            width = display_width(text)
            if width <= remaining:
                spans.extend((sep, Span(text, style)))
                used += sep_w + width
                return True
            if tail_clip and remaining >= 8:
                clipped = tail_text(text, remaining)
                spans.extend((sep, Span(clipped, style)))
                used += sep_w + display_width(clipped)
                return True
            return False

        if fields.harness != EMPTY_VALUE:
            add(fields.harness, subtle)
        if fields.model_with_effort:
            model_style = Style(foreground=theme.text, background=fill)
            if not add(fields.model_with_effort, model_style) and fields.model:
                add(fields.model, model_style)
        if telemetry.context_tokens is not None and telemetry.context_window and telemetry.context_window > 0:
            pct = 100.0 * telemetry.context_tokens / telemetry.context_window
            ctx_style = Style(foreground=context_colour(theme, pct), background=fill)
            ctx_label = f"ctx {pct:.0f}% ({compact(telemetry.context_tokens)}/{compact(telemetry.context_window)})"
            if not add(ctx_label, ctx_style):
                add(f"ctx {pct:.0f}%", ctx_style)
        if (cache := telemetry.session_cache) is not None and (rate := cache.rate) is not None:
            add(f"cache {rate:.0%}", Style(foreground=cache_colour(theme, rate), background=fill))
        if fields.updated_text:
            add(fields.updated_text, Style(foreground=_age_colour(theme, fields.age_seconds), background=fill))
        if ws_text:
            add(ws_text, muted, tail_clip=True)
        add(fields.short_id, muted)
        canvas.draw_spans(x, y, tuple(spans), max_width=room)

    def render(self, canvas: Canvas) -> None:
        self._tab_hitboxes.clear()
        self._sort_hitbox = None
        if self.rect.empty:
            return
        theme = self.theme
        rect = self.rect
        surface = Style(background=theme.surface_alt)
        canvas.fill(rect.x, rect.y, rect.width, rect.height, surface)
        x = rect.x + 2
        room = max(0, rect.width - 4)
        if rect.height > 2:
            tabs = (
                TabItem("Active", len(self.tree.active)),
                TabItem("All", len(self.tree.all)),
            )
            tab_left_w = (
                display_width("Session tree")
                + 2
                + sum(display_width(f" {tab.label} {tab.count} ") for tab in tabs)
                + max(0, len(tabs) - 1)
            )
            status_budget = max(0, room - tab_left_w - 2)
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
                right_spans=self._status_spans(theme, budget=status_budget),
                hitboxes=self._tab_hitboxes,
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
                label = "Local records only"
                reserved = self._draw_sort_right(canvas, theme, x, rect.y + 2, room, min_left=display_width(label))
                canvas.draw_text(x, rect.y + 2, truncate(label, max(0, room - reserved)), warning, max_width=room)
            else:
                self._draw_legend_and_sort(canvas, theme, x, rect.y + 2, room)
            if self.tree.broker_error and self._notice:
                warning = Style(foreground=theme.warning, background=theme.surface_alt, bold=True)
                for line, notice_line in enumerate(self._notice, 3):
                    canvas.draw_text(x, rect.y + line, notice_line, warning, max_width=room)
        if self.list.rect.height:
            header_y = self.list.rect.y - (2 if self._show_rule else 1)
            rule_y = self.list.rect.y - 1
            if self._rows:
                self._draw_header(
                    canvas,
                    theme,
                    x + self.list.MARKER_WIDTH,
                    header_y,
                    max(0, self.list.rect.width - self.list.MARKER_WIDTH),
                )
                if self._show_rule:
                    draw_rule(canvas, theme, x, rule_y, room)
                self.list.render_rows(canvas, self.list.items, column=self._label_width)
                self._draw_scrollbar(canvas, theme)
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
        if self._show_inspector:
            draw_rule(canvas, theme, x, rect.bottom - 3, room)
            self._draw_inspector(canvas, theme, x, rect.bottom - 2, room)
        draw_key_footer(canvas, theme, x, rect.bottom - 1, room, self._footer_candidates())

    def _toggle_view(self, cursor: str | None) -> None:
        self._views[self.include_history] = cursor, self._top_id()
        self.include_history = not self.include_history
        view_cursor, view_top = self._views.get(self.include_history, (None, None))
        self._rebuild(view_cursor, fallback=cursor, top=view_top)

    def _cycle_sort(self) -> None:
        selection = self.list.current
        cursor = (
            selection.value.session.session_id
            if selection is not None and isinstance(selection.value, TreeRow)
            else None
        )
        next_index = (_SORT_CYCLE.index(self.sort_order) + 1) % len(_SORT_CYCLE)
        self.sort_order = _SORT_CYCLE[next_index]
        self._rebuild(cursor)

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

    def _toggle_fold(self, row: TreeRow) -> None:
        sid = row.session.session_id
        if not row.has_children or self.query:
            return
        if sid in self.collapsed:
            self.collapsed.remove(sid)
        else:
            self.collapsed.add(sid)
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

    def _handle_mouse(self, event: MouseEvent, host: Host) -> bool:
        if not self.rect.contains(event.x, event.y):
            return False
        if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            if self.list.rect.height > 0:
                delta = -3 if event.action is MouseAction.SCROLL_UP else 3
                self.list.scroll_by(delta)
                self.invalidate()
            return True
        if event.action is MouseAction.DOWN and event.button == 0:
            if event.y == self.rect.y + 1:
                for start_x, end_x, tab_index in self._tab_hitboxes:
                    if start_x <= event.x < end_x:
                        want_history = tab_index == 1
                        if want_history != self.include_history:
                            selection = self.list.current
                            cursor = (
                                selection.value.session.session_id
                                if selection is not None and isinstance(selection.value, TreeRow)
                                else None
                            )
                            self._toggle_view(cursor)
                        return True
            if event.y == self.rect.y + 2 and not self.searching and not self.query and self._sort_hitbox is not None:
                start_x, end_x = self._sort_hitbox
                if start_x <= event.x < end_x:
                    self._cycle_sort()
                    return True
            if self.list.rect.contains(event.x, event.y) and self._rows:
                idx = self.list.top + (event.y - self.list.rect.y)
                if 0 <= idx < len(self._rows):
                    row = self._rows[idx]
                    rel_x = event.x - self.list.rect.x
                    fold_col = self._fold_columns[idx] if idx < len(self._fold_columns) else -1
                    hit_fold = fold_col >= 0 and fold_col - 1 <= rel_x <= fold_col + 1
                    was_selected = idx == self.list.selected
                    self.list.select(idx)
                    host.focus(self.list)
                    if row.has_children and not self.query and (hit_fold or was_selected):
                        self._toggle_fold(row)
                    else:
                        self.invalidate()
                    return True
            return True
        return False

    def capture_event(self, event: object, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event, host)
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
        if key == "s":
            self._cycle_sort()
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
                sections = _detail_sections(
                    row,
                    local_only=bool(self.tree.broker_error),
                    now=self._now,
                    descendants=self._descendants[self.include_history].get(sid, 0),
                )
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

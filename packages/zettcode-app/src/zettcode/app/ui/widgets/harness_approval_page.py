"""Review one external harness escalation without involving native permissions."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from unicodedata import category

from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
from zettcode.plugin_api.panels import pressed
from zettcode.tui import (
    Anchor,
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    ListItem,
    ListPage,
    MouseAction,
    MouseEvent,
    Overlay,
    OverlaySlot,
    Rect,
    Screen,
    Span,
    walk,
)
from zettcode.tui.core.geometry import Constraints, Size
from zettcode.tui.render import Style, display_width, wrap_columns

_DENY = ListItem(ApprovalDecision.DENY, "Deny")
_ONCE = ListItem(ApprovalDecision.ALLOW_ONCE, "Allow once")
_FULL = ListItem(ApprovalDecision.FULL, "Full access…", danger=True)
_CONFIRM = ListItem(ApprovalDecision.FULL, "Confirm Full access", danger=True)

#: Rows the panel spends on everything but its scope and its choices: the blank
#: row and the title above the scope, the row under it that says where in the
#: scope the reader is, and the footer.
CHROME_ROWS = 4
#: The rows the shell keeps above the conversation — the header and the rule under
#: it. The panel leaves them uncovered too, but they are not conversation, so it
#: has to pay for them before it counts the rows the reader may keep watching.
SHELL_ROWS = 2
#: Rows of the conversation left in view above the panel, at most: the review is
#: read over the transcript it interrupted, never on a page of its own.
KEEP_ROWS = 8
#: The least conversation a panel leaves, unless the terminal cannot spare it.
KEEP_ROWS_MIN = 3


class _Panel(Overlay):
    """A bottom panel that still answers Ctrl-C for the page inside it.

    The shell interrupts whatever screen is on top, and once the page is
    anchored that is this overlay: without the forward, ``Ctrl-C`` would close
    the layer and leave an escalation neither approved nor denied.
    """

    def interrupt(self) -> bool:
        """Stop what the anchored page is doing, as the page on its own would."""
        return any(slot.widget.interrupt() for slot in self.slots)


def painted_over(screens: Iterable[Screen], screen: Screen, rect: Rect) -> bool:
    """Return whether something above ``screen`` paints over ``rect``.

    What the answer protects is the last thing the panel says: the rows the
    decision is taken on. An interactive layer above it owns the screen outright;
    a paint-only one — the toast — lets keys fall through to what it covers, and
    then counts only where its leaves actually paint, which is why a notice that
    stands above the panel leaves the panel answerable.

    Args:
        screens: The screen stack, oldest first.
        screen: The layer this page is drawn in.
        rect: The page's rectangle.
    """
    layers = list(screens)
    if screen not in layers:
        return True
    for layer in layers[layers.index(screen) + 1 :]:
        if layer.interactive:
            return True
        leaves = (widget for widget in walk(layer.widget) if not widget.children and not widget.rect.empty)
        if any(not leaf.rect.intersection(rect).empty for leaf in leaves):
            return True
    return False


def _literal(text: str) -> str:
    # Show hidden characters and field boundaries rather than letting vendor text draw its own rows.
    return "".join(
        ascii(char)[1:-1] if char == "\\" or category(char).startswith(("C", "M", "Z")) and char != " " else char
        for char in text
    )


_AGY_REQUEST = "AGY permission request: "
_AGY_CONTEXT = ["Effective cwd: not provided by AGY", "Effective sandbox disposition: not provided by AGY"]
_AGY_MESSAGE_TOOL = re.compile(r"mcp_zettcode-[a-f0-9]{16}_send_message")
_FIELD_LABELS = (
    "Action: ",
    "Details: ",
    "Directory: ",
    "Reason: ",
    "Recipient: ",
    "Group: ",
    "Message: ",
    "Mode: ",
    "Source: ",
    "Session: ",
    "Effective cwd: ",
    "Effective sandbox disposition: ",
)
_FULL_WARNINGS = (
    "Full access for this and all future actions on this connection.",
    "No sandbox or further approvals. Never carried on resume.",
)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("Duplicate AGY request keys")
    return result


def _agy_message_scope(request: ApprovalRequest) -> list[str] | None:
    """Lay out AGY's broker send scope while preserving every distinct argument."""
    lines = request.details.split("\n")
    if len(lines) != 3 or lines[:2] != _AGY_CONTEXT or not lines[2].startswith(_AGY_REQUEST):
        return None
    try:
        payload = json.loads(lines[2][len(_AGY_REQUEST) :], object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return None
    call = payload.get("toolCall") if isinstance(payload, dict) else None
    if not isinstance(call, dict):
        return None
    name, args = call.get("name"), call.get("args")
    if not isinstance(name, str) or not _AGY_MESSAGE_TOOL.fullmatch(name) or not isinstance(args, dict):
        return None
    # Foreground carries the action itself. Daemon Inbox choices prefix the current or legacy AGY title.
    if request.action not in (name, f"AGY: {name}", f"Antigravity CLI (Auto): {name}"):
        return None

    def literal(value: object) -> str:
        # JSON keeps newlines, bidi/control characters and backslashes visible as data.
        return json.dumps(value, ensure_ascii=True, sort_keys=True)

    if literal(args) != literal(call.get("rawInput")):
        return None  # Do not fold disagreeing scopes into one.
    destination = "group" if isinstance(args.get("group"), str) and not args.get("to") else "to"
    label = "Group" if destination == "group" else "Recipient"
    if not isinstance(args.get(destination), str) or not isinstance(args.get("message"), str):
        return None
    fields = [f"{label}: {literal(args[destination])}", f"Message: {literal(args['message'])}"]
    # Keep unfamiliar or conflicting arguments visible; never reinterpret or authorize the request.
    for key, value in args.items():
        if key not in (destination, "message"):
            fields.append(f"Mode: {literal(value)}" if key == "mode" else f"Argument {literal(key)}: {literal(value)}")
    envelope = dict(payload)
    envelope["toolCall"] = {key: value for key, value in call.items() if key not in {"args", "rawInput"}}
    fields.extend(lines[:2])
    fields.append("AGY request metadata (arguments shown above):")
    fields.extend(f"{literal(key)}: {literal(value)}" for key, value in envelope.items())
    return fields


class HarnessApprovalPage(ListPage):
    """A deny-first picker over the conversation. Every scope row must be painted before approving.

    Shape, anchored to the bottom edge the way the question panel is::

        the conversation, still readable   <- whatever the panel does not cover

        AGY · Approve escalation?
        Action: edit one file
        ...                                <- the scope, wrapped to the panel
        1–6/24 · PgUp/PgDn · Read all to allow
          \u25b8 Deny
            Allow once
        \u2191/\u2193 choose · Enter select · Esc deny

    The page asks for the rows its scope takes and gives back the ones the shell
    and the conversation above it keep (:meth:`measure`): the header and the rule
    are not the panel's to cover, and at least three rows of the transcript stay
    visible whenever the terminal can spare them, so a long scope scrolls inside
    a compact panel instead of covering the screen it interrupts. Nothing about
    the gate depends on that size: a row is reviewed only once it was painted,
    ``PgUp``/``PgDn`` cannot run ahead of the painted part, and a rewrap or the
    Full confirmation starts the review again.

    A narrow panel shortens its footer and its status row to the smallest form
    that still names the keys and the gate, and puts ``Approve escalation?`` ahead
    of a clipped vendor label, so the half that says a decision is being asked for
    survives the cut.

    ``occluded`` is the shell's answer to "is anything painting over this panel":
    a toast is paint-only, so its frame can cover the choice rows while the keys
    still arrive here, and a covered panel takes no positive answer until it is
    back on top. Deny needs no such wait.
    """

    def __init__(
        self,
        harness: str,
        request: ApprovalRequest,
        capability: ApprovalCapability,
        *,
        on_answer: Callable[[ApprovalDecision], None],
        deny_on_unmount: bool = True,
        source_fields: tuple[str, ...] = (),
        on_back: Callable[[], None] | None = None,
        formatted_details: bool = False,
        occluded: Callable[[], bool] | None = None,
    ) -> None:
        self.on_answer = on_answer
        self._occluded = occluded
        self._on_cancel = on_back if on_back is not None else self._deny
        self._escape_hint = "Esc back" if on_back is not None else "Esc deny"
        self._deny_on_unmount = deny_on_unmount
        self.vendor = _literal(harness)
        self.title_review = f"{self.vendor} · Approve escalation?"
        self.fields = [_literal(field) for field in source_fields]
        scope = _agy_message_scope(request)
        lines = request.details.split("\n")
        if scope is not None:
            self.fields[:0] = ["Action: Send a ZettCode message", *scope[:2]]
            self.fields.extend(scope[2:])
        elif formatted_details and all(not line or (line.isascii() and line.isprintable()) for line in lines):
            self.fields.append(f"Action: {_literal(request.action)}")
            # Broker scope already contains its own quoting. Preserve it verbatim only when every row is safe.
            self.fields.extend(["Details:", *lines])
        else:
            self.fields.append(f"Action: {_literal(request.action)}")
            self.fields.append(f"Details: {_literal(request.details)}")
        if request.work_dir is not None:
            self.fields.append(f"Directory: {_literal(request.work_dir)}")
        if request.reason is not None:
            self.fields.append(f"Reason: {_literal(request.reason)}")
        self.confirming = False
        self.expired = False
        self.ready = False
        self._painted_choices = False
        self.rows: list[str] = []
        # Per-wrapped-row styling metadata: (is_full_warning, field_label_prefix_len).
        # Computed before wrapping so wrapped warning lines keep warning style and wrapped
        # untrusted values can never masquerade as trusted field labels.
        self._row_meta: list[tuple[bool, int]] = []
        self._offset = 0
        self._visible = 0
        self._reviewed = 0
        self._width = 0
        choices = [_DENY, _ONCE]
        if capability is ApprovalCapability.FULL:
            choices.append(_FULL)
        super().__init__(
            choices,
            title=self.title_review,
            footer=f"↑/↓ choose · Enter select · {self._escape_hint}",
            on_select=self._select,
            on_cancel=self._on_cancel,
        )

    def _deny(self) -> None:
        self.on_answer(ApprovalDecision.DENY)

    def _select(self, item: ListItem) -> None:
        # Enter that opened this panel may arrive in the same input burst as another Enter.
        if not self._painted_choices:
            return
        if item is _DENY:
            self._deny()
        elif not self.ready or self._covered():
            # A paint-only layer — a toast — can sit over the choice rows while
            # the keys still arrive here, so a positive answer waits until the row
            # it would confirm is on screen again. Deny needs no such wait.
            return
        elif not self.confirming and item is _ONCE:
            self.on_answer(ApprovalDecision.ALLOW_ONCE)
        elif not self.confirming and item is _FULL and _FULL in self.list.items:
            self.confirming = True
            self._reset_review()  # The separate confirmation must also be shown in full.
            self.list.set_items([_DENY, _CONFIRM])
            if self.app is not None:
                self.app.request_layout()

    def _covered(self) -> bool:
        """Return whether something is painting over this panel right now."""
        return self._occluded is not None and self._occluded()

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, KeyEvent) and event.key in ("page_up", "page_down"):
            if self._visible:
                if event.key == "page_down":
                    # A burst of keys must not skip any rows that have not yet been painted.
                    self._offset = min(self._offset + self._visible, self._reviewed, len(self.rows) - self._visible)
                else:
                    self._offset = max(0, self._offset - self._visible)
                host.invalidate()
            return True
        if isinstance(event, MouseEvent) and event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            if self._visible:
                if event.action is MouseAction.SCROLL_DOWN:
                    self._offset = min(self._offset + 3, self._reviewed, len(self.rows) - self._visible)
                else:
                    self._offset = max(0, self._offset - 3)
                host.invalidate()
            return True
        if self.confirming and pressed(event) == "F":
            if self.ready and self.list.current is _CONFIRM and not event.meta and not self._covered():
                self.on_answer(ApprovalDecision.FULL)
            return True
        return super().capture_event(event, host)

    def interrupt(self) -> bool:
        self._on_cancel()
        return True

    def on_unmount(self) -> None:
        if self._deny_on_unmount:
            self._deny()

    def expire(self) -> None:
        """Withdraw the choices and details when the live request is no longer available."""
        self.ready = False
        self.expired = True
        self.fields.clear()
        self.list.set_items([])
        if self.app is not None:
            self.app.request_layout()

    def panel(self) -> Overlay:
        """Anchor to the bottom edge, leaving the conversation above it in view."""
        return _Panel([OverlaySlot(self, Anchor(horizontal="stretch", vertical="end"))])

    def _reset_review(self) -> None:
        self.ready = False
        self._offset = self._reviewed = self._width = 0

    def _scope_rows_with_meta(self, width: int) -> tuple[list[str], list[tuple[bool, int]]]:
        """Return wrapped scope rows and per-row styling metadata."""
        room = max(1, width - 4)
        rows: list[str] = []
        meta: list[tuple[bool, int]] = []
        if self.confirming:
            for line in _FULL_WARNINGS:
                for wrapped in wrap_columns(line, room):
                    rows.append(wrapped)
                    meta.append((True, 0))
        for line in self.fields:
            prefix_len = next((len(prefix) for prefix in _FIELD_LABELS if line.startswith(prefix)), 0)
            for index, wrapped in enumerate(wrap_columns(line, room)):
                rows.append(wrapped)
                meta.append((False, min(prefix_len, len(wrapped)) if index == 0 else 0))
        return rows, meta

    def _scope_rows(self, width: int) -> list[str]:
        """Return the scope wrapped to a panel ``width`` columns wide."""
        rows, _ = self._scope_rows_with_meta(width)
        return rows

    def _footer_rows(self, *, scrolling: bool) -> tuple[str, ...]:
        """Return footer candidates from richest to narrowest, always keeping the key actions."""
        if self.expired:
            return ("Esc back to inbox", "Esc back", "Esc")
        if self.confirming:
            return (
                f"Select Full, then press Shift-F · {self._escape_hint}",
                f"Select Full · Shift-F · {self._escape_hint}",
                f"Full · Shift-F · {self._escape_hint}",
                "Full · Shift-F · Esc",
            )
        paging = "PgUp/PgDn · " if scrolling else ""
        short_paging = "Pg · " if scrolling else ""
        return (
            f"↑/↓ choose · Enter select · {self._escape_hint}",
            f"↑↓ Enter · {paging}{self._escape_hint}",
            f"↑↓ Enter · {short_paging}Esc",
        )

    def _status_row(self, start: int, end: int, room: int) -> str:
        """Return the row that says where in the scope the reader is and what is left.

        A narrow panel keeps the gate and then the paging keys, in that order:
        ``Read all to allow`` is the one fact that must not be the part that got
        cut, and the keys are also on the footer.
        """
        rows = f"{start}–{end}/{len(self.rows)}"
        left = self._reviewed < len(self.rows)
        for status in (
            f"{rows} · PgUp/PgDn" + (" · Read all to allow" if left else ""),
            f"{rows} · PgUp/PgDn" + (" · Read all" if left else ""),
            f"{rows}" + (" · Read all" if left else ""),
        ):
            if display_width(status) <= room:
                return status
        return rows

    def _title(self, room: int) -> str:
        """Return the heading, with the fixed part first when the vendor label does not fit.

        A narrow panel puts ``Approve escalation?`` ahead of a clipped vendor
        label: that half is what says a decision is being asked for, so it is the
        half that has to survive the cut.
        """
        if self.expired:
            return "Approval no longer pending"
        if self.confirming:
            return "Confirm Full access?"
        if display_width(self.title_review) <= room:
            return self.title_review
        return f"Approve escalation? · {self.vendor}"

    def measure(self, constraints: Constraints) -> Size:
        """Ask for the rows the scope takes, less the ones the shell and the conversation keep.

        The panel grows with the scope up to the room left above it, so a long
        review scrolls inside a compact panel rather than covering the screen it
        interrupts. Above it stay the shell's header and rule, and then as much of
        the conversation as the terminal can spare — never so much that the panel
        cannot show a single scope row.
        """
        width = constraints.max_width or 80
        items = len(self.list.items)
        height = CHROME_ROWS + items + len(self._scope_rows(width))
        if (available := constraints.max_height) is not None:
            keep = SHELL_ROWS + min(KEEP_ROWS, max(KEEP_ROWS_MIN, available // 4))
            keep = min(keep, max(SHELL_ROWS, available - (CHROME_ROWS + items + 1)))
            height = min(height, available - keep)
        return constraints.constrain(Size(width, height))

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self.ready = False
        self._painted_choices = False
        self._visible = 0
        self.list.layout(Rect(rect.x, rect.y, 0, 0))
        room = max(0, rect.width - 4)
        available = rect.height - CHROME_ROWS - len(self.list.items)
        if self.list.items and room != self._width:
            self._reset_review()
            self._width = room
            self.rows, self._row_meta = self._scope_rows_with_meta(rect.width)
        scrolling = bool(self.list.items) and 1 <= available < len(self.rows)
        candidates = self._footer_rows(scrolling=scrolling)
        self.title = self._title(room)
        self.footer = next((item for item in candidates if display_width(item) <= room), candidates[-1])
        if not self.list.items:
            return
        if available < 1 or room < display_width(self.footer):
            self._reset_review()
            return
        self._visible = min(available, len(self.rows))
        self._offset = min(self._offset, len(self.rows) - self._visible)
        self.list.layout(Rect(rect.x + 2, rect.y + 3 + self._visible, room, len(self.list.items)))

    def _scope_spans(self, row: str, meta: tuple[bool, int], *, background: str) -> tuple[Span, ...]:
        """Style one wrapped scope row while keeping every character verbatim."""
        is_warning, prefix_len = meta
        if is_warning:
            return (Span(row, Style(foreground=self.theme.warning, background=background, bold=True)),)
        if prefix_len > 0:
            return (
                Span(row[:prefix_len], Style(foreground=self.theme.accent, background=background)),
                Span(row[prefix_len:], Style(foreground=self.theme.text, background=background)),
            )
        return (Span(row, Style(foreground=self.theme.text, background=background)),)

    def render(self, canvas: Canvas) -> None:
        super().render(canvas)
        room = max(0, self.rect.width - 4)
        background = self.theme.surface_alt
        style = Style(foreground=self.theme.text, background=background)
        x, y = self.rect.x + 2, self.rect.y + 2
        end = self._offset + self._visible
        if self._visible:
            for index, row in enumerate(self.rows[self._offset : end]):
                row_index = self._offset + index
                meta = self._row_meta[row_index] if row_index < len(self._row_meta) else (False, 0)
                canvas.draw_spans(x, y + index, self._scope_spans(row, meta, background=background), max_width=room)
            # Rows painted under something else were not shown to anyone, so they
            # are not reviewed: a scope a toast covers stays unread, whatever the
            # window did while it was there.
            covered = self._covered()
            if not covered and self._offset <= self._reviewed:
                self._reviewed = max(self._reviewed, end)
            if self._visible < len(self.rows):
                unread = self._reviewed < len(self.rows)
                status_style = Style(
                    foreground=self.theme.warning if unread else self.theme.muted,
                    background=background,
                    bold=unread,
                )
                canvas.draw_text(
                    x, y + self._visible, self._status_row(self._offset + 1, end, room), status_style, max_width=room
                )
            self._painted_choices = True
            self.ready = not covered and self._reviewed == len(self.rows)
        elif self.list.items and y < self.rect.bottom - 1:
            canvas.draw_text(x, y, f"Resize to review · {self._escape_hint}", style, max_width=room)

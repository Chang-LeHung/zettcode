"""Review one external harness escalation without involving native permissions."""

from __future__ import annotations

from collections.abc import Callable
from unicodedata import category

from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
from zettcode.plugin_api.panels import pressed
from zettcode.tui import AnyEvent, Canvas, Host, KeyEvent, ListItem, ListPage, Rect
from zettcode.tui.render import Style, display_width, wrap_columns

_DENY = ListItem(ApprovalDecision.DENY, "Deny")
_ONCE = ListItem(ApprovalDecision.ALLOW_ONCE, "Allow once")
_FULL = ListItem(ApprovalDecision.FULL, "Full access…", danger=True)
_CONFIRM = ListItem(ApprovalDecision.FULL, "Confirm Full access", danger=True)


def _literal(text: str) -> str:
    # Show hidden characters and field boundaries rather than letting vendor text draw its own rows.
    return "".join(
        ascii(char)[1:-1] if char == "\\" or category(char).startswith(("C", "M", "Z")) and char != " " else char
        for char in text
    )


class HarnessApprovalPage(ListPage):
    """A deny-first picker. Every scope row must be painted before approving."""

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
    ) -> None:
        self.on_answer = on_answer
        self._on_cancel = on_back if on_back is not None else self._deny
        self._escape_hint = "Esc back" if on_back is not None else "Esc deny"
        self._deny_on_unmount = deny_on_unmount
        self.title_review = f"{_literal(harness)} · Approve escalation?"
        self.fields = [_literal(field) for field in source_fields]
        self.fields.append(f"Action: {_literal(request.action)}")
        lines = request.details.split("\n")
        if formatted_details and all(not line or (line.isascii() and line.isprintable()) for line in lines):
            # Broker scope already contains its own quoting. Preserve it verbatim only when every row is safe.
            self.fields.extend(["Details:", *lines])
        else:
            self.fields.append(f"Details: {_literal(request.details)}")
        if request.work_dir is not None:
            self.fields.append(f"Directory: {_literal(request.work_dir)}")
        if request.reason is not None:
            self.fields.append(f"Reason: {_literal(request.reason)}")
        self.confirming = False
        self.ready = False
        self._painted_choices = False
        self.rows: list[str] = []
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
        elif not self.ready:
            return
        elif not self.confirming and item is _ONCE:
            self.on_answer(ApprovalDecision.ALLOW_ONCE)
        elif not self.confirming and item is _FULL and _FULL in self.list.items:
            self.confirming = True
            self._reset_review()  # The separate confirmation must also be shown in full.
            self.title = "Confirm Full access?"
            self.list.set_items([_DENY, _CONFIRM])
            self.footer = "Select Full, then press Shift-F · Esc deny"
            if self.app is not None:
                self.app.request_layout()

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
        if self.confirming and pressed(event) == "F":
            if self.ready and self.list.current is _CONFIRM and not event.meta:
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
        self.title = "Approval no longer pending"
        self.fields.clear()
        self.footer = "Esc back to inbox"
        self.list.set_items([])
        if self.app is not None:
            self.app.request_layout()

    def _reset_review(self) -> None:
        self.ready = False
        self._offset = self._reviewed = self._width = 0

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self.ready = False
        self._painted_choices = False
        self._visible = 0
        self.list.layout(Rect(rect.x, rect.y, 0, 0))
        if not self.list.items:
            return
        room = rect.width - 4
        available = rect.height - 5 - len(self.list.items)
        if available < 1 or room < max(display_width(self.title), display_width(self.footer)):
            self._reset_review()
            return
        if room != self._width:
            self._reset_review()
            self._width = room
            warning = (
                [
                    "Full access for this and all future actions on this connection.",
                    "No sandbox or further approvals. Never carried on resume.",
                ]
                if self.confirming
                else []
            )
            self.rows = [row for line in (*warning, *self.fields) for row in wrap_columns(line, room)]
        self._visible = min(available, len(self.rows))
        self._offset = min(self._offset, len(self.rows) - self._visible)
        self.list.layout(Rect(rect.x + 2, rect.y + 3 + self._visible, room, len(self.list.items)))

    def render(self, canvas: Canvas) -> None:
        super().render(canvas)
        room = max(0, self.rect.width - 4)
        style = Style(foreground=self.theme.text, background=self.theme.surface_alt)
        x, y = self.rect.x + 2, self.rect.y + 2
        end = self._offset + self._visible
        if self._visible:
            for index, row in enumerate(self.rows[self._offset : end]):
                canvas.draw_text(x, y + index, row, style, max_width=room)
            if self._offset <= self._reviewed:
                self._reviewed = max(self._reviewed, end)
            if self._visible < len(self.rows):
                status = f"{self._offset + 1}–{end}/{len(self.rows)} · PgUp/PgDn"
                if self._reviewed < len(self.rows):
                    status += " · Read all to allow"
                canvas.draw_text(x, y + self._visible, status, style, max_width=room)
            self._painted_choices = True
            self.ready = self._reviewed == len(self.rows)
        elif self.list.items and y < self.rect.bottom - 1:
            canvas.draw_text(x, y, f"Resize to review · {self._escape_hint}", style, max_width=room)

"""Review one external harness escalation without involving native permissions."""

from __future__ import annotations

from collections.abc import Callable
from unicodedata import category

from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
from zettcode.plugin_api.panels import pressed
from zettcode.tui import AnyEvent, Canvas, Host, ListItem, ListPage, Rect
from zettcode.tui.render import Span, Style, display_width, wrap_spans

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
    """A deny-first picker. Positive choices require the entire scope to fit on screen."""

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
    ) -> None:
        self.on_answer = on_answer
        self._on_cancel = on_back if on_back is not None else self._deny
        self._escape_hint = "Esc back" if on_back is not None else "Esc deny"
        self._deny_on_unmount = deny_on_unmount
        self.title_review = f"{_literal(harness)} · Approve escalation?"
        self.fields = [_literal(field) for field in source_fields]
        self.fields.extend([f"Action: {_literal(request.action)}", f"Details: {_literal(request.details)}"])
        if request.work_dir is not None:
            self.fields.append(f"Directory: {_literal(request.work_dir)}")
        if request.reason is not None:
            self.fields.append(f"Reason: {_literal(request.reason)}")
        self.confirming = False
        self.ready = False
        self.rows: list[tuple[Span, ...]] = []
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
        if item is _DENY or not self.ready:
            self._deny()
        elif not self.confirming and item is _ONCE:
            self.on_answer(ApprovalDecision.ALLOW_ONCE)
        elif not self.confirming and item is _FULL and _FULL in self.list.items:
            self.confirming = True
            self.ready = False  # No confirmation until the second page has actually been drawn.
            self.title = "Confirm Full access?"
            self.list.set_items([_DENY, _CONFIRM])
            self.footer = "Select Full, then press Shift-F · Esc deny"
            if self.app is not None:
                self.app.request_layout()

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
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

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self.ready = False
        if not self.list.items:
            self.rows = []
            self.list.layout(Rect(rect.x, rect.y, 0, 0))
            return
        room = max(1, rect.width - 4)
        warning = (
            [
                "Full access for this and all future actions on this connection.",
                "No sandbox or further approvals. Never carried on resume.",
            ]
            if self.confirming
            else []
        )
        self.rows = [row for line in (*warning, *self.fields) for row in wrap_spans((Span(line),), room)]
        available = rect.height - 5 - len(self.list.items)
        if (
            len(self.rows) > available
            or room < max(display_width(self.title), display_width(self.footer))
            or any(sum(span.width for span in row) > room for row in self.rows)
        ):
            self.rows = [(Span(f"Resize to review · {self._escape_hint}"),)]
            self.list.layout(Rect(rect.x + 2, rect.y + 4, 0, 0))
        else:
            self.list.layout(Rect(rect.x + 2, rect.y + 3 + len(self.rows), room, len(self.list.items)))

    def render(self, canvas: Canvas) -> None:
        super().render(canvas)
        room = max(0, self.rect.width - 4)
        style = Style(foreground=self.theme.text, background=self.theme.surface_alt)
        for index, row in enumerate(self.rows, start=2):
            if self.rect.y + index < self.rect.bottom - 1:
                canvas.draw_text(
                    self.rect.x + 2, self.rect.y + index, "".join(s.text for s in row), style, max_width=room
                )
        self.ready = not self.list.rect.empty

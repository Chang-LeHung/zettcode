"""The bottom panel ``/keybinds`` opens: inspect and rebind terminal shortcuts interactively."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from zettcode.keybinds import (
    KEYBIND_DEFAULTS,
    KEYBIND_SPECS,
    KeybindSpec,
    format_keybind,
    format_keybind_keys,
    normalize_keybind,
)
from zettcode.tui import (
    ARROW_DOWN,
    ARROW_UP,
    ELLIPSIS,
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    Size,
    Span,
    Style,
    TextEvent,
    Widget,
    event_key,
    key_id,
)
from zettcode.tui.render import display_width, truncate
from zettcode.tui.widgets.chrome import KeyHint, draw_key_footer, draw_rule

CHROME = 7
LIST_TOP = 3
MIN_LIST = 4
LEFT_FOR_CONVERSATION = 8
KEY_COL_WIDTH = 36
LABEL_COL_WIDTH = 24

_IDLE_FOOTER: tuple[tuple[KeyHint, ...], ...] = (
    (
        (f"{ARROW_UP} {ARROW_DOWN}", "move"),
        ("Enter", "rebind"),
        ("r", "reset"),
        ("R", "reset all"),
        ("Esc", "close"),
    ),
    ((f"{ARROW_UP} {ARROW_DOWN}", "move"), ("Enter", "rebind"), ("r", "reset"), ("Esc", "close")),
    (("Enter", "rebind"), ("Esc", "close")),
)

_CAPTURE_FOOTER: tuple[tuple[KeyHint, ...], ...] = (
    (("Press key", "bind"), ("Backspace", "unbind"), ("Esc", "cancel")),
    (("Press key", "bind"), ("Esc", "cancel")),
)


def keybinds_rows(height: int) -> int:
    """Return panel height to request for ``KeybindsPage``."""
    groups = len({spec.group for spec in KEYBIND_SPECS})
    wanted = CHROME + len(KEYBIND_SPECS) + groups
    return max(CHROME + MIN_LIST, min(wanted, height - LEFT_FOR_CONVERSATION))


class KeybindsPage(Widget):
    """Interactive keybinding inspector and recorder opened by ``/keybinds``."""

    def __init__(
        self,
        current: Mapping[str, str],
        *,
        on_change: Callable[[str, str], None],
        on_reset_all: Callable[[], None],
        on_cancel: Callable[[], None],
        keys_for: Callable[[str], tuple[str, ...]] | None = None,
        default_keys_for: Callable[[str], tuple[str, ...]] | None = None,
        on_reset: Callable[[str], object] | None = None,
        chord_for: Callable[[str], str | None] | None = None,
    ) -> None:
        super().__init__()
        self._specs: tuple[KeybindSpec, ...] = KEYBIND_SPECS
        self._current: dict[str, str] = {spec.action: current.get(spec.action, spec.default) for spec in self._specs}
        self._on_change = on_change
        self._on_reset_all = on_reset_all
        self._on_cancel = on_cancel
        self._keys_for = keys_for
        self._default_keys_for = default_keys_for
        self._on_reset = on_reset
        self._chord_for = chord_for
        self._selected = 0
        self._scroll = 0
        self._capturing = False
        self._note = ""

    def _effective_keys(self, action: str) -> tuple[str, ...]:
        """Return the keys that actually trigger ``action``, including default aliases."""
        if self._keys_for is not None:
            return self._keys_for(action)
        value = self._current.get(action, "")
        return (value,) if value else ()

    def _default_keys(self, action: str) -> tuple[str, ...]:
        if self._default_keys_for is not None:
            return self._default_keys_for(action)
        default = KEYBIND_DEFAULTS.get(action, "")
        return (default,) if default else ()

    def _chord_label(self, action: str) -> str | None:
        """Return the chord shortcut for a default-empty action, if it has one."""
        if self._chord_for is None:
            return None
        return self._chord_for(action)

    def _display_keys(self, action: str) -> str:
        """Return direct keys, or the chord shortcut when the action only has a chord."""
        effective = self._effective_keys(action)
        if effective:
            return format_keybind_keys(effective)
        if not self._default_keys(action):
            chord = self._chord_label(action)
            if chord:
                return chord
        return format_keybind_keys(effective)

    @property
    def focusable(self) -> bool:
        return True

    @property
    def capturing(self) -> bool:
        """Whether the page is currently listening for the next keypress to bind."""
        return self._capturing

    def on_mount(self) -> None:
        if self.app is not None:
            self.app.focus(self)

    def interrupt(self) -> bool:
        """Cancel capture on Ctrl-C before closing the panel."""
        if self._capturing:
            self._capturing = False
            self._note = "Rebind cancelled."
            self.invalidate()
            return True
        return False

    def measure(self, constraints: Constraints) -> Size:
        width = constraints.max_width or 80
        height = constraints.max_height or 20
        return constraints.constrain(Size(width, height))

    def _rows(self) -> list[tuple[str, KeybindSpec | str]]:
        rows: list[tuple[str, KeybindSpec | str]] = []
        last_group = ""
        for spec in self._specs:
            if spec.group != last_group:
                rows.append(("header", spec.group))
                last_group = spec.group
            rows.append(("spec", spec))
        return rows

    def _selected_row_index(self, rows: list[tuple[str, KeybindSpec | str]]) -> int:
        target = self._specs[self._selected].action
        for idx, (kind, payload) in enumerate(rows):
            if kind == "spec" and isinstance(payload, KeybindSpec) and payload.action == target:
                return idx
        return 0

    def _ensure_visible(self, row_idx: int, list_height: int) -> None:
        if list_height <= 0:
            return
        if row_idx < self._scroll:
            self._scroll = row_idx
        elif row_idx >= self._scroll + list_height:
            self._scroll = row_idx - list_height + 1

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        x = self.rect.x
        y = self.rect.y
        width = self.rect.width
        height = self.rect.height
        canvas.fill(x, y, width, height, Style(background=theme.surface))

        custom_count = sum(1 for spec in self._specs if self._current.get(spec.action) != KEYBIND_DEFAULTS[spec.action])
        summary = f"{custom_count} customized" if custom_count else "all defaults"
        title_y = y + 1
        canvas.draw_spans(
            x + 2,
            title_y,
            (Span("Keybinds", Style(foreground=theme.text, background=theme.surface, bold=True)),),
            max_width=max(1, width - 4),
        )
        summary_w = display_width(summary)
        if width - 4 > summary_w + 10:
            canvas.draw_spans(
                x + width - 2 - summary_w,
                title_y,
                (Span(summary, Style(foreground=theme.muted, background=theme.surface)),),
                max_width=summary_w,
            )
        draw_rule(canvas, theme, x + 2, title_y + 1, max(0, width - 4), background=theme.surface)

        rows = self._rows()
        list_height = max(1, height - CHROME)
        sel_row = self._selected_row_index(rows)
        self._ensure_visible(sel_row, list_height)
        self._scroll = max(0, min(self._scroll, max(0, len(rows) - list_height)))

        for offset in range(list_height):
            idx = self._scroll + offset
            if idx >= len(rows):
                break
            kind, payload = rows[idx]
            ry = y + LIST_TOP + offset
            if kind == "header" and isinstance(payload, str):
                canvas.draw_spans(
                    x + 2,
                    ry,
                    (Span(payload, Style(foreground=theme.muted, background=theme.surface, bold=True)),),
                    max_width=max(1, width - 4),
                )
                continue
            if not isinstance(payload, KeybindSpec):
                continue
            is_sel = payload.action == self._specs[self._selected].action
            bg = theme.selection if is_sel else theme.surface
            if is_sel:
                canvas.fill(x + 1, ry, max(1, width - 2), 1, Style(background=bg))
            marker = "▸ " if is_sel else "  "
            is_custom = self._effective_keys(payload.action) != self._default_keys(payload.action)
            if is_sel and self._capturing:
                key_text = "press key…"
                key_fg = theme.warning
            else:
                key_text = self._display_keys(payload.action)
                key_fg = theme.accent if is_custom else theme.text
            label = truncate(payload.label, LABEL_COL_WIDTH - 1, ellipsis=ELLIPSIS).ljust(LABEL_COL_WIDTH)
            key_cell = truncate(key_text, KEY_COL_WIDTH - 1, ellipsis=ELLIPSIS).ljust(KEY_COL_WIDTH)
            spans: list[Span] = [
                Span(marker, Style(foreground=theme.accent if is_sel else theme.muted, background=bg, bold=is_sel)),
                Span(label, Style(foreground=theme.text, background=bg, bold=is_sel)),
                Span(key_cell, Style(foreground=key_fg, background=bg, bold=is_custom or (is_sel and self._capturing))),
            ]
            used_w = 2 + LABEL_COL_WIDTH + KEY_COL_WIDTH
            desc_budget = width - 4 - used_w
            if desc_budget >= 12:
                desc = truncate(payload.description, desc_budget, ellipsis=ELLIPSIS)
                spans.append(Span(desc, Style(foreground=theme.muted, background=bg)))
            canvas.draw_spans(x + 2, ry, tuple(spans), max_width=max(1, width - 4))

        spec = self._specs[self._selected]
        tip = "Tip: shortcuts need an English input method; switch to ABC/English if keys do not respond."
        canvas.draw_spans(
            x + 2,
            y + height - 4,
            (
                Span(
                    truncate(tip, max(1, width - 4), ellipsis=ELLIPSIS),
                    Style(foreground=theme.muted, background=theme.surface),
                ),
            ),
            max_width=max(1, width - 4),
        )
        note_y = y + height - 3
        if self._capturing:
            note = (
                f"Listening for '{spec.action}' — press a modifier combo (Ctrl/Option/Cmd/Shift+Tab/F-key), "
                "Backspace to unbind, Esc to cancel"
            )
            note_fg = theme.warning
        elif self._note:
            note = self._note
            note_fg = theme.accent
        else:
            default_keys = self._default_keys(spec.action)
            default_disp = format_keybind_keys(default_keys)
            if not default_keys:
                default_disp = self._chord_label(spec.action) or default_disp
            note = f"{spec.action} (default: {default_disp}) — {spec.description}"
            note_fg = theme.muted
        canvas.draw_spans(
            x + 2,
            note_y,
            (
                Span(
                    truncate(note, max(1, width - 4), ellipsis=ELLIPSIS),
                    Style(foreground=note_fg, background=theme.surface),
                ),
            ),
            max_width=max(1, width - 4),
        )
        draw_key_footer(
            canvas,
            theme,
            x + 2,
            y + height - 2,
            max(1, width - 4),
            _CAPTURE_FOOTER if self._capturing else _IDLE_FOOTER,
            background=theme.surface,
        )

    def _apply_binding(self, spec: KeybindSpec, canonical: str, *, verb: str = "Set") -> None:
        stolen: list[str] = []
        if canonical:
            for other in self._specs:
                if other.action != spec.action and canonical in self._effective_keys(other.action):
                    self._current[other.action] = ""
                    stolen.append(other.action)
        self._current[spec.action] = canonical
        self._on_change(spec.action, canonical)
        label = format_keybind(canonical)
        if stolen:
            self._note = f"{verb} {spec.action} to {label} (unbound {', '.join(stolen)})"
        else:
            self._note = f"{verb} {spec.action} to {label}"

    def _reset_binding(self, spec: KeybindSpec) -> None:
        self._current[spec.action] = spec.default
        unsaved: object = None
        if self._on_reset is not None:
            unsaved = self._on_reset(spec.action)
        else:
            self._on_change(spec.action, spec.default)
        note = f"Reset {spec.action} to {format_keybind_keys(self._default_keys(spec.action))}"
        if isinstance(unsaved, str) and unsaved:
            note += f" (not saved: {unsaved})"
        self._note = note

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event, host)
        if self._capturing:
            return self._handle_capture(event, host)
        if isinstance(event, (KeyEvent, TextEvent)):
            return self._handle_navigation(event, host)
        return False

    def _handle_mouse(self, event: MouseEvent, host: Host) -> bool:
        if not self.rect.contains(event.x, event.y):
            return False
        if self._capturing:
            return True
        if event.action is MouseAction.SCROLL_UP:
            self._selected = (self._selected - 1) % len(self._specs)
            self._note = ""
            host.invalidate()
            return True
        if event.action is MouseAction.SCROLL_DOWN:
            self._selected = (self._selected + 1) % len(self._specs)
            self._note = ""
            host.invalidate()
            return True
        if event.action is MouseAction.DOWN and event.button in (0, 1):
            rows = self._rows()
            rel_y = event.y - (self.rect.y + LIST_TOP)
            idx = self._scroll + rel_y
            if 0 <= idx < len(rows):
                kind, payload = rows[idx]
                if kind == "spec" and isinstance(payload, KeybindSpec):
                    spec_idx = self._specs.index(payload)
                    if spec_idx == self._selected and not self._capturing:
                        self._capturing = True
                    else:
                        self._selected = spec_idx
                        self._capturing = False
                        self._note = ""
                    host.invalidate()
                    return True
        return False

    def _handle_capture(self, event: AnyEvent, host: Host) -> bool:
        spec = self._specs[self._selected]
        if isinstance(event, TextEvent):
            self._note = (
                "Use a modifier key (Ctrl/Alt/Shift+Tab) or function key — bare letters are reserved for typing. "
                "Switch to an English input method if keys are not received."
            )
            host.invalidate()
            return True
        if not isinstance(event, KeyEvent):
            return False
        pressed = key_id(event)
        if pressed == "escape":
            self._capturing = False
            self._note = "Rebind cancelled."
            host.invalidate()
            return True
        if pressed in ("backspace", "delete"):
            self._capturing = False
            self._apply_binding(spec, "")
            host.invalidate()
            return True
        try:
            canonical = normalize_keybind(pressed)
        except ValueError as error:
            self._note = str(error)
            host.invalidate()
            return True
        # Require a modifier, backtab, or function key so bare keys do not hijack typing.
        is_fn = canonical.startswith("f") and canonical[1:].isdigit()
        has_mod = any(canonical.startswith(f"{mod}_") for mod in ("ctrl", "alt", "shift", "meta"))
        if not (has_mod or canonical == "backtab" or is_fn):
            self._note = "Use Ctrl/Alt/Shift+Tab or F1-F12 for global shortcuts."
            host.invalidate()
            return True
        self._capturing = False
        self._apply_binding(spec, canonical)
        host.invalidate()
        return True

    def _handle_navigation(self, event: KeyEvent | TextEvent, host: Host) -> bool:
        key = event_key(event)
        if key in ("up", "k"):
            self._selected = (self._selected - 1) % len(self._specs)
            self._note = ""
            host.invalidate()
            return True
        if key in ("down", "j"):
            self._selected = (self._selected + 1) % len(self._specs)
            self._note = ""
            host.invalidate()
            return True
        if key == "enter":
            self._capturing = True
            self._note = ""
            host.invalidate()
            return True
        if key == "r" and isinstance(event, TextEvent) and event.text == "R":
            for spec in self._specs:
                self._current[spec.action] = spec.default
            self._on_reset_all()
            self._note = "Reset all keybinds to defaults."
            host.invalidate()
            return True
        if key == "shift_r":
            for spec in self._specs:
                self._current[spec.action] = spec.default
            self._on_reset_all()
            self._note = "Reset all keybinds to defaults."
            host.invalidate()
            return True
        if key == "r":
            spec = self._specs[self._selected]
            self._reset_binding(spec)
            host.invalidate()
            return True
        if key == "escape":
            self._on_cancel()
            return True
        return False

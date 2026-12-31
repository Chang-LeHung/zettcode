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
from zettcode.tui.render import display_width, truncate, wrap_words
from zettcode.tui.widgets.chrome import KeyHint, draw_key_footer, draw_rule, rule_colour

CHROME = 7
LIST_TOP = 3
MIN_LIST = 4
LEFT_FOR_CONVERSATION = 8
KEY_COL_WIDTH = 36
LABEL_COL_WIDTH = 24


def _pad_cell(text: str, width: int) -> str:
    """Truncate and pad ``text`` to exact ``width`` display columns (CJK/wide-safe)."""
    shown = truncate(text, max(1, width - 1), ellipsis=ELLIPSIS) if display_width(text) >= width else text
    return shown + " " * max(0, width - display_width(shown))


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

    def _column_widths(self, room: int) -> tuple[int, int, int]:
        """Compute responsive ``(label_col, key_col, desc_budget)`` from actual spec widths."""
        natural_label = max((display_width(spec.label) for spec in self._specs), default=18)
        natural_key = max(
            (display_width(self._display_keys(spec.action)) for spec in self._specs),
            default=10,
        )
        natural_key = max(natural_key, display_width("press key\u2026"))
        avail = max(1, room - 2)
        wanted_label = natural_label + 2
        wanted_key = natural_key + 2
        if avail >= wanted_label + wanted_key + 18:
            return wanted_label, wanted_key, avail - wanted_label - wanted_key
        if avail >= wanted_label + wanted_key:
            # Show full Action and Shortcut untruncated rather than squeezing a cramped description stub.
            return wanted_label, avail - wanted_label, 0
        key_col = min(wanted_key, max(10, avail * 42 // 100))
        label_col = max(8, avail - key_col)
        return label_col, key_col, 0

    def _note_text(self) -> tuple[str, str]:
        """Return the bottom detail note text and its foreground colour."""
        theme = self.theme
        spec = self._specs[self._selected]
        if self._capturing:
            if self._note:
                return self._note, theme.warning
            return (
                f"Listening for '{spec.action}' \u2014 press any shortcut (Ctrl/Option/Cmd/Shift combos, F1-F12), "
                "Backspace to unbind, Esc to cancel",
                theme.warning,
            )
        if self._note:
            return self._note, theme.accent
        default_keys = self._default_keys(spec.action)
        default_disp = format_keybind_keys(default_keys)
        if not default_keys:
            default_disp = self._chord_label(spec.action) or default_disp
        return f"{spec.action} (default: {default_disp}) \u2014 {spec.description}", theme.muted

    def _bottom_geometry(self, room: int, height: int) -> tuple[int, list[str], bool, bool]:
        """Return ``(list_height, note_lines, show_tip, show_bottom_rule)`` for the current size."""
        note_text, _ = self._note_text()
        footer_rows = 1
        show_bottom_rule = height >= 9
        urgent = self._capturing or bool(self._note)
        show_tip = height >= 11 and not urgent
        if urgent:
            # A capture prompt or an error note wins over the tip, with at most five rows and two list rows kept.
            available = height - LIST_TOP - footer_rows - (1 if show_bottom_rule else 0) - 2
            max_note = max(0, min(5, available))
        else:
            max_note = 2 if height >= 13 else 1 if height >= 7 else 0
        all_lines = wrap_words(note_text, max(1, room)) if max_note else []
        if max_note and len(all_lines) > max_note:
            note_lines = [
                *all_lines[: max_note - 1],
                truncate(" ".join(all_lines[max_note - 1 :]), room, ellipsis=ELLIPSIS),
            ]
        else:
            note_lines = all_lines[:max_note]
        if not note_lines and max_note:
            note_lines = [""]
        bottom_rows = footer_rows + (1 if show_bottom_rule else 0) + len(note_lines) + (1 if show_tip else 0)
        list_height = max(1, height - LIST_TOP - bottom_rows)
        return list_height, note_lines, show_tip, show_bottom_rule

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        x = self.rect.x
        y = self.rect.y
        width = self.rect.width
        height = self.rect.height
        room = max(1, width - 4)
        surface = theme.surface_alt
        canvas.fill(x, y, width, height, Style(background=surface))

        custom_count = sum(1 for spec in self._specs if self._current.get(spec.action) != KEYBIND_DEFAULTS[spec.action])
        summary = f"{custom_count} customized" if custom_count else "all defaults"
        title_y = y + 1
        canvas.draw_spans(
            x + 2,
            title_y,
            (Span("Keybinds", Style(foreground=theme.text, background=surface, bold=True)),),
            max_width=room,
        )
        summary_w = display_width(summary)
        if room > summary_w + 10:
            canvas.draw_spans(
                x + width - 2 - summary_w,
                title_y,
                (Span(summary, Style(foreground=theme.muted, background=surface)),),
                max_width=summary_w,
            )
        draw_rule(canvas, theme, x + 2, title_y + 1, max(0, width - 4), background=surface)

        rows = self._rows()
        list_height, note_lines, show_tip, show_bottom_rule = self._bottom_geometry(room, height)
        sel_row = self._selected_row_index(rows)
        self._ensure_visible(sel_row, list_height)
        self._scroll = max(0, min(self._scroll, max(0, len(rows) - list_height)))

        label_col, key_col, desc_budget = self._column_widths(room)
        for offset in range(list_height):
            idx = self._scroll + offset
            if idx >= len(rows):
                break
            kind, payload = rows[idx]
            ry = y + LIST_TOP + offset
            if kind == "header" and isinstance(payload, str):
                head_w = display_width(payload)
                trail = max(0, room - head_w - 1)
                head_spans: tuple[Span, ...] = (
                    (
                        Span(payload, Style(foreground=theme.subtle, background=surface, bold=True)),
                        Span(
                            " " + "\u2500" * trail,
                            Style(foreground=rule_colour(theme, background=surface), background=surface),
                        ),
                    )
                    if trail >= 4
                    else (Span(payload, Style(foreground=theme.subtle, background=surface, bold=True)),)
                )
                canvas.draw_spans(x + 2, ry, head_spans, max_width=room)
                continue
            if not isinstance(payload, KeybindSpec):
                continue
            is_sel = payload.action == self._specs[self._selected].action
            bg = theme.selection if is_sel else surface
            if is_sel:
                canvas.fill(x + 1, ry, max(1, width - 2), 1, Style(background=bg))
            marker = "\u25b8 " if is_sel else "  "
            is_custom = self._effective_keys(payload.action) != self._default_keys(payload.action)
            if is_sel and self._capturing:
                key_text = "press key\u2026"
                key_fg = theme.warning
            else:
                key_text = self._display_keys(payload.action)
                key_fg = theme.accent if is_custom else theme.text
            label = _pad_cell(payload.label, label_col)
            key_cell = _pad_cell(key_text, key_col)
            spans: list[Span] = [
                Span(
                    marker,
                    Style(foreground=theme.accent_bright if is_sel else theme.muted, background=bg, bold=is_sel),
                ),
                Span(label, Style(foreground=theme.text, background=bg, bold=is_sel)),
                Span(key_cell, Style(foreground=key_fg, background=bg, bold=is_custom or (is_sel and self._capturing))),
            ]
            if desc_budget >= 14:
                desc = truncate(payload.description, desc_budget, ellipsis=ELLIPSIS)
                spans.append(Span(desc, Style(foreground=theme.subtle if not is_sel else theme.text, background=bg)))
            canvas.draw_spans(x + 2, ry, tuple(spans), max_width=room)

        footer_y = y + height - 1
        cursor_y = footer_y - 1
        if show_bottom_rule and cursor_y >= y + LIST_TOP:
            draw_rule(canvas, theme, x + 2, cursor_y, max(0, width - 4), background=surface)
            if len(rows) > list_height:
                shown_end = min(len(rows), self._scroll + list_height)
                pos_tag = f" {self._scroll + 1}-{shown_end}/{len(rows)} "
                tag_w = display_width(pos_tag)
                if tag_w < room:
                    canvas.draw_text(
                        x + 2 + room - tag_w,
                        cursor_y,
                        pos_tag,
                        Style(foreground=theme.muted, background=surface),
                        max_width=tag_w,
                    )
            cursor_y -= 1
        _, note_fg = self._note_text()
        for line in reversed(note_lines):
            if cursor_y < y + LIST_TOP:
                break
            canvas.draw_spans(
                x + 2,
                cursor_y,
                (Span(truncate(line, room, ellipsis=ELLIPSIS), Style(foreground=note_fg, background=surface)),),
                max_width=room,
            )
            cursor_y -= 1
        if show_tip and cursor_y >= y + LIST_TOP:
            tip = "Tip: shortcuts need an English input method; switch to ABC/English if keys do not respond."
            canvas.draw_spans(
                x + 2,
                cursor_y,
                (Span(truncate(tip, room, ellipsis=ELLIPSIS), Style(foreground=theme.muted, background=surface)),),
                max_width=room,
            )
        draw_key_footer(
            canvas,
            theme,
            x + 2,
            footer_y,
            room,
            _CAPTURE_FOOTER if self._capturing else _IDLE_FOOTER,
            background=surface,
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
            room = max(1, self.rect.width - 4)
            list_height, _, _, _ = self._bottom_geometry(room, self.rect.height)
            rel_y = event.y - (self.rect.y + LIST_TOP)
            idx = self._scroll + rel_y
            if 0 <= rel_y < list_height and 0 <= idx < len(rows):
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
            if event.text and not event.text.isascii():
                self._note = (
                    f"Terminal sent {event.text!r} as text instead of a shortcut — enable Kitty keyboard protocol "
                    f"or 'Option as Esc+', or run `/keybinds {spec.action} <keys>`."
                )
            else:
                self._note = (
                    "Use a modifier combo (Ctrl/Option/Cmd/Shift) or F1-F12 — bare letters are reserved for typing. "
                    "Switch to an English input method if keys are not received."
                )
            host.invalidate()
            return True
        if not isinstance(event, KeyEvent):
            return False
        pressed = key_id(event)
        if not pressed:
            return True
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
        if key in ("page_up", "pageup"):
            list_height, _, _, _ = self._bottom_geometry(max(1, self.rect.width - 4), max(1, self.rect.height))
            self._selected = max(0, self._selected - max(1, list_height - 2))
            self._note = ""
            host.invalidate()
            return True
        if key in ("page_down", "pagedown"):
            list_height, _, _, _ = self._bottom_geometry(max(1, self.rect.width - 4), max(1, self.rect.height))
            self._selected = min(len(self._specs) - 1, self._selected + max(1, list_height - 2))
            self._note = ""
            host.invalidate()
            return True
        if key == "home":
            self._selected = 0
            self._note = ""
            host.invalidate()
            return True
        if key == "end":
            self._selected = len(self._specs) - 1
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

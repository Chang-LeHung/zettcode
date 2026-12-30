"""The bottom panel that asks for one line of text: an address, a model id, a token."""

from __future__ import annotations

import heapq
import os
from collections.abc import Callable, Sequence
from pathlib import Path

from zettcode.tui import (
    PROMPT,
    SEPARATOR,
    AnyEvent,
    Canvas,
    Completer,
    CompletionItem,
    CompletionPopup,
    Host,
    RichText,
    Span,
    Style,
    Text,
    TextArea,
    TextLine,
    VBox,
    event_key,
)
from zettcode.tui.core.geometry import Constraints
from zettcode.tui.layout import Slot

#: What stands in for each character of a secret, so the reader sees that something was typed.
MASK = "\u2022"

#: The rows the panel takes: the title, up to three lines of help, the note, the line itself and the keys.
INPUT_ROWS = 7

#: Maximum directory candidates shown per completion query so huge folders stay instant.
_DIR_COMPLETION_LIMIT = 50
#: Maximum raw entries read from ``os.scandir`` per directory so giant/network folders never stall the UI loop.
_DIR_SCAN_CAP = 2000


class DirectoryCompleter(Completer):
    """Filesystem directory prefix completer for path prompts (e.g. Add workspace)."""

    def __init__(
        self, *, cwd: Path | None = None, home: Path | None = None, limit: int = _DIR_COMPLETION_LIMIT
    ) -> None:
        self._cwd = (cwd or Path.cwd()).expanduser()
        self._home = (home or Path.home()).expanduser()
        self._limit = max(1, limit)
        self._dir_cache: tuple[Path, int, tuple[str, ...]] | None = None

    def _split_prefix(self, raw: str) -> tuple[str, str, Path | None]:
        """Split typed path ``raw`` into ``(shown_dir, name_prefix, resolved_dir)``."""
        cleaned = raw.strip()
        if not cleaned:
            return "", "", self._cwd
        if cleaned == "~":
            return "~/", "", self._home
        sep = "/"
        if os.name == "nt" and "\\" in cleaned and "/" not in cleaned:
            sep = "\\"
        last_sep = cleaned.rfind(sep)
        if last_sep == -1:
            return "", cleaned, self._cwd
        shown_dir = cleaned[: last_sep + 1]
        prefix = cleaned[last_sep + 1 :]
        if shown_dir.startswith("~"):
            tail = shown_dir[1:].lstrip("/\\")
            base = self._home / tail if tail else self._home
        else:
            candidate = Path(shown_dir)
            base = candidate if candidate.is_absolute() else (self._cwd / candidate)
        return shown_dir, prefix, base

    def _subdirs(self, base: Path) -> tuple[str, ...] | None:
        """Return a bounded, mtime-cached list of subdirectory names under ``base``."""
        try:
            st = base.stat()
        except OSError:
            return None
        cached = self._dir_cache
        if cached is not None and cached[0] == base and cached[1] == st.st_mtime_ns:
            return cached[2]
        names: list[str] = []
        try:
            with os.scandir(base) as it:
                for scanned, entry in enumerate(it):
                    if scanned >= _DIR_SCAN_CAP:
                        break
                    try:
                        if entry.is_dir():
                            names.append(entry.name)
                    except OSError:
                        continue
        except OSError:
            return None
        result = tuple(names)
        self._dir_cache = (base, st.st_mtime_ns, result)
        return result

    def __call__(self, text: str, position: int) -> Sequence[CompletionItem]:
        typed = text[:position]
        shown_dir, prefix, base = self._split_prefix(typed)
        if base is None:
            return ()
        subdirs = self._subdirs(base)
        if subdirs is None:
            return ()

        prefix_lower = prefix.lower()
        show_hidden = prefix.startswith(".")
        special: list[str] = []
        if prefix == ".":
            special = [".", ".."]
        elif prefix == "..":
            special = [".."]

        matching = (
            name
            for name in subdirs
            if (show_hidden or not name.startswith(".")) and (not prefix_lower or name.lower().startswith(prefix_lower))
        )
        budget = max(0, self._limit - len(special))
        top_names = heapq.nsmallest(budget, matching, key=lambda name: (not name.startswith(prefix), name.lower()))
        ordered = [*special, *top_names]

        sep = "\\" if (os.name == "nt" and "\\" in shown_dir and "/" not in shown_dir) else "/"
        items: list[CompletionItem] = []
        for name in ordered:
            full_shown = f"{shown_dir}{name}{sep}"
            items.append(
                CompletionItem(
                    value=full_shown,
                    label=full_shown,
                    description=str(base) if not shown_dir else "",
                    type="dir",
                )
            )
        return tuple(items)


class SecretArea(TextArea):
    """A :class:`TextArea` that paints a bullet for every character instead of the character.

    Only the painting is changed. The text, the cursor and the editing keys are the editor's own, so
    a paste, Backspace and Ctrl-U work as they do anywhere, and what is submitted is what was typed.
    A token is ASCII, so a bullet is as wide as the character it hides and the cursor stays under it.
    """

    def spans_for(self, line: str, start: int, body: Style) -> tuple[Span, ...]:
        """Paint the row as bullets."""
        return (Span(MASK * len(line), body),)


class InputPage(VBox):
    """Ask for one line, say what it is for, and refuse an answer that will not do.

    Shape::

        Token for DeepSeek
        The key from platform.deepseek.com; it is written to ~/.zettcode/config.toml.
        ● that is not an address               <- why the last answer was refused
        › ••••••••••••
        enter confirm · esc cancel

    ``on_submit`` is given the trimmed text and answers ``None`` when it took it, or a sentence
    when it did not; the sentence is shown above the line and the text stays, so a typing slip costs
    one correction rather than the whole entry.

    Args:
        title: What is being asked, in a few words.
        on_submit: Receives the trimmed answer; returns ``None`` to accept or a reason to refuse.
        on_cancel: Called on Escape.
        help_lines: Up to three short lines saying what a good answer looks like.
        secret: Paint the answer as bullets, for a token.
        initial: Text to start with, for editing something that is already set.
        placeholder: Shown while the line is empty.
        allow_empty: Accept an empty answer, which ``on_submit`` receives as ``""``.
        cancel_label: What the keys line says Escape does: "esc back" when there is a step behind.
    """

    def __init__(
        self,
        title: str,
        *,
        on_submit: Callable[[str], str | None],
        on_cancel: Callable[[], None],
        help_lines: tuple[str, ...] = (),
        secret: bool = False,
        initial: str = "",
        placeholder: str = "",
        allow_empty: bool = False,
        cancel_label: str = "esc cancel",
        completer: Completer | None = None,
        max_suggestions: int = 6,
    ) -> None:
        """Build the panel with the line focused."""
        self.title = title
        self.help_lines = help_lines[:3]
        self.on_submit = on_submit
        self.on_cancel = on_cancel
        self.allow_empty = allow_empty
        self.note = ""
        self._completer = None if secret else completer
        self._popup: CompletionPopup | None = (
            CompletionPopup(max_height=max(1, max_suggestions)) if self._completer is not None else None
        )
        self._popup_navigated = False
        area_type = SecretArea if secret else TextArea
        self.answer = area_type(
            prompt=f"{PROMPT} ",
            placeholder=placeholder,
            max_height=3,
            on_change=self._edited,
        )
        self._heading = RichText(self._heading_lines)
        keys_text = (
            f"tab complete {SEPARATOR} ↑↓ select {SEPARATOR} enter confirm {SEPARATOR} {cancel_label}"
            if self._popup is not None
            else f"enter confirm {SEPARATOR} {cancel_label}"
        )
        self._keys = Text(keys_text, muted=True)
        slots: list[Slot] = [
            Slot(self._heading, size=lambda width: self._heading.measure(Constraints(max_width=width)).height),
            Slot(self.answer, size=lambda width: self.answer.preferred_height(width)),
        ]
        if self._popup is not None:
            popup = self._popup
            slots.append(Slot(popup, size=lambda _width: popup.visible_height))
        slots.append(Slot(self._keys, size=1))
        super().__init__(slots)
        if initial:
            self.answer.set_text(initial)
        else:
            self._refresh_suggestions()

    def render(self, canvas: Canvas) -> None:
        """Fill the panel first: a page over the conversation owes the screen a surface.

        Without the fill whatever the frame underneath drew in these cells — the status line's
        keys, the end of a word — shows through the gaps between the panel's own text.
        """
        canvas.fill(
            self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=self.theme.surface_alt)
        )
        super().render(canvas)

    def _heading_lines(self) -> tuple[TextLine, ...]:
        """Return the title, the help, and the reason the last answer was refused (a blank row if none)."""
        theme = self.theme
        lines = [TextLine((Span(self.title, Style(foreground=theme.text, bold=True)),))]
        lines += [TextLine((Span(line, Style(foreground=theme.muted)),)) for line in self.help_lines]
        lines.append(TextLine((Span(self.note, Style(foreground=theme.warning)),)) if self.note else TextLine())
        return tuple(lines)

    def _refresh_suggestions(self) -> None:
        if self._completer is None or self._popup is None:
            return
        old_height = self._popup.visible_height
        items = self._completer(self.answer.text, self.answer.position)
        self._popup.top = 0
        self._popup.set_items(items, selected=0)
        self._popup_navigated = False
        app = getattr(self, "app", None)
        if self._popup.visible_height != old_height and app is not None:
            app.request_layout()

    def _apply_suggestion(self) -> bool:
        if self._popup is None or not self._popup.visible or self._popup.current is None:
            return False
        chosen = self._popup.current.value
        # ``TextArea.set_text`` triggers ``_edited`` -> ``_refresh_suggestions`` once.
        self.answer.set_text(chosen)
        return True

    def _edited(self) -> None:
        """Forget the reason once the reader starts correcting it."""
        self.note = ""
        self._refresh_suggestions()

    @property
    def text(self) -> str:
        """Return what is typed, trimmed."""
        return self.answer.text.strip()

    def _submit(self) -> bool:
        """Hand the answer on; keep it, with the reason, when it is refused. Never clears the line."""
        value = self.text
        if not value and not self.allow_empty:
            self.note = "type something, or Esc to cancel"
            return False
        reason = self.on_submit(value)
        if reason is not None:
            self.note = reason
        return False

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Take Escape, completion navigation, and Enter before the editor can.

        Enter is taken here rather than left to the editor's own submit because the editor ignores
        an empty line, and an empty answer is sometimes the answer: it clears a setting.
        """
        key = event_key(event)
        if key == "escape":
            self.on_cancel()
            return True
        if self._popup is not None and self._popup.visible:
            if key == "up":
                self._popup.move(-1)
                self._popup_navigated = True
                host.invalidate()
                return True
            if key == "down":
                self._popup.move(1)
                self._popup_navigated = True
                host.invalidate()
                return True
            if key == "tab":
                if self._apply_suggestion():
                    host.request_layout()
                    host.invalidate()
                    return True
            if key == "enter" and self._popup_navigated and self._popup.current is not None:
                if self._popup.current.value.rstrip("/\\") != self.text.rstrip("/\\"):
                    self._apply_suggestion()
                    host.request_layout()
                    host.invalidate()
                    return True
        if key == "enter":
            self._submit()
            return True
        return False

    @property
    def focusable(self) -> bool:
        """Leave focus to the line inside."""
        return False

    def preferred_height(self, width: int) -> int:
        """Return how many rows the panel needs."""
        return self.measure(Constraints(max_width=width)).height


__all__ = ["DirectoryCompleter", "INPUT_ROWS", "InputPage", "MASK", "SecretArea"]

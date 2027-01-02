"""The shell's keys: the keymap and every binding it registers.

The bindings are the shell's input vocabulary — scroll, redraw, attach, quit,
and the completion menu — and they live together so the keymap reads as one
table. :class:`ZettCodeApp` installs them once and never touches a key again.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from zettcode.config_edit import ConfigEditError, remove_keybind, set_keybind
from zettcode.error_text import describe_error
from zettcode.keybinds import (
    KEYBIND_DEFAULTS,
    KEYBIND_SPECS_BY_ACTION,
    effective_keybinds,
    format_keybind,
    format_keybind_keys,
    normalize_keybind,
)
from zettcode.plugin_api.presenters import ToolDisplayMode
from zettcode.presenters.labels import shortcut_choices
from zettcode.tui import AnyEvent, Host, KeyEvent, TextArea, TextEvent, Widget, event_key
from zettcode.tui.clipboard import copy_route

from .clipboard import read_image
from .shell import ASK_SCREEN, NO_MODEL_CHOSEN_IMAGE, NO_MODEL_IMAGE, PAGE_SCREEN, ShellState
from .widgets.completer import COMMAND_PREFIX
from .widgets.transcript import MESSAGE_JUMP_KEYS

#: Ergonomic secondary keys active while an action still uses its built-in default binding.
#: These use Ctrl+Shift+arrows, which terminals send as ordinary CSI modifier sequences, so
#: they work without configuring Option/Alt as Meta (Option+[ types ``“`` on macOS otherwise).
_DEFAULT_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "toggle_sidebar": ("alt_s",),
    "prev_workbench_session": ("ctrl_shift_left",),
    "next_workbench_session": ("ctrl_shift_right",),
}

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Callable, Sequence

    from zettcode.plugin_api.commands import Command


@dataclass(frozen=True, slots=True)
class ShortcutHint:
    """One advertised shortcut, split into its key and action so the sidebar can style them separately."""

    key: str
    label: str = ""
    pin_rank: int | None = None

    def text(self) -> str:
        """Return the hint as it reads on the status line."""
        return f"{self.key} {self.label}".strip()


class KeysMixin(ShellState):
    """Register the keymap and handle the keys the shell owns."""

    #: Shortcut hint results keyed on the cheap state fingerprint they were built from.
    _shortcut_hints_cache: tuple[tuple[object, ...], tuple[ShortcutHint, ...]] | None = None
    _sidebar_shortcut_hints_cache: (
        tuple[tuple[object, ...], tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]] | None
    ) = None
    _status_shortcuts_cache: tuple[tuple[object, ...], tuple[str, ...]] | None = None

    def _install_keymap(self) -> None:
        """Register the global commands and their key bindings."""
        self.app.commands.add("interrupt", self._interrupt)
        self.app.commands.add("redraw", self._redraw)
        self.app.commands.add("toggle_thinking", self._toggle_thinking)
        self.app.commands.add("toggle_tool_display", self._toggle_tool_display)
        self.app.commands.add("scroll_up", self._scroll_up)
        self.app.commands.add("scroll_down", self._scroll_down)
        self.app.commands.add("scroll_end", self._scroll_end)
        self.app.commands.add("previous_message", self._previous_message)
        self.app.commands.add("next_message", self._next_message)
        self.app.commands.add("attach_image", self._attach_image)
        self.app.commands.add("quit", self._quit)
        self.app.commands.add("complete_next", self._complete_next)
        self.app.commands.add("complete_previous", self._complete_previous)
        self.app.commands.add("interrupt_run", self._interrupt_run)
        self.app.commands.add("dismiss_side_answer", self._dismiss_side_answer)
        self.app.commands.add("complete_accept", self._complete_accept)
        self.app.commands.add("complete_run", self._complete_run)
        self.app.commands.add("stop_working_command", self._stop_working_command)
        self.app.commands.add("complete_dismiss", self._complete_dismiss)
        self.app.commands.add("follow_up_up", self._follow_up_up)
        self.app.commands.add("follow_up_down", self._follow_up_down)
        self.app.commands.add("follow_up_previous", self._follow_up_previous)
        self.app.commands.add("follow_up_next", self._follow_up_next)
        self.app.commands.add("follow_up_edit", self._follow_up_edit)
        self.app.commands.add("follow_up_delete", self._follow_up_delete)
        self.app.commands.add("follow_up_steer", self._follow_up_steer)
        self.app.commands.add("follow_up_done", self._follow_up_done)
        self.app.commands.add("toggle_sidebar", self._toggle_sidebar_cmd)
        self.app.commands.add("toggle_sidebar_focus", self._toggle_sidebar_focus_cmd)
        self.app.commands.add("toggle_right_panel", self._toggle_right_panel_cmd)
        self.app.commands.add("focus_right_panel", self._focus_right_panel_cmd)
        self.app.commands.add("workbench_chord", self._workbench_chord_cmd)
        self.app.commands.add("new_workbench_session", self._new_workbench_session_cmd)
        self.app.commands.add("quick_workbench", self._quick_workbench_cmd)
        self.app.commands.add("jump_attention_session", self._jump_attention_cmd)
        self.app.commands.add("prev_workbench_session", self._prev_workbench_cmd)
        self.app.commands.add("next_workbench_session", self._next_workbench_cmd)
        for index in range(1, 10):
            self.app.commands.add(f"switch_workbench_{index}", self._make_switch_workbench(index))
        raw_overrides = getattr(getattr(self.agent.runtime, "config", None), "keybinds", None)
        try:
            self._keybinds = effective_keybinds(raw_overrides if isinstance(raw_overrides, dict) else None)
        except ValueError:
            self._keybinds = effective_keybinds(None)
        # Only an explicit ``none`` suppresses a default-empty action's aliases. An empty string
        # written by an older reset is indistinguishable from an absent entry and means "default".
        explicit_unbound = getattr(getattr(self.agent.runtime, "config", None), "keybinds_unbound", ())
        self._unbound_keybinds = set(explicit_unbound or ())
        self._bound_custom_keys = {}
        self._install_custom_keybinds()
        for index in range(1, 10):
            self.app.keymap.bind(
                f"alt_{index}", f"switch_workbench_{index}", priority="capture", when=self._on_base_workbench
            )
        self.app.keymap.bind("ctrl_c", "interrupt", priority="capture")
        # The follow-up list. The modifier key (Option on a Mac) is the list's own: with
        # nothing highlighted it walks into the list from the composer's side, and with a
        # message highlighted it moves that message. VS Code's terminal rewrites Option-Up and
        # Option-Down before the terminal sees them — it has a keybinding that sends the bytes of
        # Ctrl-Up and Ctrl-Down in their place — so the program is told Ctrl, never Alt, and
        # both spellings are the same key here. Nothing else in the program uses Ctrl with an
        # arrow, and on a Mac the system keeps Ctrl-Up for itself, so this takes nothing away.
        # The plain arrows move the highlight,
        # which they only do while one is highlighted — until then they are the composer's,
        # history and the cursor. Enter edits, Delete removes, Escape lets go. They are
        # capture bindings because the composer reads Up and Down as history and Enter as
        # send, and they come before the Escape and Enter bindings below: a highlighted
        # message is the most specific thing the reader is doing, so its keys win.
        self.app.keymap.bind("alt_up", "follow_up_up", priority="capture", when=self._follow_ups_listed)
        self.app.keymap.bind("alt_down", "follow_up_down", priority="capture", when=self._follow_ups_listed)
        self.app.keymap.bind("ctrl_up", "follow_up_up", priority="capture", when=self._follow_ups_listed)
        self.app.keymap.bind("ctrl_down", "follow_up_down", priority="capture", when=self._follow_ups_listed)
        self.app.keymap.bind("up", "follow_up_previous", priority="capture", when=self._follow_up_chosen)
        self.app.keymap.bind("down", "follow_up_next", priority="capture", when=self._follow_up_chosen)
        self.app.keymap.bind("enter", "follow_up_edit", priority="capture", when=self._follow_up_chosen)
        # Ctrl-S sends the highlighted message now, as steering. Not a letter: typing anything
        # lets go of the highlight, so a plain "s" would be the composer's. It is the editor's
        # usual "send", and the terminal's flow-control meaning of it is off in raw mode.
        self.app.keymap.bind("ctrl_s", "follow_up_steer", priority="capture", when=self._follow_up_chosen)
        # Backspace is what the key labelled "delete" sends on a Mac, and Delete is the one
        # that sends it everywhere else, so both remove the message.
        self.app.keymap.bind("backspace", "follow_up_delete", priority="capture", when=self._follow_up_chosen)
        self.app.keymap.bind("delete", "follow_up_delete", priority="capture", when=self._follow_up_chosen)
        self.app.keymap.bind("escape", "follow_up_done", priority="capture", when=self._follow_up_chosen)
        # Escape stops a running turn, above the uses below: a reader who wants the
        # request stopped should not have to remember that Ctrl-C is the key for
        # it, and a panel, a question, the menu, and a scrolled transcript keep
        # their own claim on the key first.
        self.app.keymap.bind("escape", "dismiss_side_answer", priority="capture", when=self._can_dismiss_side_answer)
        self.app.keymap.bind("escape", "interrupt_run", priority="capture", when=self._escaping_a_run)
        self.app.keymap.bind("page_up", "scroll_up")
        self.app.keymap.bind("page_down", "scroll_down")
        # Alt (Option) and Ctrl with Up and Down walk through the messages addressed to this session (ones the reader
        # sent and ones another session or an external sender sent it): the previous one goes to the top of the
        # view, and past the last one the view returns to the newest line. They are the follow-up list's keys too,
        # and the list wins them while it has something in it (bound above, with a predicate), so a reader with
        # follow-ups queued keeps what they had and everyone else gets the jump. Capture priority, or the composer
        # would read Up and Down as history.
        for key, direction in MESSAGE_JUMP_KEYS.items():
            command = "previous_message" if direction < 0 else "next_message"
            self.app.keymap.bind(key, command, priority="capture", when=self._messages_can_be_walked)
        # Escape is the keyboard twin of the transcript's return badge; capture
        # priority lets it win, because the composer would otherwise swallow Esc.
        self.app.keymap.bind(
            "escape",
            "scroll_end",
            priority="capture",
            when=lambda: not self._side_pane_focused() and self._transcript_scrolled_up(),
        )
        # Capture priority is what lets the menu win the keys it needs: the
        # composer would otherwise read Up and Down as history navigation and
        # would treat Tab as its own inline completion.
        self.app.keymap.bind("down", "complete_next", priority="capture", when=self._menu_open)
        self.app.keymap.bind("up", "complete_previous", priority="capture", when=self._menu_open)
        self.app.keymap.bind("tab", "complete_accept", priority="capture", when=self._menu_open)
        self.app.keymap.bind("escape", "complete_dismiss", priority="capture", when=self._menu_open)
        self.app.keymap.bind("enter", "complete_run", priority="capture", when=self._run_on_enter)
        # Enter with nothing typed stops a command that handed over work: a row the reader did not ask for is not
        # something to be held behind, and the draft (when there is one) is the command's own submit.
        self.app.keymap.bind("enter", "stop_working_command", priority="capture", when=self._stopping_work)
        self.app.keymap.bind("enter", "complete_accept", priority="capture", when=self._accept_on_enter)

    def _shortcut_state_key(self) -> tuple[object, ...]:
        """Return a cheap fingerprint of every state the shortcut hint builders read.

        The hints are assembled from keybind labels, transcript flags, focus, the
        follow-up list, and the workbench rollup. When none of those moved, the
        cached tuple is reused instead of rebuilding, sorting and deduplicating it
        for every frame; a change to any input below misses the cache.
        """
        app = self.app
        top = app.screens.top
        focused = app.focused_widget()
        sidebar = getattr(self, "_sidebar", None)
        sidebar_shown_fn = getattr(self, "_sidebar_shown_now", None)
        sidebar_visible = (
            bool(sidebar_shown_fn()) if callable(sidebar_shown_fn) else bool(getattr(self, "_sidebar_visible", False))
        )
        task = self._task
        wb = getattr(self, "_workbench", None)
        summary = wb.global_summary() if wb is not None else (0, 0, 0)
        return (
            self._busy,
            id(task) if task is not None else 0,
            task.done() if task is not None else None,
            self._updating,
            top.name,
            top is app.screens.base,
            top.modal,
            id(focused),
            focused is sidebar,
            focused is self.composer,
            bool(getattr(focused, "capturing", False)),
            self._sidebar_focused(),
            self._right_panel_focused(),
            self._side_pane_focused(),
            self._menu_open(),
            self.view.has_selection(),
            self.view.scrolled_up,
            self._transcript_scrolled_up(),
            self._follow_ups_listed(),
            self._follow_up_selecting,
            bool(self._follow_ups),
            self._messages_can_be_walked(),
            self._secondary_active_busy(),
            self._escaping_a_run(),
            self._can_quit(),
            self._page_text_editor_focused(),
            self.transcript.presenters.tool_display,
            self.transcript.has_foldable_tools,
            sidebar_visible,
            summary,
            frozenset(self._keybinds.items()),
            frozenset(self._unbound_keybinds),
        )

    def _status_shortcuts(self) -> tuple[str, ...]:
        """Only advertise keys whose described action is available."""
        key = self._shortcut_state_key()
        cached = self._status_shortcuts_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        result = tuple(hint.text() for hint in self._shortcut_hints())
        self._status_shortcuts_cache = (key, result)
        return result

    def _sidebar_shortcut_hints(self) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
        """Split the current shortcuts into the sidebar footer's fixed row and its enriched flow row."""
        key = self._shortcut_state_key()
        cached = self._sidebar_shortcut_hints_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        result = self._build_sidebar_shortcut_hints()
        self._sidebar_shortcut_hints_cache = (key, result)
        return result

    def _build_sidebar_shortcut_hints(self) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
        hints = self._shortcut_hints()
        ranked = sorted(
            (hint for hint in hints if hint.pin_rank is not None),
            key=lambda hint: hint.pin_rank if hint.pin_rank is not None else 0,
        )
        pinned = tuple((hint.key, hint.label) for hint in ranked)
        # Keep the lower-left footer's working flow the idle flow minus the exit hint: interrupt
        # belongs to the transcript wait row (and the status-line keys slot when the footer does not
        # own it), so it does not join the sidebar's rotating hints.
        sliding = [
            (hint.key, hint.label)
            for hint in hints
            if hint.pin_rank is None and hint.label not in ("interrupt", "stop")
        ]
        # Enrich the lower-left footer with helpful shell shortcuts and discoverable commands
        # without changing the single-column status bar rotation.
        thinking_key = format_keybind(self._keybinds.get("toggle_thinking", "ctrl_t"))
        if thinking_key != "(unbound)":
            sliding.append((thinking_key, "thinking"))
        image_key = format_keybind(self._keybinds.get("attach_image", "ctrl_v"))
        if image_key != "(unbound)":
            sliding.append((image_key, "paste img"))
        sliding.append(("/keybinds", "rebind"))
        sliding.append(("/help", "commands"))
        return pinned, tuple(dict.fromkeys(sliding))

    def _shortcut_hints(self) -> tuple[ShortcutHint, ...]:
        """Return the current shortcuts in display order, marking the keys the sidebar keeps fixed."""
        key = self._shortcut_state_key()
        cached = self._shortcut_hints_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        hints = self._build_shortcut_hints()
        self._shortcut_hints_cache = (key, hints)
        return hints

    def _build_shortcut_hints(self) -> tuple[ShortcutHint, ...]:
        interrupt = ""
        if self._escaping_a_run():
            interrupt = "Ctrl+C/Esc interrupt"
        elif (
            self._busy
            and self._task is not None
            and not self._task.done()
            and self.app.screens.top.name not in (PAGE_SCREEN, ASK_SCREEN)
            and not self.view.has_selection()
        ):
            interrupt = "Ctrl+C interrupt"
        exit_label = self._keybind_label("quit")
        base = shortcut_choices(
            jump=self._messages_can_be_walked(),
            exit_available=self._can_quit() and exit_label != "(unbound)",
            exit_key=exit_label,
            interrupt=interrupt,
            tools_compact=self.transcript.presenters.tool_display is ToolDisplayMode.COMPACT,
            tools=self.transcript.has_foldable_tools,
        )
        wb = getattr(self, "_workbench", None)
        sidebar_shown_fn = getattr(self, "_sidebar_shown_now", None)
        sidebar_visible = (
            bool(sidebar_shown_fn()) if callable(sidebar_shown_fn) else getattr(self, "_sidebar_visible", False)
        )
        sidebar_focused = self._side_pane_focused()
        focus_key = format_keybind(self._keybinds.get("toggle_sidebar_focus", "backtab"))
        toggle_key = format_keybind(self._keybinds.get("toggle_sidebar", "ctrl_backslash"))
        tool_key = format_keybind(self._keybinds.get("toggle_tool_display", "ctrl_o"))
        redraw_key = format_keybind(self._keybinds.get("redraw", "ctrl_l"))

        def _rewrite_item(item: str) -> ShortcutHint | None:
            if item == "Shift+Tab sidebar":
                if sidebar_visible and focus_key != "(unbound)":
                    return ShortcutHint(focus_key, "composer" if sidebar_focused else "focus", pin_rank=0)
                return ShortcutHint(focus_key, "sidebar") if focus_key != "(unbound)" else None
            if item == "Ctrl+\\ toggle":
                return (
                    ShortcutHint(toggle_key, "hide" if sidebar_visible else "toggle")
                    if toggle_key != "(unbound)"
                    else None
                )
            if item.startswith("Ctrl+O "):
                return ShortcutHint(tool_key, item.removeprefix("Ctrl+O ")) if tool_key != "(unbound)" else None
            if item == "Ctrl+L redraw":
                return ShortcutHint(redraw_key, "redraw") if redraw_key != "(unbound)" else None
            key, _, label = item.partition(" ")
            return ShortcutHint(key, label)

        rewritten = tuple(hint for item in base if (hint := _rewrite_item(item)) is not None)
        attn, _work, unread = wb.global_summary() if wb is not None else (0, 0, 0)
        extra: list[ShortcutHint] = []
        prev_label = self._keybind_label("prev_workbench_session")
        next_label = self._keybind_label("next_workbench_session")
        if prev_label != "(unbound)" and next_label != "(unbound)":
            shared = 0
            while shared < min(len(prev_label), len(next_label)) and prev_label[shared] == next_label[shared]:
                shared += 1
            if 0 < shared < len(prev_label) and shared < len(next_label):
                pair = f"{prev_label[:shared]}{prev_label[shared:]}/{next_label[shared:]}"
            else:
                pair = f"{prev_label}/{next_label}"
            extra.append(ShortcutHint(pair, "prev/next", pin_rank=1))
        quick_label = self._keybind_label("quick_workbench")
        if quick_label != "(unbound)":
            extra.append(ShortcutHint(quick_label, "switch"))
        new_label = self._keybind_label("new_workbench_session")
        if new_label != "(unbound)":
            extra.append(ShortcutHint(new_label, "new"))
        if attn or unread:
            alert_label = self._keybind_label("jump_attention_session")
            if alert_label != "(unbound)":
                extra.append(ShortcutHint(alert_label, "next alert"))
        if not extra:
            return rewritten
        if not rewritten:
            return tuple(extra)
        # Keep the first two established hints (message jump / page scroll) ahead of the
        # workbench keys so narrow terminals still have a hint that fits.
        return (*rewritten[:2], *extra, *rewritten[2:])

    def _not_capturing_keybind(self) -> bool:
        """Return False while ``KeybindsPage`` is capturing the next keypress for rebinding."""
        return not getattr(self.app.focused_widget(), "capturing", False)

    def _custom_keybind_predicate(self, action: str) -> Callable[[], bool]:
        if action == "quit":
            return self._can_quit
        if action == "toggle_sidebar_focus":
            return self._can_toggle_sidebar_focus
        if action in (
            "toggle_sidebar",
            "toggle_right_panel",
            "focus_right_panel",
            "workbench_chord",
            "quick_workbench",
            "new_workbench_session",
            "jump_attention_session",
            "prev_workbench_session",
            "next_workbench_session",
        ):
            return self._on_base_workbench
        return self._not_capturing_keybind

    def _keys_for_action(self, action: str) -> tuple[str, ...]:
        if action in self._unbound_keybinds:
            return ()
        primary = self._keybinds.get(action, "")
        keys = [primary] if primary else []
        # Keep ergonomic secondary aliases only while the action stays on its default binding.
        if primary == KEYBIND_DEFAULTS.get(action):
            keys.extend(_DEFAULT_KEY_ALIASES.get(action, ()))
        return tuple(dict.fromkeys(keys))

    def _default_keys_for_action(self, action: str) -> tuple[str, ...]:
        """Return the built-in keys of ``action``, including its default aliases."""
        default = KEYBIND_DEFAULTS.get(action, "")
        keys = [default] if default else []
        keys.extend(_DEFAULT_KEY_ALIASES.get(action, ()))
        return tuple(dict.fromkeys(keys))

    def _chord_keybind_label(self, action: str, *, default: bool = False) -> str | None:
        """Return the ``<chord> <key>`` shortcut for an action that has a workbench chord form."""
        spec = KEYBIND_SPECS_BY_ACTION.get(action)
        if spec is None or not spec.chord:
            return None
        prefix_key = (
            KEYBIND_DEFAULTS.get("workbench_chord", "ctrl_x")
            if default
            else self._keybinds.get("workbench_chord", "ctrl_x")
        )
        prefix = format_keybind(prefix_key)
        if prefix == "(unbound)":
            return None
        return f"{prefix} {spec.chord}"

    def _keybind_label(self, action: str) -> str:
        """Return the effective keys of ``action`` formatted for the reader's keyboard."""
        label = format_keybind_keys(self._keys_for_action(action))
        if label != "(unbound)":
            return label
        # A default-empty action still has its chord shortcut, so show that instead of (unbound).
        if not self._default_keys_for_action(action):
            return self._chord_keybind_label(action) or label
        return label

    def _default_keybind_label(self, action: str) -> str:
        """Return the built-in keys of ``action`` formatted for the reader's keyboard."""
        keys = self._default_keys_for_action(action)
        if keys:
            return format_keybind_keys(keys)
        return self._chord_keybind_label(action, default=True) or format_keybind_keys(keys)

    def _bind_custom_action(self, action: str) -> None:
        for old_key in self._bound_custom_keys.pop(action, ()):
            self.app.keymap.unbind(old_key, action)
        new_keys = self._keys_for_action(action)
        predicate = self._custom_keybind_predicate(action)
        # Quit is global so that no widget — a sidebar, the right panel, a page — can swallow the key first.
        priority = "global" if action == "quit" else "capture"
        for key in new_keys:
            self.app.keymap.bind(key, action, priority=priority, when=predicate)
        self._bound_custom_keys[action] = new_keys

    def _install_custom_keybinds(self) -> None:
        for action in KEYBIND_DEFAULTS:
            self._bind_custom_action(action)
        self._sync_sidebar_keybind_hints()

    def _sync_sidebar_keybind_hints(self) -> None:
        sidebar = getattr(self, "_sidebar", None)
        if sidebar is not None and hasattr(sidebar, "set_keybind_hints"):
            sidebar.set_keybind_hints(
                focus=format_keybind(self._keybinds.get("toggle_sidebar_focus", "backtab")),
                toggle=format_keybind(self._keybinds.get("toggle_sidebar", "ctrl_backslash")),
                chord=format_keybind(self._keybinds.get("workbench_chord", "ctrl_x")),
            )

    def _persist_keybind(self, action: str, canonical: str, *, explicit_unbound: bool = False) -> str | None:
        """Persist one keybinding into ``config.toml`` when a writable config file exists.

        An explicit unbind is written as ``"none"`` so it can suppress a default-empty action's
        aliases on the next launch; a default-empty action reset to its default removes its entry.
        """
        from pathlib import Path

        path = getattr(self.client, "config_file", None)
        if not isinstance(path, Path) or not path.is_file():
            return "no writable config file"
        try:
            text = path.read_text(encoding="utf-8")
            if explicit_unbound:
                updated = set_keybind(text, action, "none", where=path)
            elif canonical:
                updated = set_keybind(text, action, canonical, where=path)
            else:
                updated = remove_keybind(text, action, where=path)
            path.write_text(updated, encoding="utf-8")
        except (OSError, ConfigEditError) as error:
            return str(error)
        return None

    def _unbind_conflicts(self, action: str, keys: tuple[str, ...], *, persist: bool) -> str | None:
        """Unbind every other customizable action holding one of ``keys``; return the first save error."""
        unsaved: str | None = None
        if not keys:
            return None
        for other in list(self._keybinds):
            if other == action or not any(key in self._keys_for_action(other) for key in keys):
                continue
            self._keybinds[other] = ""
            self._unbound_keybinds.add(other)
            self._bind_custom_action(other)
            if persist and unsaved is None:
                unsaved = self._persist_keybind(other, "", explicit_unbound=True)
        return unsaved

    def rebind_key(self, action: str, raw_key: str, *, persist: bool = True) -> tuple[str, str | None]:
        """Rebind ``action`` to ``raw_key`` live, unbinding any conflicting customizable action."""
        if action not in KEYBIND_SPECS_BY_ACTION:
            raise ValueError(f"Unknown keybind action {action!r}")
        canonical = normalize_keybind(raw_key)
        unsaved: str | None = None
        if canonical:
            unsaved = self._unbind_conflicts(action, (canonical,), persist=persist)
        self._keybinds[action] = canonical
        if canonical:
            self._unbound_keybinds.discard(action)
        else:
            self._unbound_keybinds.add(action)
        self._bind_custom_action(action)
        self._sync_sidebar_keybind_hints()
        self.app.invalidate()
        if persist and unsaved is None:
            unsaved = self._persist_keybind(action, canonical, explicit_unbound=not canonical)
        return canonical, unsaved

    def reset_key(self, action: str, *, persist: bool = True) -> str | None:
        """Restore one action to its built-in default (and aliases), persisting the change.

        Another action currently holding the default key or one of its aliases is unbound, exactly
        as :meth:`rebind_key` does, so the restored default is never shadowed.
        """
        if action not in KEYBIND_DEFAULTS:
            raise ValueError(f"Unknown keybind action {action!r}")
        default_key = KEYBIND_DEFAULTS[action]
        self._keybinds[action] = default_key
        self._unbound_keybinds.discard(action)
        unsaved = self._unbind_conflicts(action, self._keys_for_action(action), persist=persist)
        self._bind_custom_action(action)
        self._sync_sidebar_keybind_hints()
        self.app.invalidate()
        if not persist:
            return None
        if unsaved is None:
            unsaved = self._persist_keybind(action, default_key)
        return unsaved

    def reset_keybinds(self, *, persist: bool = True) -> str | None:
        """Reset all customizable keybindings to their built-in defaults."""
        unsaved: str | None = None
        self._unbound_keybinds.clear()
        for action, default_key in KEYBIND_DEFAULTS.items():
            self._keybinds[action] = default_key
            self._bind_custom_action(action)
            if persist and unsaved is None:
                unsaved = self._persist_keybind(action, default_key)
        self._sync_sidebar_keybind_hints()
        self.app.invalidate()
        return unsaved

    def _page_text_editor_focused(self) -> bool:
        """Whether a page or modal has focus inside one of its text editors.

        There Ctrl-D is delete-forward rather than quit, so a page's editor keeps the key it has always taken.
        """
        top = self.app.screens.top
        if top is self.app.screens.base and not top.modal:
            return False
        focused = self.app.focused_widget()
        if not isinstance(focused, TextArea):
            return False
        node: Widget | None = focused
        while node is not None:
            if node is top.widget:
                return True
            node = node.parent
        return False

    def _can_quit(self) -> bool:
        """Whether the quit key leaves the application from wherever focus sits.

        It is held back by a page capturing the next keypress to rebind an action, an update replacing the program
        on disk, and a page or modal whose focused widget is a text editor (where Ctrl-D deletes forward). A
        sidebar, the right panel, a page with non-editor focus, a draft or a running turn does not: leaving still
        confirms first when background sessions are working.
        """
        return self._not_capturing_keybind() and not self._updating and not self._page_text_editor_focused()

    def _sidebar_focused(self) -> bool:
        """Return whether keyboard focus is currently on the workspace/session sidebar."""
        sidebar = getattr(self, "_sidebar", None)
        return sidebar is not None and self.app.focused_widget() is sidebar

    def _side_pane_focused(self) -> bool:
        """Return whether keyboard focus sits inside either the left or right sidebar."""
        return self._sidebar_focused() or self._right_panel_focused()

    def _messages_can_be_walked(self) -> bool:
        """Return whether Alt/Ctrl with Up or Down walk messages addressed to this session.

        No page is open and no follow-up list is waiting for those keys.
        """
        return (
            not self._side_pane_focused()
            and self.app.screens.top.name not in (PAGE_SCREEN, ASK_SCREEN)
            and not self._follow_ups
        )

    def _previous_message(self, event: AnyEvent, host: Host) -> bool:
        """Scroll back to the previous message addressed to this session, before the one at the top of the view."""
        self.view.jump_to_message(-1)
        return True

    def _next_message(self, event: AnyEvent, host: Host) -> bool:
        """Scroll forward to the next message addressed to this session, or to the newest line after the last."""
        self.view.jump_to_message(1)
        return True

    def _follow_ups_listed(self) -> bool:
        """Return whether there are follow-ups to move through, and nothing is on top of them."""
        return (
            not self._side_pane_focused()
            and bool(self._follow_ups)
            and self.app.screens.top.name not in (PAGE_SCREEN, ASK_SCREEN)
        )

    def _follow_up_chosen(self) -> bool:
        """Return whether a follow-up is highlighted, and nothing is on top of the list."""
        return (
            not self._side_pane_focused()
            and self._follow_up_selecting
            and self.app.screens.top.name not in (PAGE_SCREEN, ASK_SCREEN)
        )

    def _follow_up_up(self, event: AnyEvent, host: Host) -> bool:
        """Option-Up: send the highlighted follow-up sooner, or walk into the list to begin."""
        if self._follow_up_selecting:
            self._move_follow_up(-1)
        else:
            self._select_follow_up(-1)
        return True

    def _follow_up_down(self, event: AnyEvent, host: Host) -> bool:
        """Option-Down: send the highlighted follow-up later, or walk into the list to begin."""
        if self._follow_up_selecting:
            self._move_follow_up(1)
        else:
            self._select_follow_up(1)
        return True

    def _follow_up_previous(self, event: AnyEvent, host: Host) -> bool:
        """Highlight the previous follow-up."""
        self._select_follow_up(-1)
        return True

    def _follow_up_next(self, event: AnyEvent, host: Host) -> bool:
        """Highlight the next follow-up; past the last one the highlight leaves the list."""
        self._select_follow_up(1)
        return True

    def _follow_up_edit(self, event: AnyEvent, host: Host) -> bool:
        """Take the highlighted follow-up out of the list and into the composer."""
        return self._edit_follow_up()

    def _follow_up_steer(self, event: AnyEvent, host: Host) -> bool:
        """Send the highlighted follow-up to the running request as steering."""
        self._steer_follow_up()
        return True

    def _follow_up_delete(self, event: AnyEvent, host: Host) -> bool:
        """Remove the highlighted follow-up, so it is never sent."""
        self._delete_follow_up()
        return True

    def _follow_up_done(self, event: AnyEvent, host: Host) -> bool:
        """Let go of the highlighted follow-up."""
        self._deselect_follow_up()
        return True

    def _menu_open(self) -> bool:
        """Return whether the slash-command menu is showing."""
        return (
            not self._side_pane_focused()
            and self.app.screens.top.name not in (PAGE_SCREEN, ASK_SCREEN)
            and self.completions.visible
        )

    def _can_dismiss_side_answer(self) -> bool:
        return (
            not self._side_pane_focused()
            and self.app.screens.top.name not in (PAGE_SCREEN, ASK_SCREEN)
            and not self._menu_open()
            and not self._transcript_scrolled_up()
            and not self.view.has_selection()
            and not self._follow_up_selecting
            and self._has_side_answer()
        )

    def _dismiss_side_answer(self, event: AnyEvent, host: Host) -> bool:
        self._clear_side_answer()
        host.invalidate()
        return True

    def _secondary_active_busy(self) -> bool:
        """Return whether the visible active session is a secondary session with active work."""
        wb = getattr(self, "_workbench", None)
        if wb is None:
            return False
        active = wb.active_session()
        if active is None or active.is_primary_local:
            return False
        if active.is_working or active.is_attention:
            return True
        if active.command_task is not None and not active.command_task.done():
            return True
        return active.side_task is not None and not active.side_task.done()

    def _escaping_a_run(self) -> bool:
        """Return whether Escape means "stop the request" here.

        The key has other jobs, and each of them is answered elsewhere: a panel
        and the question the model is waiting on own Escape while they are up, the
        menu asks for it to dismiss itself, a scrolled transcript takes it as
        "back to the newest line", a highlighted follow-up takes it to let go,
        and a selection belongs to Ctrl-C, which copies. What is left is the case this binding exists for: a turn is in
        flight and Escape has nothing else to do.
        """
        primary_busy = self._busy and self._task is not None and not self._task.done()
        if not (primary_busy or self._secondary_active_busy()):
            return False
        if self._side_pane_focused() or self.app.screens.top.name in (PAGE_SCREEN, ASK_SCREEN):
            return False
        if self._menu_open() or self.view.has_selection() or self._follow_up_selecting:
            return False
        return not self._transcript_scrolled_up()

    def _interrupt_run(self, event: AnyEvent, host: Host) -> bool:
        """Stop the turn that is running, as Ctrl-C does and no more.

        Ctrl-C does more than this — it copies a selection, declines a question,
        closes a panel, and clears a draft — and this is only the part of it a
        reader reaches for while the shell is busy.
        """
        if self._workbench_cancel_active():
            host.invalidate()
            return True
        if not self._busy or self._task is None or self._task.done():
            return False
        if self._foreground_stop is not None:
            self._foreground_stop.set()
        else:
            self._task.cancel()
        host.invalidate()
        return True

    def _transcript_scrolled_up(self) -> bool:
        """Return whether Escape should jump the conversation back to its tail."""
        top = next((screen for screen in reversed(self.app.screens) if screen.interactive), self.app.screens.base)
        return top is self.app.screens.base and self.view.scrolled_up

    def _scroll_end(self, event: AnyEvent, host: Host) -> bool:
        """Follow the newest line again, as the transcript's return badge does."""
        self.view.scroll_end()
        return True

    def _redraw(self, event: AnyEvent, host: Host) -> bool:
        """Repaint the frame, for a terminal that lost its contents."""
        host.refresh()
        return True

    def _scroll_up(self, event: AnyEvent, host: Host) -> bool:
        """Move the transcript one page toward older lines."""
        self.view.scroll_by(-3)
        return True

    def _scroll_down(self, event: AnyEvent, host: Host) -> bool:
        """Move the transcript one page toward newer lines."""
        self.view.scroll_by(3)
        return True

    def _on_base_workbench(self) -> bool:
        if not self._not_capturing_keybind():
            return False
        sidebar = getattr(self, "_sidebar", None)
        if sidebar is not None and getattr(sidebar, "is_renaming", False):
            return False
        top = next((screen for screen in reversed(self.app.screens) if screen.interactive), self.app.screens.base)
        return top is self.app.screens.base and top.name not in (PAGE_SCREEN, ASK_SCREEN)

    def _can_toggle_sidebar_focus(self) -> bool:
        if not self._on_base_workbench() or self._menu_open():
            return False
        if self.app.focused_widget() is self.composer and self.composer._completion_state is not None:
            return False
        return True

    def _toggle_sidebar_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_chord = False
        self._toggle_sidebar()
        return True

    def _toggle_sidebar_focus_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_chord = False
        self._toggle_sidebar_focus()
        return True

    def _toggle_right_panel_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_chord = False
        self._toggle_right_panel()
        return True

    def _focus_right_panel_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_chord = False
        self._focus_right_panel()
        return True

    def _workbench_chord_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event
        self._workbench_chord = True
        prefix = format_keybind(self._keybinds.get("workbench_chord", "ctrl_x"))
        self.flash(
            f"{prefix}: s/\\ sidebar · f focus · r right · y needs you · i focus right · k switch · n new · ! alert · [/] step · c fold · 1-9",
            level="info",
        )
        host.invalidate()
        return True

    def _capture_workbench_chord(self, event: object) -> bool:
        if not getattr(self, "_workbench_chord", False):
            return False
        if not isinstance(event, (KeyEvent, TextEvent)):
            return False
        self._workbench_chord = False
        if not self._on_base_workbench():
            return False
        key = event_key(event)
        is_shift_r = key == "shift_r" or (
            isinstance(event, TextEvent) and event.text == "R" and not (event.control or event.alt or event.meta)
        )
        if key in ("s", "b", "ctrl_x", "\\", "ctrl_backslash"):
            self._toggle_sidebar()
        elif key in ("f", "tab", "backtab"):
            self._focus_sidebar()
        elif is_shift_r or key == "i":
            self._focus_right_panel()
        elif key == "r":
            self._toggle_right_panel()
        elif key == "y":
            self._open_needs_you(toggle=True)
        elif key in ("k", "w"):
            self._workbench_quick_palette()
        elif key == "n":
            self._workbench_new_session()
        elif key in ("!", "a"):
            self._workbench_jump_attention()
        elif key in (",", "[", "left", "p"):
            self._workbench_step_session(-1)
        elif key in (".", "]", "right"):
            self._workbench_step_session(1)
        elif key in ("-", "_"):
            self._workbench_adjust_sidebar(-2)
        elif key in ("=", "+"):
            self._workbench_adjust_sidebar(2)
        elif key == "c":
            self._workbench_collapse_all()
        elif key is not None and len(key) == 1 and "1" <= key <= "9":
            self._workbench_quick_switch(int(key))
        elif key == "escape":
            self.flash("")
        elif key == "ctrl_c":
            self.flash("")
            return False
        else:
            self.flash(f"Unknown Ctrl+X key: {key}", level="info")
        self.app.invalidate()
        return True

    def _new_workbench_session_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_new_session()
        return True

    def _quick_workbench_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_quick_palette()
        return True

    def _jump_attention_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_jump_attention()
        return True

    def _make_switch_workbench(self, ordinal: int) -> Callable[[AnyEvent, Host], bool]:
        def _handler(event: AnyEvent, host: Host) -> bool:
            del event, host
            self._workbench_quick_switch(ordinal)
            return True

        return _handler

    def _prev_workbench_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_step_session(-1)
        return True

    def _next_workbench_cmd(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self._workbench_step_session(1)
        return True

    def _quit(self, event: AnyEvent, host: Host) -> bool:
        """Leave the application, confirming when background runs are active."""
        del event
        if self._workbench_confirm_exit():
            return True
        host.exit()
        return True

    def _attach_image(self, event: AnyEvent, host: Host) -> bool:
        """Attach the clipboard's image to the draft, or say why there is none.

        Ctrl-V rather than the terminal's paste key: an image never reaches the
        program as input, so the shell has to go and look for it.

        Over ``ssh`` there is nothing to look at. The clipboard this process can read is the
        server's, an image the reader copied on their own machine never crosses the
        connection — a terminal carries text, not pictures — and a server rarely has a
        clipboard tool at all. So it does not look, and says so, instead of reporting "no
        image" and sending the reader to copy it again. ``ZETTCODE_CLIPBOARD=system`` is the
        reader saying the server's clipboard is the right one.
        """
        from zettcode.sdk.harnesses import external_backends

        wb = getattr(self, "_workbench", None)
        active = wb.active_session() if wb is not None else None
        external_multimodal = False
        if active is not None and not active.is_primary_local:
            if active.runtime_kind == "external":
                backend = external_backends().get(active.harness_id or "")
                if backend is None or backend.descriptor.capabilities.text_only:
                    self.flash(f"{active.harness_id or 'External'} sessions take text only", level="error")
                    return True
                external_multimodal = True
        elif (choice := self._foreground_choice) is not None:
            backend = external_backends().get(choice.harness)
            if backend is None or backend.descriptor.capabilities.text_only:
                self.flash(f"{choice.title} foreground sessions take text only", level="error")
                return True
            external_multimodal = True
        if copy_route() == "terminal":
            self.transcript.notice(
                "Ctrl-V cannot reach your clipboard over ssh — a terminal carries text, not pictures. "
                "Put the file on the server and refer to it by path, "
                "or set ZETTCODE_CLIPBOARD=system to read this machine's clipboard"
            )
            host.request_layout()
            return True
        try:
            image = read_image()
        except Exception as error:
            # Reading a clipboard is the shell reaching into the desktop, and a desktop can
            # fail in ways no tool list anticipates. The session is the reader's work: a
            # failed paste says what failed and leaves everything else as it was.
            self.transcript.error(f"could not read the clipboard: {describe_error(error)}")
            host.request_layout()
            return True
        target_model = self._active_session_model()
        if image is None:
            self.transcript.notice("no image on the clipboard")
        elif external_multimodal:
            label = self.composer.attach_image(*image)
            self._note = f"attached {label}"
        elif target_model is None:
            # Nothing would take the picture: say what to set up rather than reporting the model's limits. A
            # machine whose plugin offers models has something to pick, so the picker is the instruction.
            self.transcript.error(NO_MODEL_CHOSEN_IMAGE if self.client.models else NO_MODEL_IMAGE)
        elif not target_model.multimodal:
            self.transcript.error(f"{target_model.name} does not take images")
        else:
            label = self.composer.attach_image(*image)
            self._note = f"attached {label}"
        host.request_layout()
        return True

    def _stop_working_command(self, event: AnyEvent, host: Host) -> bool:
        """Enter on an empty draft stops a command that handed over work."""
        if not self.stop_working_command():
            return False
        host.invalidate()
        return True

    def _stopping_work(self) -> bool:
        """Return whether Enter should stop a working command instead of sending an empty draft."""
        return not self._side_pane_focused() and self._command_working and not self.composer.text.strip()

    def _run_on_enter(self) -> bool:
        """Return whether Enter should take the highlighted word and send the draft.

        That is a word that says everything the command needs (a model, a palette, a level): picking
        it is the whole job, so a second Enter to run it would only be the reader asking again.
        """
        if self._side_pane_focused() or self.app.screens.top.name in (PAGE_SCREEN, ASK_SCREEN):
            return False
        item = self.completions.current
        return item is not None and item.final

    def _complete_run(self, event: AnyEvent, host: Host) -> bool:
        """Drop the highlighted word into the draft and send it."""
        item = self.completions.current
        if item is None:
            return False
        self.composer.replace_token(item.value)
        self.composer.submit()
        host.request_layout()
        return True

    def _accept_on_enter(self) -> bool:
        """Return whether Enter should complete the draft instead of running it.

        Completing is only useful while the highlighted candidate differs from
        the word being typed; once that word already spells it, Enter runs the
        draft instead of filling in the same text twice. Right after a command
        and a space nothing has been typed of the second word yet, so the menu
        is only a list of what could follow and Enter runs the command.
        """
        if self._side_pane_focused() or self.app.screens.top.name in (PAGE_SCREEN, ASK_SCREEN):
            return False
        item = self.completions.current
        token = self.composer.text[self.composer.token_start() : self.composer.position]
        return item is not None and not item.final and bool(token) and item.value != token

    def _refresh_completions(self, *, keep_selection: bool = False) -> None:
        """Mirror the composer's slash-command candidates into the menu."""
        cursor_state = (self.composer.text, self.composer.position)
        if getattr(self, "_completions_dismissed_at", None) != cursor_state:
            self._completions_dismissed_at: tuple[str, int] | None = None
        # Nothing is offered over an entry the reader is only walking past: the menu would own
        # Up and Down from then on, and the walk through the history would stop at the first
        # command it met. Editing the entry (or typing from scratch) ends the walk and brings it back.
        candidates = () if self.composer.browsing_history else self.composer.completion_candidates()
        next_footer = self._completion_footer(candidates)
        if candidates == self.completions.items and next_footer == self.completions.footer:
            return
        # The highlight starts on what is in force (a setting the reader is choosing among), so Enter
        # straight after the space asks for no change.
        start = next((index for index, item in enumerate(candidates) if item.current), 0)
        previous = self.completions.current
        if keep_selection and previous is not None:
            start = next((index for index, item in enumerate(candidates) if item.value == previous.value), start)
        self.completions.footer = next_footer
        self.completions.set_items(candidates, selected=start)
        self._sync_preview()
        self.app.request_layout()

    def _completion_footer(self, candidates: Sequence[object]) -> str:
        """Hint that pressing Enter on a bare panel-opening command opens its interactive panel."""
        if not candidates:
            return ""
        match = COMMAND_PREFIX.fullmatch(self.composer.text[: self.composer.token_start()])
        if match is None:
            return ""
        token = self.composer.text[self.composer.token_start() : self.composer.position]
        if token:
            return ""
        command = next((cmd for cmd in self.commands if cmd.name == match.group(1)), None)
        if command is None or "opens a panel" not in command.description:
            return ""
        return f"Enter runs {command.name} (opens panel) · Tab fills subcommand"

    def _menu_command(self) -> Command | None:
        """Return the command whose subcommand menu is open under the cursor, if one is."""
        if not self.completions.visible:
            return None
        match = COMMAND_PREFIX.fullmatch(self.composer.text[: self.composer.token_start()])
        if match is None:
            return None
        return next((command for command in self.commands if command.name == match.group(1)), None)

    def _sync_preview(self) -> None:
        """Show the highlighted word of a menu whose command can preview it, or put things back.

        The word that is already in force is not previewed (it is what is on screen, and a palette the reader
        adjusted would be swapped for the stock one of its name just by opening the menu); neither is anything
        once the menu is gone. Ending a preview restores what the command changed, so closing the menu with
        Escape, typing on, or running the command leaves the choice to the command and nothing behind.
        """
        command = self._menu_command()
        item = self.completions.current
        if command is not None and command.preview is not None and item is not None and not item.current:
            self._previewing = command
            command.preview(item.value)
            return
        if self._previewing is not None:
            previewing, self._previewing = self._previewing, None
            if previewing.preview is not None:
                previewing.preview(None)

    def _complete_next(self, event: AnyEvent, host: Host) -> bool:
        """Highlight the next command."""
        self.completions.move(1)
        self._sync_preview()
        host.invalidate()
        return True

    def _complete_previous(self, event: AnyEvent, host: Host) -> bool:
        """Highlight the previous command."""
        self.completions.move(-1)
        self._sync_preview()
        host.invalidate()
        return True

    def _complete_accept(self, event: AnyEvent, host: Host) -> bool:
        """Drop the highlighted command into the composer and close the menu."""
        item = self.completions.current
        if item is None:
            return False
        # The trailing space is what closes the menu: the draft is no longer a
        # bare command token, so the next Enter runs the command.
        self.composer.replace_token(item.value, suffix=" ")
        host.request_layout()
        return True

    def _dismiss_completions(self) -> None:
        """Hide the menu and restore anything it was previewing."""
        self.completions.set_items(())
        self._sync_preview()
        self.app.request_layout()

    def _complete_dismiss(self, _event: AnyEvent, _host: Host) -> bool:
        """Hide the menu until the draft changes again."""
        self._completions_dismissed_at = (self.composer.text, self.composer.position)
        self._dismiss_completions()
        return True

    def _interrupt(self, event: AnyEvent, host: Host) -> bool:
        """Copy a selection, otherwise stop the running turn or clear the draft."""
        if self.view.copy_selection(host):
            return True
        # A question the model is waiting on is answered or declined here: Ctrl-C
        # means the same thing Escape does on that panel, never a silent close
        # that would leave the tool call suspended.
        if self._asks:
            self._cancel_ask(self._asks[0])
            host.invalidate()
            return True
        # The page, not the layer that happens to paint last: a toast is paint-only
        # and sits above a panel without taking input, so reading `top` here sent
        # Ctrl-C over an open approval to the generic stop path instead of denying.
        page = next((layer for layer in reversed(self.app.screens) if layer.interactive), None)
        if page is not None and page.name in (PAGE_SCREEN, ASK_SCREEN):
            if page.widget.interrupt():
                host.invalidate()
                return True
            if page.name == PAGE_SCREEN:
                self.close_page()
                host.invalidate()
                return True
        if self._right_panel_focused():
            focused = self.app.focused_widget()
            if focused is not None and focused.interrupt():
                host.invalidate()
                return True
        if self._workbench_cancel_active():
            host.invalidate()
            return True
        if self._busy and self._task is not None and not self._task.done():
            if self._foreground_stop is not None:
                self._foreground_stop.set()
            else:
                self._task.cancel()
        elif not self._interrupt_side_question() and not self._interrupt_background_commands():
            if self.composer.text:
                self.composer.clear()
        host.invalidate()
        return True

    def _toggle_thinking(self, event: AnyEvent, host: Host) -> bool:
        """Show or hide the newest reasoning block."""
        if self.transcript.toggle_latest_thinking():
            host.invalidate()
        return True

    def _toggle_tool_display(self, event: AnyEvent, host: Host) -> bool:
        """Fold or expand tool call bodies across the transcript."""
        top = next((layer for layer in reversed(self.app.screens) if layer.interactive), None)
        if top is not None and top.name in (PAGE_SCREEN, ASK_SCREEN):
            return False
        mode = self.transcript.toggle_tool_display()
        if self._primary_transcript is not self.transcript:
            self._primary_transcript.set_tool_display(mode)
        self.flash(
            "Tools folded — Ctrl+O to expand" if mode is ToolDisplayMode.COMPACT else "Tools expanded — Ctrl+O to fold"
        )
        host.invalidate()
        return True

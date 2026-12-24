"""Configurable terminal key bindings: catalog, normalization, and display formatting.

Each customizable action has a canonical name (matching both the ``[keybinds]`` table in
``config.toml`` and the TUI command registry), a default canonical key spelling, and a short
description shown by ``/keybinds`` and ``/help``.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

_SEPARATORS = re.compile(r"[-+\s_]+")

_ALIASES: dict[str, str] = {
    "shift_tab": "backtab",
    "btab": "backtab",
    "esc": "escape",
    "return": "enter",
    "ret": "enter",
    "del": "delete",
    "bs": "backspace",
    "pgup": "page_up",
    "pgdn": "page_down",
    "←": "left",
    "→": "right",
    "↑": "up",
    "↓": "down",
    "ctrl_\\": "ctrl_backslash",
    "ctrl_bslash": "ctrl_backslash",
    "none": "",
    "off": "",
    "unbound": "",
}

_MODIFIER_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "ctl": "ctrl",
    "c": "ctrl",
    "⌃": "ctrl",
    "^": "ctrl",
    "option": "alt",
    "opt": "alt",
    "m": "alt",
    "⌥": "alt",
    "⇧": "shift",
    "cmd": "meta",
    "command": "meta",
    "super": "meta",
    "win": "meta",
    "⌘": "meta",
}

#: Leading single-character modifier symbols that can appear glued together (e.g. ``⌥⌘S``, ``^⇧←``).
_COMPACT_MODIFIER_PREFIX: dict[str, str] = {
    "⌃": "ctrl",
    "^": "ctrl",
    "⌥": "alt",
    "⇧": "shift",
    "⌘": "meta",
}

_MODIFIER_ORDER = ("ctrl", "alt", "shift", "meta")

_DISPLAY_SPECIAL: dict[str, str] = {
    "backtab": "Shift+Tab",
    "ctrl_backslash": "Ctrl+\\",
    "escape": "Esc",
    "enter": "Enter",
    "tab": "Tab",
    "backspace": "Backspace",
    "delete": "Del",
    "space": "Space",
    "page_up": "PgUp",
    "page_down": "PgDn",
    "up": "↑",
    "down": "↓",
    "left": "←",
    "right": "→",
}

_NAMED_KEYS = frozenset(
    {
        "backtab",
        "tab",
        "enter",
        "escape",
        "backspace",
        "delete",
        "insert",
        "home",
        "end",
        "page_up",
        "page_down",
        "up",
        "down",
        "left",
        "right",
        "space",
        "backslash",
        "rbracket",
        "underscore",
        *(f"f{n}" for n in range(1, 13)),
    }
)

#: Keys owned by the composer / Readline / core shell that global workbench/shell keybinds must never shadow.
RESERVED_KEYBINDS: frozenset[str] = frozenset(
    {
        "enter",
        "escape",
        "tab",
        "backspace",
        "delete",
        "insert",
        "home",
        "end",
        "page_up",
        "page_down",
        "up",
        "down",
        "left",
        "right",
        "space",
        # Readline & core terminal editing / process signals (``ctrl_d`` is not here: it is the quit action's
        # default, and a global binding wins before any widget reads it).
        "ctrl_a",
        "ctrl_b",
        "ctrl_c",
        "ctrl_e",
        "ctrl_f",
        "ctrl_h",
        "ctrl_i",
        "ctrl_j",
        "ctrl_k",
        "ctrl_m",
        "ctrl_n",
        "ctrl_p",
        "ctrl_u",
        "ctrl_w",
        "ctrl_y",
    }
)


@dataclass(frozen=True, slots=True)
class KeybindSpec:
    """One customizable terminal shortcut."""

    action: str
    default: str
    label: str
    description: str
    group: str
    #: Key that follows the workbench chord (``Ctrl+X``) for this action, when it has one.
    chord: str = ""


KEYBIND_SPECS: tuple[KeybindSpec, ...] = (
    KeybindSpec(
        "toggle_sidebar",
        "ctrl_backslash",
        "Toggle sidebar",
        "Show or hide the workspace and session sidebar",
        "Workbench",
    ),
    KeybindSpec(
        "toggle_sidebar_focus",
        "backtab",
        "Focus sidebar / composer",
        "Move keyboard focus between the sidebar and composer",
        "Workbench",
    ),
    KeybindSpec(
        "workbench_chord",
        "ctrl_x",
        "Workbench chord prefix",
        "Prefix for two-key workbench shortcuts (s/f/r/i/k/n/!/[/]/c/1-9)",
        "Workbench",
    ),
    KeybindSpec(
        "toggle_right_panel",
        "",
        "Toggle right panel",
        "Show or hide the plugin right sidebar panel (also via chord + r)",
        "Workbench",
        chord="r",
    ),
    KeybindSpec(
        "focus_right_panel",
        "",
        "Focus right panel",
        "Move focus between the right panel and composer (also via chord + i)",
        "Workbench",
        chord="i",
    ),
    KeybindSpec(
        "quick_workbench",
        "",
        "Quick session switcher",
        "Direct key for the cross-workspace switcher (also via chord + k)",
        "Workbench",
        chord="k",
    ),
    KeybindSpec(
        "new_workbench_session",
        "",
        "New session",
        "Direct key to start a draft session (also via chord + n)",
        "Workbench",
        chord="n",
    ),
    KeybindSpec(
        "jump_attention_session",
        "",
        "Next alert / unread",
        "Direct key to jump to the next alert or unread session (also via chord + !)",
        "Workbench",
        chord="!",
    ),
    KeybindSpec(
        "prev_workbench_session",
        "",
        "Previous session",
        "Direct key for the previous session (also via chord + [)",
        "Workbench",
        chord="[",
    ),
    KeybindSpec(
        "next_workbench_session",
        "",
        "Next session",
        "Direct key for the next session (also via chord + ])",
        "Workbench",
        chord="]",
    ),
    KeybindSpec(
        "toggle_thinking",
        "ctrl_t",
        "Toggle thinking",
        "Expand or collapse the latest reasoning block",
        "Shell",
    ),
    KeybindSpec(
        "toggle_tool_display",
        "ctrl_o",
        "Toggle tool details",
        "Fold or expand tool call outputs in the transcript",
        "Shell",
    ),
    KeybindSpec(
        "attach_image",
        "ctrl_v",
        "Attach clipboard image",
        "Paste an image from the system clipboard into the prompt",
        "Shell",
    ),
    KeybindSpec(
        "redraw",
        "ctrl_l",
        "Redraw screen",
        "Force a full terminal repaint",
        "Shell",
    ),
    KeybindSpec(
        "quit",
        "ctrl_d",
        "Quit",
        "Leave ZettCode from any focused pane",
        "Shell",
    ),
)

KEYBIND_SPECS_BY_ACTION: dict[str, KeybindSpec] = {spec.action: spec for spec in KEYBIND_SPECS}
KEYBIND_DEFAULTS: dict[str, str] = {spec.action: spec.default for spec in KEYBIND_SPECS}
KEYBIND_KEYS: frozenset[str] = frozenset(KEYBIND_DEFAULTS)


def is_explicit_unbind(raw: str) -> bool:
    """Return whether ``raw`` spells an explicit unbind rather than an absent/default value."""
    return raw.strip().lower() in ("none", "off", "unbound")


def normalize_keybind(raw: str) -> str:
    """Normalize a user-written keybinding string into the TUI's canonical key id.

    Accepts spellings such as ``"Ctrl+B"``, ``"Option+Cmd+S"``, ``"Ctrl+Option+Shift+←"``,
    ``"⌥⌘K"``, ``"ctrl-\\"``, ``"Shift+Tab"``, ``"F2"``, or ``"none"`` / ``""`` to unbind.

    Raises:
        ValueError: When ``raw`` cannot be parsed as a valid key binding.
    """
    cleaned = raw.strip().lower()
    if not cleaned:
        return ""
    if cleaned in _ALIASES:
        return _ALIASES[cleaned]

    # Expand glued leading modifier symbols (e.g. ``⌥⌘s`` -> ``alt+meta+s``, ``⌥⌘-`` -> ``alt+meta+-``).
    leading_mods: list[str] = []
    while len(cleaned) > 1 and cleaned[0] in _COMPACT_MODIFIER_PREFIX:
        leading_mods.append(_COMPACT_MODIFIER_PREFIX[cleaned[0]])
        rest = cleaned[1:]
        while len(rest) > 1 and rest[0] in "+-_ ":
            rest = rest[1:]
        cleaned = rest
    if leading_mods:
        cleaned = "+".join([*leading_mods, cleaned])

    # Preserve literal separator characters when written as the final key (e.g. ``ctrl+-``, ``ctrl -``, ``alt++``).
    if cleaned.endswith(("+-", "--", "_-", " -")):
        prefix_part, key_part = cleaned[:-1], "-"
    elif cleaned.endswith(("++", "-+", "_+", " +")):
        prefix_part, key_part = cleaned[:-1], "+"
    elif cleaned.endswith(("+_", "-_", "__", " _")):
        prefix_part, key_part = cleaned[:-1], "_"
    else:
        prefix_part, key_part = cleaned, ""

    tokens = [part for part in _SEPARATORS.split(prefix_part) if part]
    if key_part:
        tokens.append(key_part)
    if len(tokens) >= 2 and tokens[-2] == "page" and tokens[-1] in ("up", "down"):
        tokens[-2:] = [f"page_{tokens[-1]}"]
    if not tokens:
        return ""

    raw_base = tokens[-1]
    raw_mods = tokens[:-1]
    base = _ALIASES.get(raw_base, raw_base)

    mods: set[str] = set()
    for mod in raw_mods:
        canonical = _MODIFIER_ALIASES.get(mod, mod)
        if canonical not in _MODIFIER_ORDER:
            raise ValueError(f"Unknown key modifier {mod!r} in {raw!r}")
        mods.add(canonical)

    # Fold ``backtab`` with extra modifiers (e.g. ``ctrl_backtab``) into ``ctrl_shift_tab``.
    if base == "backtab" and mods:
        mods.add("shift")
        base = "tab"

    # The TUI keymap names Ctrl+punctuation by the legacy control key it sends
    # (``ctrl_rbracket``), but Alt/Meta+punctuation by the character itself (``alt_]``),
    # matching what InputDecoder and key_id produce.
    ctrl_named = "ctrl" in mods
    if base in ("\\", "backslash"):
        base = "backslash" if ctrl_named else "\\"
    elif base in ("]", "rbracket"):
        base = "rbracket" if ctrl_named else "]"
    elif base in ("_", "underscore"):
        base = "underscore" if ctrl_named else "_"

    if base == "tab" and mods == {"shift"}:
        return "backtab"

    if not mods and base not in _NAMED_KEYS and len(base) != 1:
        raise ValueError(f"Unknown key name {raw!r}")
    if mods and base not in _NAMED_KEYS and len(base) != 1:
        raise ValueError(f"Unknown key name {base!r} in {raw!r}")

    ordered_mods = [m for m in _MODIFIER_ORDER if m in mods]
    result = "_".join([*ordered_mods, base]) if ordered_mods else base
    result = _ALIASES.get(result, result)
    validate_keybind(result)
    return result


def validate_keybind(canonical: str) -> None:
    """Reject global bindings that would hijack plain typing or Readline / core composer keys."""
    if not canonical:
        return
    if canonical in RESERVED_KEYBINDS:
        raise ValueError(f"{format_keybind(canonical)} is reserved for composer editing or core terminal controls")
    is_fkey = canonical.startswith("f") and canonical[1:].isdigit() and 1 <= int(canonical[1:]) <= 12
    has_modifier = any(canonical.startswith(f"{mod}_") for mod in _MODIFIER_ORDER)
    if not has_modifier and not is_fkey and canonical != "backtab":
        raise ValueError(
            f"Global shortcut {canonical!r} must include a modifier (Ctrl/Alt/Cmd), be an F-key, or Shift+Tab"
        )
    # Shift alone on a single printable character (e.g. Shift+A) is normal typing, not a global shortcut.
    if canonical.startswith("shift_"):
        tail = canonical[6:]
        if len(tail) == 1:
            raise ValueError(
                f"{format_keybind(canonical)} is reserved for typing; combine Shift with Ctrl, Option/Alt, or Cmd"
            )


def format_keybind(canonical: str, *, macos: bool | None = None) -> str:
    """Format a canonical key id (e.g. ``"ctrl_backslash"``) for UI display (``"Ctrl+\\"``).

    On macOS the physical modifier names are used: Option for ``alt`` and Cmd for ``meta``.
    """
    if not canonical:
        return "(unbound)"
    if canonical in _DISPLAY_SPECIAL:
        return _DISPLAY_SPECIAL[canonical]
    is_macos = sys.platform == "darwin" if macos is None else macos
    labels = {
        "ctrl": "Ctrl",
        "alt": "Option" if is_macos else "Alt",
        "shift": "Shift",
        "meta": "Cmd" if is_macos else "Meta",
    }
    parts = canonical.split("_")
    mods: list[str] = []
    idx = 0
    while idx < len(parts) - 1 and parts[idx] in _MODIFIER_ORDER:
        mods.append(labels[parts[idx]])
        idx += 1
    tail = "_".join(parts[idx:])
    if tail == "backslash":
        key_label = "\\"
    elif tail == "rbracket":
        key_label = "]"
    elif tail == "underscore":
        key_label = "_"
    elif tail in _DISPLAY_SPECIAL:
        key_label = _DISPLAY_SPECIAL[tail]
    elif len(tail) == 1 and tail.isalpha():
        key_label = tail.upper()
    elif tail.startswith("f") and tail[1:].isdigit():
        key_label = tail.upper()
    else:
        key_label = tail
    return "+".join([*mods, key_label]) if mods else key_label


def format_keybind_keys(keys: Sequence[str], *, macos: bool | None = None) -> str:
    """Format every effective key of one action, or ``"(unbound)"`` when it has none."""
    labels = [format_keybind(key, macos=macos) for key in keys if key]
    return " / ".join(dict.fromkeys(labels)) if labels else "(unbound)"


def effective_keybinds(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the complete action-to-key mapping with user overrides overlaid onto defaults."""
    resolved = dict(KEYBIND_DEFAULTS)
    if overrides:
        for action, key in overrides.items():
            if action in resolved:
                resolved[action] = normalize_keybind(key)
    return resolved

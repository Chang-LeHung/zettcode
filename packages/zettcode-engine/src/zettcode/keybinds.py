"""Configurable terminal key bindings: catalog, normalization, and display formatting.

Each customizable action has a canonical name (matching both the ``[keybinds]`` table in
``config.toml`` and the TUI command registry), a default canonical key spelling, and a short
description shown by ``/keybinds`` and ``/help``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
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
    "option": "alt",
    "opt": "alt",
    "m": "alt",
    "cmd": "meta",
    "super": "meta",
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
        # Readline & core terminal editing / process signals
        "ctrl_a",
        "ctrl_b",
        "ctrl_c",
        "ctrl_d",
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
        "Prefix for two-key workbench shortcuts (s/f/k/n/!/[/]/c/1-9)",
        "Workbench",
    ),
    KeybindSpec(
        "quick_workbench",
        "",
        "Quick session switcher",
        "Direct key for the cross-workspace switcher (also via chord + k)",
        "Workbench",
    ),
    KeybindSpec(
        "new_workbench_session",
        "",
        "New session",
        "Direct key to start a draft session (also via chord + n)",
        "Workbench",
    ),
    KeybindSpec(
        "jump_attention_session",
        "",
        "Next alert / unread",
        "Direct key to jump to the next alert or unread session (also via chord + !)",
        "Workbench",
    ),
    KeybindSpec(
        "prev_workbench_session",
        "",
        "Previous session",
        "Direct key for the previous session (also via chord + [)",
        "Workbench",
    ),
    KeybindSpec(
        "next_workbench_session",
        "",
        "Next session",
        "Direct key for the next session (also via chord + ])",
        "Workbench",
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
)

KEYBIND_SPECS_BY_ACTION: dict[str, KeybindSpec] = {spec.action: spec for spec in KEYBIND_SPECS}
KEYBIND_DEFAULTS: dict[str, str] = {spec.action: spec.default for spec in KEYBIND_SPECS}
KEYBIND_KEYS: frozenset[str] = frozenset(KEYBIND_DEFAULTS)


def normalize_keybind(raw: str) -> str:
    """Normalize a user-written keybinding string into the TUI's canonical key id.

    Accepts spellings such as ``"Ctrl+B"``, ``"ctrl-\\"``, ``"Shift+Tab"``, ``"Alt+K"``,
    ``"F2"``, or ``"none"`` / ``""`` to unbind an action.

    Raises:
        ValueError: When ``raw`` cannot be parsed as a valid key binding.
    """
    cleaned = raw.strip().lower()
    if not cleaned:
        return ""
    if cleaned in _ALIASES:
        return _ALIASES[cleaned]

    # Preserve literal separator characters when written as the final key (e.g. ``ctrl+-``, ``alt++``, ``ctrl+_``).
    if cleaned.endswith(("+-", "--", "_-")):
        prefix_part, key_part = cleaned[:-1], "-"
    elif cleaned.endswith(("++", "-+", "_+")):
        prefix_part, key_part = cleaned[:-1], "+"
    elif cleaned.endswith(("+_", "-_", "__")):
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
    if base == "\\":
        base = "backslash"
    elif base == "]":
        base = "rbracket"
    elif base == "_":
        base = "underscore"

    mods: set[str] = set()
    for mod in raw_mods:
        canonical = _MODIFIER_ALIASES.get(mod, mod)
        if canonical not in _MODIFIER_ORDER:
            raise ValueError(f"Unknown key modifier {mod!r} in {raw!r}")
        mods.add(canonical)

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
        raise ValueError(f"Global shortcut {canonical!r} must include a modifier (Ctrl/Alt), be an F-key, or Shift+Tab")


def format_keybind(canonical: str) -> str:
    """Format a canonical key id (e.g. ``"ctrl_backslash"``) for UI display (``"Ctrl+\\"``)."""
    if not canonical:
        return "(unbound)"
    if canonical in _DISPLAY_SPECIAL:
        return _DISPLAY_SPECIAL[canonical]
    parts = canonical.split("_")
    mods: list[str] = []
    idx = 0
    while idx < len(parts) - 1 and parts[idx] in _MODIFIER_ORDER:
        mods.append(parts[idx].capitalize())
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


def effective_keybinds(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the complete action-to-key mapping with user overrides overlaid onto defaults."""
    resolved = dict(KEYBIND_DEFAULTS)
    if overrides:
        for action, key in overrides.items():
            if action in resolved:
                resolved[action] = normalize_keybind(key)
    return resolved

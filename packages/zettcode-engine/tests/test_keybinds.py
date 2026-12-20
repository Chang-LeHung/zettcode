"""Tests for configurable terminal keybindings: parsing, formatting, config loading, and TOML edits."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.config import load_config
from zettcode.config_edit import remove_keybind, set_keybind
from zettcode.keybinds import (
    KEYBIND_DEFAULTS,
    effective_keybinds,
    format_keybind,
    format_keybind_keys,
    normalize_keybind,
)


def test_normalize_and_format_keybinds() -> None:
    assert normalize_keybind("Ctrl+G") == "ctrl_g"
    assert normalize_keybind("ctrl-\\") == "ctrl_backslash"
    assert normalize_keybind("ctrl-]") == "ctrl_rbracket"
    assert normalize_keybind("ctrl-_") == "ctrl_underscore"
    assert normalize_keybind("alt+[") == "alt_["
    assert normalize_keybind("alt+]") == "alt_]"
    assert normalize_keybind("alt+\\") == "alt_\\"
    assert normalize_keybind("alt+_") == "alt__"
    assert normalize_keybind("alt+,") == "alt_,"
    assert normalize_keybind("alt+.") == "alt_."
    assert normalize_keybind("Shift+Tab") == "backtab"
    assert normalize_keybind("Option+K") == "alt_k"
    assert normalize_keybind("Cmd+K") == "meta_k"
    assert normalize_keybind("cmd+[") == "meta_["
    assert normalize_keybind("Command+]") == "meta_]"
    assert normalize_keybind("F2") == "f2"
    assert normalize_keybind("none") == ""
    assert normalize_keybind("") == ""

    assert format_keybind("ctrl_g", macos=False) == "Ctrl+G"
    assert format_keybind("ctrl_backslash", macos=False) == "Ctrl+\\"
    assert format_keybind("ctrl_rbracket", macos=False) == "Ctrl+]"
    assert format_keybind("ctrl_underscore", macos=False) == "Ctrl+_"
    assert format_keybind("alt_[", macos=False) == "Alt+["
    assert format_keybind("alt_]", macos=False) == "Alt+]"
    assert format_keybind("alt_\\", macos=False) == "Alt+\\"
    assert format_keybind("alt__", macos=False) == "Alt+_"
    assert format_keybind("alt_[", macos=True) == "Option+["
    assert format_keybind("meta_[", macos=True) == "Cmd+["
    assert format_keybind("meta_1", macos=True) == "Cmd+1"
    assert format_keybind("meta_1", macos=False) == "Meta+1"
    assert format_keybind("backtab", macos=False) == "Shift+Tab"
    assert format_keybind("alt_k", macos=False) == "Alt+K"
    assert format_keybind("f2", macos=False) == "F2"
    assert format_keybind("", macos=False) == "(unbound)"
    assert format_keybind_keys(("alt_[", "meta_["), macos=True) == "Option+[ / Cmd+["
    assert format_keybind_keys((), macos=True) == "(unbound)"

    # Complex multi-modifier shortcuts (Option+Cmd, Ctrl+Option+Shift+Cmd, compact symbols, punctuation)
    assert normalize_keybind("Option+Cmd+S") == "alt_meta_s"
    assert normalize_keybind("Cmd+Option+S") == "alt_meta_s"
    assert normalize_keybind("⌥⌘S") == "alt_meta_s"
    assert normalize_keybind("Ctrl+Option+Shift+Cmd+K") == "ctrl_alt_shift_meta_k"
    assert normalize_keybind("^⇧←") == "ctrl_shift_left"
    assert normalize_keybind("Option+Cmd+-") == "alt_meta_-"
    assert normalize_keybind("⌥⌘-") == "alt_meta_-"
    assert normalize_keybind("⌥⌘+") == "alt_meta_+"
    assert normalize_keybind("⌥⌘_") == "alt_meta__"
    assert normalize_keybind("^-") == "ctrl_-"
    assert normalize_keybind("^+") == "ctrl_+"
    assert normalize_keybind("^_") == "ctrl_underscore"
    assert normalize_keybind("Ctrl -") == "ctrl_-"
    assert normalize_keybind("Ctrl + -") == "ctrl_-"
    assert normalize_keybind("Ctrl +") == "ctrl_+"
    assert normalize_keybind("Ctrl _") == "ctrl_underscore"
    assert normalize_keybind("Ctrl+Option++") == "ctrl_alt_+"
    assert normalize_keybind("Ctrl+Option+]") == "ctrl_alt_rbracket"
    assert normalize_keybind("Ctrl+Shift+Tab") == "ctrl_shift_tab"
    assert normalize_keybind("ctrl_backtab") == "ctrl_shift_tab"
    assert normalize_keybind("Shift+Left") == "shift_left"
    assert normalize_keybind("Shift+F1") == "shift_f1"
    assert format_keybind("alt_meta_s", macos=True) == "Option+Cmd+S"
    assert format_keybind("alt_meta_s", macos=False) == "Alt+Meta+S"
    assert format_keybind("ctrl_alt_shift_meta_left", macos=True) == "Ctrl+Option+Shift+Cmd+←"
    assert format_keybind("alt_meta_-", macos=True) == "Option+Cmd+-"

    with pytest.raises(ValueError):
        normalize_keybind("bogusmod+k")
    with pytest.raises(ValueError):
        normalize_keybind("notakey")
    # Reject bare printable characters, plain Shift+<char> typing, and Readline / composer keys.
    for forbidden in ("j", "Shift+A", "shift_1", "ctrl+b", "ctrl+k", "ctrl+a", "ctrl+c", "enter", "escape", "tab"):
        with pytest.raises(ValueError):
            normalize_keybind(forbidden)


def test_load_config_reads_and_validates_keybinds(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[[models]]\nmodel = "gpt-5"\ntoken = "k"\n\n'
        '[keybinds]\ntoggle_sidebar = "Ctrl+G"\nworkbench_chord = "F2"\nattach_image = "none"\n',
        encoding="utf-8",
    )
    loaded = load_config(tmp_path, path=cfg)
    assert loaded.keybinds["toggle_sidebar"] == "ctrl_g"
    assert loaded.keybinds["workbench_chord"] == "f2"
    assert loaded.keybinds["attach_image"] == ""

    resolved = effective_keybinds(loaded.keybinds)
    assert resolved["toggle_sidebar"] == "ctrl_g"
    assert resolved["toggle_thinking"] == KEYBIND_DEFAULTS["toggle_thinking"]


def test_load_config_rejects_unknown_keybind_action(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[[models]]\nmodel = "gpt-5"\ntoken = "k"\n\n[keybinds]\nno_such_action = "ctrl+g"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="no_such_action"):
        load_config(tmp_path, path=cfg)


def test_set_keybind_edits_config_safely(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    initial = '[[models]]\nmodel = "gpt-5"\ntoken = "k"\n'
    updated = set_keybind(initial, "toggle_sidebar", "ctrl_g", where=cfg)
    assert "[keybinds]" in updated
    assert 'toggle_sidebar = "ctrl_g"' in updated
    updated_again = set_keybind(updated, "toggle_sidebar", "f2", where=cfg)
    assert 'toggle_sidebar = "f2"' in updated_again
    assert "ctrl_g" not in updated_again


def test_load_config_treats_only_none_as_explicit_unbind(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[[models]]\nmodel = "gpt-5"\ntoken = "k"\n\n'
        '[keybinds]\nprev_workbench_session = ""\nnext_workbench_session = "none"\n',
        encoding="utf-8",
    )
    loaded = load_config(tmp_path, path=cfg)
    assert loaded.keybinds["prev_workbench_session"] == ""
    assert loaded.keybinds["next_workbench_session"] == ""
    assert loaded.keybinds_unbound == frozenset({"next_workbench_session"})


def test_remove_keybind_deletes_only_that_entry(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    initial = (
        '[[models]]\nmodel = "gpt-5"\ntoken = "k"\n\n'
        '[keybinds]\nprev_workbench_session = ""\ntoggle_sidebar = "f2"\n\n[ui]\ntheme = "nord"\n'
    )
    updated = remove_keybind(initial, "prev_workbench_session", where=cfg)
    assert "prev_workbench_session" not in updated
    assert 'toggle_sidebar = "f2"' in updated
    assert 'theme = "nord"' in updated
    assert remove_keybind(updated, "prev_workbench_session", where=cfg) == updated

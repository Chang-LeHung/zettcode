"""Tests for configurable terminal keybindings: parsing, formatting, config loading, and TOML edits."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.config import load_config
from zettcode.config_edit import set_keybind
from zettcode.keybinds import KEYBIND_DEFAULTS, effective_keybinds, format_keybind, normalize_keybind


def test_normalize_and_format_keybinds() -> None:
    assert normalize_keybind("Ctrl+G") == "ctrl_g"
    assert normalize_keybind("ctrl-\\") == "ctrl_backslash"
    assert normalize_keybind("ctrl-]") == "ctrl_rbracket"
    assert normalize_keybind("ctrl-_") == "ctrl_underscore"
    assert normalize_keybind("Shift+Tab") == "backtab"
    assert normalize_keybind("Option+K") == "alt_k"
    assert normalize_keybind("F2") == "f2"
    assert normalize_keybind("none") == ""
    assert normalize_keybind("") == ""

    assert format_keybind("ctrl_g") == "Ctrl+G"
    assert format_keybind("ctrl_backslash") == "Ctrl+\\"
    assert format_keybind("ctrl_rbracket") == "Ctrl+]"
    assert format_keybind("ctrl_underscore") == "Ctrl+_"
    assert format_keybind("backtab") == "Shift+Tab"
    assert format_keybind("alt_k") == "Alt+K"
    assert format_keybind("f2") == "F2"
    assert format_keybind("") == "(unbound)"

    with pytest.raises(ValueError):
        normalize_keybind("bogusmod+k")
    with pytest.raises(ValueError):
        normalize_keybind("notakey")
    # Reject bare printable characters and Readline / composer keys.
    for forbidden in ("j", "ctrl+b", "ctrl+k", "ctrl+a", "ctrl+c", "enter", "escape", "tab"):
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

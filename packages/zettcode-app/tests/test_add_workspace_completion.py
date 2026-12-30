"""Tests for directory prefix completion in ``InputPage`` and Add Workspace modal."""

from __future__ import annotations

from pathlib import Path

from zettcode.app.ui.widgets.input_page import DirectoryCompleter, InputPage
from zettcode.tui import KeyEvent
from zettcode.tui.testing import Harness


def test_directory_completer_suggests_matching_prefixes_and_home_expansion(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    (home / "projects" / "alpha").mkdir(parents=True)
    (home / "projects" / "beta").mkdir(parents=True)
    (home / "notes.txt").write_text("file, not dir", encoding="utf-8")
    (home / ".hidden").mkdir()
    (work / "api").mkdir(parents=True)
    (work / "app").mkdir(parents=True)
    (work / "README.md").write_text("doc", encoding="utf-8")

    completer = DirectoryCompleter(cwd=work, home=home)

    # Empty input suggests immediate subdirectories of cwd (skipping files and dotfiles).
    empty_items = completer("", 0)
    assert [item.value for item in empty_items] == ["api/", "app/"]

    # Prefix filtering matches case-insensitively and preserves prefix.
    prefixed = completer("ap", 2)
    assert [item.value for item in prefixed] == ["api/", "app/"]

    # Tilde expansion lists home subdirectories with ~/ prefix and drills down.
    tilde_items = completer("~/", 2)
    assert [item.value for item in tilde_items] == ["~/projects/"]
    nested = completer("~/projects/a", len("~/projects/a"))
    assert [item.value for item in nested] == ["~/projects/alpha/"]

    # Dotfiles and ./ ../ appear only when prefix explicitly starts with '.'.
    hidden = completer("~/.", 3)
    assert [item.value for item in hidden] == ["~/./", "~/../", "~/.hidden/"]
    assert [item.value for item in completer("~/.h", 4)] == ["~/.hidden/"]


def test_input_page_tab_completes_directory_and_up_down_selects(tmp_path: Path) -> None:
    (tmp_path / "alpha" / "nested").mkdir(parents=True)
    (tmp_path / "beta").mkdir()

    submitted: list[str] = []
    page = InputPage(
        "Add workspace directory",
        placeholder="/path/to/project",
        on_submit=lambda value: submitted.append(value) or None,
        on_cancel=lambda: None,
        completer=DirectoryCompleter(cwd=tmp_path, home=tmp_path),
    )
    h = Harness(page, width=70, height=12)
    h.focus(page.answer)

    frame = h.render().text
    assert "alpha/" in frame and "beta/" in frame

    # Down moves to beta/, Tab completes it into the editor, Enter submits.
    h.dispatch(KeyEvent(key="down"))
    h.dispatch(KeyEvent(key="tab"))
    assert page.text == "beta/"
    h.dispatch(KeyEvent(key="enter"))
    assert submitted == ["beta/"]


def test_input_page_relayouts_when_suggestions_appear_after_opening_empty(tmp_path: Path):
    empty = tmp_path / "empty"
    empty.mkdir()
    parent_sibling = tmp_path / "sibling"
    parent_sibling.mkdir()

    page = InputPage(
        "Add workspace directory",
        on_submit=lambda _v: None,
        on_cancel=lambda: None,
        completer=DirectoryCompleter(cwd=empty),
    )
    h = Harness(page, width=70, height=13)
    h.render()
    assert page._popup is not None
    assert page._popup.rect.height == 0

    # Typing "../" produces directory suggestions and triggers relayout so the popup renders.
    for ch in "../":
        h.write(ch)
    frame = h.render().text
    assert page._popup.rect.height > 0
    assert "sibling/" in frame


def test_input_page_with_initial_text_and_dot_directory_completion(tmp_path: Path):
    (tmp_path / "alpha").mkdir()
    completer = DirectoryCompleter(cwd=tmp_path, home=tmp_path)

    # Constructing InputPage with initial text and a completer must not crash before super().__init__.
    page = InputPage(
        "Add workspace directory",
        initial="~",
        on_submit=lambda _v: None,
        on_cancel=lambda: None,
        completer=completer,
    )
    assert page.text == "~"
    assert page._popup is not None
    assert [item.value for item in page._popup.items] == ["~/alpha/"]

    # Completing "." and ".." synthesizes "./" and "../".
    dot_values = [item.value for item in completer(".", 1)]
    assert dot_values[:2] == ["./", "../"]
    dotdot_values = [item.value for item in completer("..", 2)]
    assert dotdot_values == ["../"]

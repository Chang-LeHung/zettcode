"""Tests for startup degraded-color notices in the terminal shell."""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path

import pytest

from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.ui import ZettCodeApp
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.plugin_api.entries import EntryKind, NoticeLevel, TextEntry
from zettcode.presenters.presenters import NoticePresenter
from zettcode.tui import DARK, ColorDepth, Terminal, TerminalCapabilities, TerminalRunner, TuiApp


def _shell(tmp_path: Path) -> ZettCodeApp:
    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="fake-model", token="k"),),
        skills_enabled=False,
        mcp_enabled=False,
    )
    return ZettCodeApp(TerminalAgent.preview(config), auto_theme=False)


def _notice_entries(shell: ZettCodeApp) -> list[TextEntry]:
    return [
        entry for entry in shell.transcript.entries if isinstance(entry, TextEntry) and entry.kind is EntryKind.NOTICE
    ]


def _clear_terminal_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "TERM",
        "COLORTERM",
        "NO_COLOR",
        "TMUX",
        "STY",
        "TERM_PROGRAM",
        "LC_TERMINAL",
        "ITERM_SESSION_ID",
        "TERMINAL_EMULATOR",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    ("depth", "env", "expected"),
    [
        pytest.param(ColorDepth.ANSI16, {"TERM": "xterm"}, "16 colors", id="ansi16"),
        pytest.param(
            ColorDepth.ANSI16,
            {"TMUX": "/tmp/tmux-1000/default,1,0", "TERM": "screen"},
            "inside tmux",
            id="ansi16-tmux",
        ),
        pytest.param(
            ColorDepth.ANSI16,
            {"STY": "1234.pts-0.host", "TERM": "screen"},
            "inside screen",
            id="ansi16-screen",
        ),
        pytest.param(ColorDepth.MONO, {"NO_COLOR": "1"}, "NO_COLOR", id="mono-no-color"),
        pytest.param(ColorDepth.MONO, {"TERM": "dumb"}, "TERM=dumb", id="mono-dumb"),
        pytest.param(
            ColorDepth.MONO,
            {"NO_COLOR": "1", "TERM": "dumb"},
            "NO_COLOR is set and TERM=dumb",
            id="mono-both",
        ),
    ],
)
async def test_startup_posts_degraded_color_notice_once_when_below_256_colors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    depth: ColorDepth,
    env: dict[str, str],
    expected: str,
) -> None:
    _clear_terminal_env(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    shell = _shell(tmp_path)
    boot = TuiApp(shell.root, color_depth=depth)
    shell.adopt(boot)
    try:
        shell.start_background()
        notices = _notice_entries(shell)
        matching = [entry for entry in notices if "color degraded" in entry.text and expected in entry.text]
        assert len(matching) == 1, [entry.text for entry in notices]
        assert matching[0].level is NoticeLevel.WARNING

        # Calling again never duplicates the startup notice.
        before = len(notices)
        shell._announce_degraded_color()
        assert len(_notice_entries(shell)) == before
    finally:
        await shell.stop_background()


@pytest.mark.parametrize(
    "depth",
    [
        pytest.param(None, id="headless"),
        pytest.param(ColorDepth.ANSI256, id="ansi256"),
        pytest.param(ColorDepth.TRUECOLOR, id="truecolor"),
    ],
)
async def test_startup_posts_no_degraded_color_notice_for_full_or_headless_color(
    tmp_path: Path,
    depth: ColorDepth | None,
) -> None:
    shell = _shell(tmp_path)
    if depth is not None:
        shell.adopt(TuiApp(shell.root, color_depth=depth))
    try:
        shell.start_background()
        notices = _notice_entries(shell)
        assert not any("color degraded" in entry.text for entry in notices), notices
    finally:
        await shell.stop_background()


def test_warning_notice_renders_bold_with_warning_foreground() -> None:
    entry = TextEntry(id=1, kind=EntryKind.NOTICE, text="color degraded to 16 colors", level=NoticeLevel.WARNING)
    lines = NoticePresenter().lines(entry, 80, DARK, 0)
    styled = [span for line in lines for span in line.spans if span.text.strip()]
    assert styled
    assert all(span.style.foreground == DARK.warning and span.style.bold for span in styled)


@pytest.mark.skipif(os.name != "posix", reason="pipe descriptor wiring test requires POSIX")
async def test_resumed_session_and_direct_runner_post_degraded_color_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_terminal_env(monkeypatch)
    monkeypatch.setenv("TERM", "xterm")

    # Direct ZettCodeApp.run() path: TerminalRunner attaches color_depth onto shell.app without adopt().
    read_fd, write_fd = os.pipe()
    shell = _shell(tmp_path)
    try:
        terminal = Terminal(
            input_fd=read_fd,
            output=StringIO(),
            capabilities=TerminalCapabilities(color_depth=ColorDepth.ANSI16),
        )
        TerminalRunner(shell.app, terminal=terminal)
        assert shell.app.color_depth is ColorDepth.ANSI16
        shell.start_background()
        notices = _notice_entries(shell)
        assert any("16 colors" in entry.text and entry.level is NoticeLevel.WARNING for entry in notices)
    finally:
        await shell.stop_background()
        os.close(read_fd)
        os.close(write_fd)

    # Resumed session path (existing history + adopt + start_background).
    resumed = _shell(tmp_path)
    resumed.transcript.user_message("earlier question")
    resumed.adopt(TuiApp(resumed.root, color_depth=ColorDepth.ANSI16))
    try:
        resumed.start_background()
        notices = _notice_entries(resumed)
        assert any("16 colors" in entry.text and entry.level is NoticeLevel.WARNING for entry in notices)
    finally:
        await resumed.stop_background()


def test_presenter_and_transcript_source_invalidate_when_probed_image_capabilities_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.app.ui.widgets.transcript import TranscriptSource
    from zettcode.plugin_api.presenters import Presenters
    from zettcode.presenters.presenters import NoticePresenter
    from zettcode.tui.render import set_probed_image_capabilities

    class _FakeTty(StringIO):
        def isatty(self) -> bool:
            return True

    _clear_terminal_env(monkeypatch)
    monkeypatch.setenv("TERM", "xterm-256color")
    tty = _FakeTty()

    presenters = Presenters((NoticePresenter(),))
    entry = TextEntry(id=1, kind=EntryKind.NOTICE, text="cached")
    set_probed_image_capabilities(protocol=None, sextants=None, output=tty)
    try:
        first = presenters.block(entry, 80, DARK, 0)
        assert presenters.block(entry, 80, DARK, 0) is first

        # TranscriptSource and its width-layout cache must also rebuild when image_capability_epoch bumps.
        transcript = Transcript(presenters=presenters)
        transcript.notice("cached in transcript")
        source = TranscriptSource(transcript, theme=DARK)
        source.count(80)
        initial_block = source._blocks[0]
        # Stash width 80 by switching to width 60, then bump image epoch before switching back.
        source.count(60)
        assert 80 in source._width_layouts

        assert set_probed_image_capabilities(protocol="iterm2", sextants=True, output=tty) is True
        second = presenters.block(entry, 80, DARK, 0)
        assert second is not first

        source.count(80)
        assert source._blocks[0] is not initial_block
        assert 60 not in source._width_layouts
    finally:
        set_probed_image_capabilities(protocol=None, sextants=None, output=tty)


async def test_late_xtversion_color_upgrade_posts_recovery_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_terminal_env(monkeypatch)
    monkeypatch.setenv("TERM", "vt100")

    shell = _shell(tmp_path)
    boot = TuiApp(shell.root, color_depth=ColorDepth.ANSI16)
    shell.adopt(boot)
    try:
        shell.start_background()
        assert any(entry.level is NoticeLevel.WARNING for entry in _notice_entries(shell))
        assert boot.on_color_depth_upgrade is not None
        boot.on_color_depth_upgrade(ColorDepth.TRUECOLOR)
        notices = _notice_entries(shell)
        assert any("upgraded to full color" in entry.text for entry in notices)
    finally:
        await shell.stop_background()

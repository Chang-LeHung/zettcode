"""Tests for active XTVERSION terminal identification and live capability hot-upgrade."""

from __future__ import annotations

import os
from io import StringIO

import pytest

from zettcode.tui import (
    ColorDepth,
    DifferentialRenderer,
    Terminal,
    TerminalCapabilities,
    TerminalIdentity,
    TerminalRunner,
    TuiApp,
    Widget,
    identify_terminal_version,
    parse_version,
)
from zettcode.tui.input import EventType, InputDecoder
from zettcode.tui.render import (
    detect_graphics_protocol,
    image_capability_epoch,
    set_probed_image_capabilities,
    supports_unicode_sextants,
)
from zettcode.tui.terminal import VERSION_QUERY


class _FakeTty(StringIO):
    def isatty(self) -> bool:
        return True


class _BlankWidget(Widget):
    pass


class _PipeTerminal(Terminal):
    def __init__(self, input_fd: int, *, color_depth: ColorDepth = ColorDepth.ANSI256) -> None:
        super().__init__(
            input_fd=input_fd,
            output=_FakeTty(),
            capabilities=TerminalCapabilities(color_depth=color_depth, width=40, height=6),
        )

    @property
    def size(self) -> tuple[int, int]:
        return (40, 6)

    def __enter__(self) -> _PipeTerminal:
        return self

    def __exit__(self, *exception: object) -> None:
        return None

    def write(self, value: str) -> None:
        self.output.write(value)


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
        "KITTY_WINDOW_ID",
        "GHOSTTY_RESOURCES_DIR",
        "WEZTERM_EXECUTABLE",
        "WEZTERM_PANE",
        "KONSOLE_VERSION",
        "VTE_VERSION",
        "WT_SESSION",
        "ZETTCODE_IMAGE_PROTOCOL",
        "ZETTCODE_IMAGE_SYMBOLS",
    ):
        monkeypatch.delenv(key, raising=False)


def test_parse_version_handles_stripped_raw_and_non_version_replies() -> None:
    assert parse_version(">|iTerm2 3.5.11") == "iTerm2 3.5.11"
    assert parse_version("\x1bP>|kitty(0.37.0)\x1b\\") == "kitty(0.37.0)"
    assert parse_version("\x1bP>|ghostty 1.1.0\x07") == "ghostty 1.1.0"
    assert parse_version(">|iTerm2\x00 3.5") == "iTerm2 3.5"
    assert parse_version(">|   ") is None
    assert parse_version("11;rgb:1e1e/1e1e/1e1e") is None
    assert parse_version("") is None


def test_input_decoder_decodes_xtversion_dcs_and_preserves_alt_p() -> None:
    # Complete XTVERSION reply followed by normal text.
    events = InputDecoder().feed(b"\x1bP>|iTerm2 3.5.11\x1b\\hi")
    assert [(e.type, e.text) for e in events] == [
        (EventType.REPLY, ">|iTerm2 3.5.11"),
        (EventType.TEXT, "h"),
        (EventType.TEXT, "i"),
    ]

    # Single-byte fragmented stream reassembles cleanly.
    dec = InputDecoder()
    stream_events = []
    for byte in b"\x1bP>|ghostty 1.1.0\x1b\\":
        stream_events.extend(dec.feed(bytes([byte])))
    assert [(e.type, e.text) for e in stream_events] == [(EventType.REPLY, ">|ghostty 1.1.0")]

    # Bare ESC P on timeout preserves Alt+Shift+P.
    dec = InputDecoder()
    assert dec.feed(b"\x1bP") == []
    ev = dec.flush_escape()
    assert ev is not None and ev.type is EventType.KEY and ev.key == "P" and ev.alt is True

    # ESC P followed by non-'>' or non-'|' preserves Alt+P and following text.
    events = InputDecoder().feed(b"\x1bPa")
    assert [(e.type, e.key, e.alt, e.text) for e in events] == [
        (EventType.KEY, "P", True, ""),
        (EventType.TEXT, "", False, "a"),
    ]
    events = InputDecoder().feed(b"\x1bP>a")
    assert [(e.type, e.key, e.alt, e.text) for e in events] == [
        (EventType.KEY, "P", True, ""),
        (EventType.TEXT, "", False, ">"),
        (EventType.TEXT, "", False, "a"),
    ]

    # Truncated XTVERSION reply is dropped on timeout and never leaks into the draft.
    dec = InputDecoder()
    assert dec.feed(b"\x1bP>|iTerm2 3.5") == []
    assert dec.flush_escape() is None

    # Malformed unterminated DCS with control byte or oversized body aborts without swallowing keys.
    events = InputDecoder().feed(b"\x1bP>|broken\rhi")
    assert [(e.type, e.key, e.text) for e in events] == [
        (EventType.KEY, "enter", ""),
        (EventType.TEXT, "", "h"),
        (EventType.TEXT, "", "i"),
    ]
    events = InputDecoder().feed(b"\x1bP>|" + b"x" * 300)
    assert events == []
    assert InputDecoder().feed(b"\x1bP>|" + b"x" * 300 + b"z") == []


async def test_async_input_uses_longer_timeout_for_split_xtversion_reply() -> None:
    import asyncio

    from zettcode.tui.input.reader import ESCAPE_TIMEOUT_SECONDS, REPLY_TIMEOUT_SECONDS, AsyncInput, _pending_timeout

    assert _pending_timeout(bytearray(b"\x1b")) == ESCAPE_TIMEOUT_SECONDS
    assert _pending_timeout(bytearray(b"\x1bP")) == ESCAPE_TIMEOUT_SECONDS
    assert _pending_timeout(bytearray(b"\x1bP>|iTerm")) == REPLY_TIMEOUT_SECONDS
    assert _pending_timeout(bytearray(b"\x1b]11;")) == REPLY_TIMEOUT_SECONDS

    read_fd, write_fd = os.pipe()
    received = []
    try:
        terminal = _PipeTerminal(read_fd)
        reader = AsyncInput(terminal, received.append)
        reader.loop = asyncio.get_running_loop()
        # Split the DCS reply with a 60 ms pause (> 30 ms escape timeout, < 500 ms reply timeout).
        reader._feed(b"\x1bP>|iTerm")
        await asyncio.sleep(0.06)
        reader._feed(b"2 3.5.11\x1b\\")
        assert [(e.type, e.text) for e in received] == [(EventType.REPLY, ">|iTerm2 3.5.11")]
    finally:
        if reader._escape_handle is not None:
            reader._escape_handle.cancel()
        os.close(read_fd)
        os.close(write_fd)


def test_identify_terminal_version_maps_terminals_and_guards_multiplexers() -> None:
    ssh_env = {"TERM": "xterm-256color"}
    assert identify_terminal_version("iTerm2 3.5.11", ssh_env) == TerminalIdentity(
        color_depth=ColorDepth.TRUECOLOR, graphics_protocol="iterm2", sextants=True
    )
    for sample in ("kitty(0.37.0)", "ghostty 1.1.0", "WezTerm 20240203-110809", "konsole 24.08.0"):
        assert identify_terminal_version(sample, ssh_env) == TerminalIdentity(
            color_depth=ColorDepth.TRUECOLOR, graphics_protocol="kitty", sextants=True
        )
    assert identify_terminal_version("WarpTerminal v0.2024", ssh_env) == TerminalIdentity(
        color_depth=ColorDepth.TRUECOLOR, graphics_protocol="kitty", sextants=False
    )
    for sample in ("mintty 3.7.0", "Tabby 1.0.209", "Hyper 3.4.1"):
        assert identify_terminal_version(sample, ssh_env) == TerminalIdentity(
            color_depth=ColorDepth.TRUECOLOR, graphics_protocol="iterm2", sextants=False
        )
    for sample in ("foot(1.18.1)", "rio 0.2.0"):
        assert identify_terminal_version(sample, ssh_env) == TerminalIdentity(
            color_depth=ColorDepth.TRUECOLOR, graphics_protocol="none", sextants=True
        )
    for sample in ("Alacritty 0.13.2", "contour 0.4.3", "xterm.js(5.5.0)", "Windows Terminal 1.22.1", "VTE(7600)"):
        assert identify_terminal_version(sample, ssh_env) == TerminalIdentity(
            color_depth=ColorDepth.TRUECOLOR, graphics_protocol="none", sextants=False
        )
    assert identify_terminal_version("VTE(3400)", ssh_env) is None

    # Multiplexers and unknown/ambiguous tokens are never upgraded.
    assert identify_terminal_version("tmux 3.5a", ssh_env) is None
    assert identify_terminal_version("screen 5.0.0", ssh_env) is None
    assert identify_terminal_version("XTerm(390)", ssh_env) is None
    assert identify_terminal_version("rio-custom 1.0", ssh_env) is None
    assert identify_terminal_version("", ssh_env) is None
    assert identify_terminal_version("iTerm2 3.5.11", {"TMUX": "/tmp/tmux,1,0", "TERM": "tmux-256color"}) is None
    assert identify_terminal_version("iTerm2 3.5.11", {"STY": "123.pts-0", "TERM": "screen"}) is None
    assert identify_terminal_version("iTerm2 3.5.11", {"TERM": "tmux-256color"}) is None
    assert identify_terminal_version("iTerm2 3.5.11", {"TERM": "dumb"}) is None

    # NO_COLOR keeps color_depth suppressed while still identifying image protocol.
    assert identify_terminal_version("iTerm2 3.5.11", {"NO_COLOR": "1", "TERM": "xterm-256color"}) == TerminalIdentity(
        color_depth=None, graphics_protocol="iterm2", sextants=True
    )


def test_probed_image_capabilities_upgrade_ssh_and_respect_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_terminal_env(monkeypatch)
    monkeypatch.setenv("TERM", "xterm-256color")
    tty = _FakeTty()

    set_probed_image_capabilities(protocol=None, sextants=None)
    try:
        assert detect_graphics_protocol(tty) == "none"
        assert supports_unicode_sextants() is False
        before_epoch = image_capability_epoch()

        assert set_probed_image_capabilities(protocol="iterm2", sextants=True, output=tty) is True
        assert image_capability_epoch() == before_epoch + 1
        assert detect_graphics_protocol(tty) == "iterm2"
        assert supports_unicode_sextants() is True
        # Repeating the same probed values does not bump the epoch again.
        assert set_probed_image_capabilities(protocol="iterm2", sextants=True, output=tty) is False
        assert image_capability_epoch() == before_epoch + 1

        # Non-TTY streams still never emit graphics sequences.
        assert detect_graphics_protocol(StringIO()) == "none"

        # Explicit overrides and guards still win over probed capabilities.
        monkeypatch.setenv("ZETTCODE_IMAGE_PROTOCOL", "none")
        assert detect_graphics_protocol(tty) == "none"
        monkeypatch.delenv("ZETTCODE_IMAGE_PROTOCOL")

        monkeypatch.setenv("ZETTCODE_IMAGE_SYMBOLS", "quadrants")
        assert supports_unicode_sextants() is False
        monkeypatch.delenv("ZETTCODE_IMAGE_SYMBOLS")

        monkeypatch.setenv("TMUX", "/tmp/tmux,1,0")
        assert detect_graphics_protocol(tty) == "none"
        assert supports_unicode_sextants() is False
        monkeypatch.delenv("TMUX")

        monkeypatch.setenv("TERM", "tmux-256color")
        assert detect_graphics_protocol(tty) == "none"
        assert supports_unicode_sextants() is False
        monkeypatch.setenv("TERM", "xterm-256color")

        monkeypatch.setenv("TERM_PROGRAM", "Apple_Terminal")
        assert detect_graphics_protocol(tty) == "none"
        assert supports_unicode_sextants() is False
    finally:
        set_probed_image_capabilities(protocol=None, sextants=None)


@pytest.mark.skipif(os.name != "posix", reason="pipe descriptor test requires POSIX")
async def test_runner_queries_xtversion_and_hot_upgrades_color_and_images(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_terminal_env(monkeypatch)
    monkeypatch.setenv("TERM", "xterm-256color")
    set_probed_image_capabilities(protocol=None, sextants=None)

    read_fd, write_fd = os.pipe()
    terminal = _PipeTerminal(read_fd, color_depth=ColorDepth.ANSI256)
    app = TuiApp(_BlankWidget(), width=40, height=6)
    runner = TerminalRunner(app, terminal=terminal)
    try:
        assert runner.renderer.color_depth is ColorDepth.ANSI256
        assert app.color_depth is ColorDepth.ANSI256
        assert runner.renderer._image_protocol == "none"

        runner._ask_terminal_version()
        assert terminal.output.getvalue() == VERSION_QUERY

        # Paint one frame so previous canvas is populated before upgrade.
        runner.paint()
        assert runner.renderer.previous is not None

        # Simulate iTerm2 replying over SSH.
        (reply_event,) = InputDecoder().feed(b"\x1bP>|iTerm2 3.5.11\x1b\\")
        runner.deliver(reply_event)

        assert runner.renderer.color_depth is ColorDepth.TRUECOLOR
        assert app.color_depth is ColorDepth.TRUECOLOR
        assert runner.renderer._image_protocol == "iterm2"
        assert detect_graphics_protocol(terminal.output) == "iterm2"
        assert supports_unicode_sextants() is True
        assert runner.renderer.previous is None
        assert app.refreshed is True

        # Shutdown clears probed module-level image state.
        await runner._shutdown()
        assert detect_graphics_protocol(terminal.output) == "none"
        assert supports_unicode_sextants() is False
    finally:
        set_probed_image_capabilities(protocol=None, sextants=None)
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.skipif(os.name != "posix", reason="pipe descriptor test requires POSIX")
def test_runner_skips_xtversion_on_dumb_and_respects_no_color_and_explicit_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_terminal_env(monkeypatch)
    monkeypatch.setenv("TERM", "dumb")
    set_probed_image_capabilities(protocol=None, sextants=None)

    read_fd, write_fd = os.pipe()
    try:
        terminal = _PipeTerminal(read_fd, color_depth=ColorDepth.MONO)
        app = TuiApp(_BlankWidget(), width=40, height=6)
        runner = TerminalRunner(app, terminal=terminal)
        runner._ask_terminal_version()
        assert terminal.output.getvalue() == ""

        # Under NO_COLOR, XTVERSION never upgrades color_depth from MONO.
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.setenv("NO_COLOR", "1")
        (reply_event,) = InputDecoder().feed(b"\x1bP>|iTerm2 3.5.11\x1b\\")
        runner.deliver(reply_event)
        assert runner.renderer.color_depth is ColorDepth.MONO
        assert app.color_depth is ColorDepth.MONO

        # Explicit renderer image_protocol override is never replaced by refresh_image_protocol()
        # and does not mutate global probed image capabilities when XTVERSION arrives.
        monkeypatch.delenv("NO_COLOR", raising=False)
        set_probed_image_capabilities(protocol=None, sextants=None, output=terminal.output)
        explicit_runner = TerminalRunner(
            TuiApp(_BlankWidget(), width=40, height=6),
            terminal=_PipeTerminal(read_fd, color_depth=ColorDepth.ANSI256),
        )
        explicit_runner.renderer = DifferentialRenderer(explicit_runner.terminal.output, image_protocol="none")
        (reply_event,) = InputDecoder().feed(b"\x1bP>|kitty(0.37.0)\x1b\\")
        explicit_runner.deliver(reply_event)
        assert explicit_runner.renderer._image_protocol == "none"
        assert detect_graphics_protocol(explicit_runner.terminal.output) == "none"
    finally:
        set_probed_image_capabilities(protocol=None, sextants=None)
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.skipif(os.name != "posix", reason="pipe descriptor test requires POSIX")
def test_local_noop_and_empty_xtversion_replies_do_not_flash_or_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_terminal_env(monkeypatch)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    set_probed_image_capabilities(protocol=None, sextants=None)

    read_fd, write_fd = os.pipe()
    try:
        terminal = _PipeTerminal(read_fd, color_depth=ColorDepth.TRUECOLOR)
        app = TuiApp(_BlankWidget(), width=40, height=6)
        runner = TerminalRunner(app, terminal=terminal)
        runner.paint()
        previous = runner.renderer.previous
        assert previous is not None
        epoch_before = image_capability_epoch()

        # Local iTerm2 already has TRUECOLOR + iterm2 + sextants from TERM_PROGRAM: reply must be a no-op.
        (reply_event,) = InputDecoder().feed(b"\x1bP>|iTerm2 3.5.11\x1b\\")
        runner.deliver(reply_event)
        assert image_capability_epoch() == epoch_before
        assert runner.renderer.previous is previous
        assert app.refreshed is False

        # Empty XTVERSION reply must not fall through to _adopt_terminal_scheme() or reset the renderer.
        (empty_reply,) = InputDecoder().feed(b"\x1bP>|\x1b\\")
        runner.deliver(empty_reply)
        assert runner.renderer.previous is previous
        assert app.refreshed is False
    finally:
        set_probed_image_capabilities(protocol=None, sextants=None)
        os.close(read_fd)
        os.close(write_fd)

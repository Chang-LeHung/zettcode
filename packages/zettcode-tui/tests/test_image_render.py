"""Tests for Rust-accelerated terminal half-block image rendering and adaptive sizing."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from zettcode.tui.render import (
    MAX_IMAGE_BYTES,
    fit_image_box,
    format_image_size,
    image_rendering_available,
    render_image_bytes,
    render_image_file,
)


def _make_png(width: int, height: int, rgba_rows: list[bytes]) -> bytes:
    """Build a valid minimal PNG without external Python imaging dependencies."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)  # 8-bit RGBA
    raw = b"".join(b"\x00" + row for row in rgba_rows)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_fit_image_box_adapts_to_terminal_size_and_expansion() -> None:
    narrow = fit_image_box(36, expanded=False, terminal_height=24)
    normal = fit_image_box(80, expanded=False, terminal_height=36)
    wide = fit_image_box(160, expanded=False, terminal_height=48)
    wide_exp = fit_image_box(160, expanded=True, terminal_height=48)

    assert narrow[0] <= 36 and narrow[1] <= 10
    assert narrow[0] < normal[0] < wide[0] < wide_exp[0]
    assert narrow[1] < normal[1] < wide[1] < wide_exp[1]


def test_render_image_bytes_and_file_via_rust_core(tmp_path: Path) -> None:
    import pytest

    # Oversized payloads and corrupt bytes safely return None even without Rust core.
    assert render_image_bytes(b"not a png", max_cols=20, max_rows=10) is None
    assert render_image_bytes(b"\x00" * (MAX_IMAGE_BYTES + 1), max_cols=20, max_rows=10) is None
    assert format_image_size(512) == "512 B"
    assert format_image_size(4096) == "4.0 KB"
    assert format_image_size(2 * 1024 * 1024) == "2.0 MB"

    if not image_rendering_available():
        pytest.skip("Rust _tui_core extension is not built in this test environment")

    # 8x4 PNG: top 2 rows bright red, bottom 2 rows bright green.
    red_row = bytes([255, 0, 0, 255] * 8)
    green_row = bytes([0, 255, 0, 255] * 8)
    png = _make_png(8, 4, [red_row, red_row, green_row, green_row])

    rendered = render_image_bytes(png, max_cols=40, max_rows=20, background="#232a2e")
    assert rendered is not None
    assert (rendered.orig_width, rendered.orig_height) == (8, 4)
    assert rendered.byte_size == len(png)
    assert len(rendered.lines) == 2
    assert rendered.lines[0].spans[0].style.foreground == "#ff0000"
    assert rendered.lines[1].spans[0].style.foreground == "#00ff00"

    # Cache returns the exact same RenderedImage instance on repeat render.
    cached = render_image_bytes(png, max_cols=40, max_rows=20, background="#232a2e")
    assert cached is rendered

    # File-backed render works and respects size limits.
    img_path = tmp_path / "sample.png"
    img_path.write_bytes(png)
    from_file = render_image_file(img_path, max_cols=40, max_rows=20, background="#232a2e")
    assert from_file is not None
    assert (from_file.orig_width, from_file.orig_height) == (8, 4)

    # Non-ASCII background string never panics in Rust and falls back safely.
    non_ascii = render_image_bytes(png, max_cols=40, max_rows=20, background="中文")
    assert non_ascii is not None and len(non_ascii.lines) == 2

    # Native PNG placement attaches when include_native=True.
    native = render_image_bytes(png, max_cols=40, max_rows=20, background="#232a2e", include_native=True)
    assert native is not None and native.placement is not None
    assert native.placement.cols == 8 and native.placement.rows == 2
    assert native.placement.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")


def test_graphics_protocol_detection_and_differential_renderer_emit(monkeypatch) -> None:
    from io import StringIO

    from zettcode.tui.render import Canvas, CanvasImage, DifferentialRenderer, detect_graphics_protocol

    class _FakeTty(StringIO):
        def isatty(self) -> bool:
            return True

    for var in (
        "ZETTCODE_IMAGE_PROTOCOL",
        "TMUX",
        "STY",
        "KITTY_WINDOW_ID",
        "GHOSTTY_RESOURCES_DIR",
        "TERM_PROGRAM",
        "TERM_PROGRAM_VERSION",
        "LC_TERMINAL",
        "LC_TERMINAL_VERSION",
        "KONSOLE_VERSION",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    assert detect_graphics_protocol(StringIO()) == "none"
    assert detect_graphics_protocol(_FakeTty()) == "none"

    monkeypatch.setenv("TERM_PROGRAM", "ghostty")
    assert detect_graphics_protocol(_FakeTty()) == "kitty"
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    assert detect_graphics_protocol(_FakeTty()) == "none"
    monkeypatch.delenv("TMUX", raising=False)

    # iTerm2 uses OSC 1337 (avoiding iTerm2's Kitty parser quirks: Y-flip, placement overlap, Gi=0;OK).
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setenv("TERM_PROGRAM_VERSION", "3.4.23")
    assert detect_graphics_protocol(_FakeTty()) == "iterm2"
    monkeypatch.setenv("TERM_PROGRAM_VERSION", "3.7.3")
    assert detect_graphics_protocol(_FakeTty()) == "iterm2"
    monkeypatch.setenv("ZETTCODE_IMAGE_PROTOCOL", "unicode")
    assert detect_graphics_protocol(_FakeTty()) == "none"
    monkeypatch.delenv("ZETTCODE_IMAGE_PROTOCOL", raising=False)

    # Verify Kitty upload + place + delete on DifferentialRenderer (with canonical ';' terminator).
    png = _make_png(2, 2, [bytes([255, 0, 0, 255] * 2)] * 2)
    kitty_out = StringIO()
    kitty_renderer = DifferentialRenderer(kitty_out, image_protocol="kitty")
    c1 = Canvas(20, 10)
    c1.add_image(CanvasImage(image_id=42, x=2, y=1, cols=4, rows=2, png_bytes=png))
    kitty_renderer.render(c1)
    first_frame = kitty_out.getvalue()
    assert "\x1b_Ga=t,f=100,i=42,q=2;" in first_frame
    assert "\x1b[2;3H\x1b_Ga=p,i=42,p=1,c=4,r=2,C=1,q=2;\x1b\\" in first_frame

    # Unrelated cell edit outside the image does not re-emit Kitty placement.
    kitty_out.truncate(0)
    kitty_out.seek(0)
    c1_typed = Canvas(20, 10)
    c1_typed.draw_text(0, 9, "typing...")
    c1_typed.add_image(CanvasImage(image_id=42, x=2, y=1, cols=4, rows=2, png_bytes=png))
    kitty_renderer.render(c1_typed)
    assert "a=p," not in kitty_out.getvalue()

    # Scrolling moves and crops the same Kitty placement atomically in place (reuses p=1, no a=d flicker!).
    kitty_out.truncate(0)
    kitty_out.seek(0)
    c1_scrolled = Canvas(20, 10)
    c1_scrolled.add_image(
        CanvasImage(
            image_id=42,
            x=2,
            y=0,
            cols=4,
            rows=1,
            png_bytes=png,
            px_width=64,
            px_height=64,
            src_row_start=1,
            src_row_count=1,
            total_rows=2,
        )
    )
    kitty_renderer.render(c1_scrolled)
    scroll_out = kitty_out.getvalue()
    assert "\x1b[1;3H\x1b_Ga=p,i=42,p=1,x=0,y=32,w=64,h=32,c=4,r=1,C=1,q=2;\x1b\\" in scroll_out
    assert "a=d," not in scroll_out

    # Clearing the image on the next frame emits Kitty placement delete (d=p, preserving uploaded image data).
    kitty_out.truncate(0)
    kitty_out.seek(0)
    c2 = Canvas(20, 10)
    kitty_renderer.render(c2)
    assert "\x1b_Ga=d,d=p,i=42,p=1,q=2;\x1b\\" in kitty_out.getvalue()

    # Verify iTerm2 OSC 1337 skips unrelated cell repaints AND re-emits when a painted span overlaps the image rect.
    iterm_out = StringIO()
    iterm_renderer = DifferentialRenderer(iterm_out, image_protocol="iterm2")
    iterm_renderer.render(c1)
    assert "\x1b[2;3H\x1b]1337;File=inline=1;width=4;height=2;" in iterm_out.getvalue()
    assert "doNotMoveCursor=1" in iterm_out.getvalue()

    # Unrelated row edit -> no re-emit.
    iterm_out.truncate(0)
    iterm_out.seek(0)
    c1_repainted = Canvas(20, 10)
    c1_repainted.draw_text(0, 9, "typing...")
    c1_repainted.add_image(CanvasImage(image_id=42, x=2, y=1, cols=4, rows=2, png_bytes=png))
    iterm_renderer.render(c1_repainted)
    assert "1337;File=" not in iterm_out.getvalue()

    # Edit to the left of the image on the same row (no overlap with cols 2..6) -> no re-emit.
    iterm_out.truncate(0)
    iterm_out.seek(0)
    c1_left = Canvas(20, 10)
    c1_left.draw_text(0, 9, "typing...")
    c1_left.draw_text(0, 1, "X")
    c1_left.add_image(CanvasImage(image_id=42, x=2, y=1, cols=4, rows=2, png_bytes=png))
    iterm_renderer.render(c1_left)
    assert "1337;File=" not in iterm_out.getvalue()

    # Edit spanning across the image on row 1 (col 0 AND col 10 both change) -> re-emits cached OSC 1337!
    iterm_out.truncate(0)
    iterm_out.seek(0)
    c1_cross = Canvas(20, 10)
    c1_cross.draw_text(0, 9, "typing...")
    c1_cross.draw_text(0, 1, "Y")
    c1_cross.draw_text(10, 1, "Z")
    c1_cross.add_image(CanvasImage(image_id=42, x=2, y=1, cols=4, rows=2, png_bytes=png))
    iterm_renderer.render(c1_cross)
    assert "\x1b[2;3H\x1b]1337;File=inline=1;width=4;height=2;" in iterm_out.getvalue()

    # Scrolling up by 1 row (y=1..2 -> y=0..1) repaints ONLY vacated row 2 (not covered row 1!) and crops cleanly.
    iterm_out.truncate(0)
    iterm_out.seek(0)
    c1_up = Canvas(20, 10)
    c1_up.draw_text(0, 9, "typing...")
    c1_up.draw_text(0, 1, "Y")
    c1_up.draw_text(10, 1, "Z")
    c1_up.add_image(
        CanvasImage(
            image_id=42,
            x=2,
            y=0,
            cols=4,
            rows=2,
            png_bytes=png,
            px_width=2,
            px_height=2,
            src_row_start=0,
            src_row_count=2,
            total_rows=2,
        )
    )
    iterm_renderer.render(c1_up)
    up_out = iterm_out.getvalue()
    assert "\x1b[3;3H" in up_out  # vacated row y=2 cleared
    assert "\x1b[1;3H\x1b]1337;File=inline=1;width=4;height=2;" in up_out

    # Removing the image without changing any underlying cell still repaints its rect so iTerm2 clears the bitmap.
    iterm_out.truncate(0)
    iterm_out.seek(0)
    c1_cleared = Canvas(20, 10)
    c1_cleared.draw_text(0, 9, "typing...")
    c1_cleared.draw_text(0, 1, "Y")
    c1_cleared.draw_text(10, 1, "Z")
    iterm_renderer.render(c1_cleared)
    cleared_out = iterm_out.getvalue()
    assert "\x1b[1;3H" in cleared_out and "\x1b[2;3H" in cleared_out
    assert "1337;File=" not in cleared_out


def test_chafa_sextants_and_symbol_detection(monkeypatch) -> None:
    import pytest

    from zettcode.tui.render import supports_unicode_sextants

    for var in (
        "ZETTCODE_IMAGE_SYMBOLS",
        "TMUX",
        "STY",
        "KITTY_WINDOW_ID",
        "GHOSTTY_RESOURCES_DIR",
        "KONSOLE_VERSION",
        "WT_SESSION",
        "TERM_PROGRAM",
        "LC_TERMINAL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert supports_unicode_sextants() is False
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    assert supports_unicode_sextants() is True
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    assert supports_unicode_sextants() is False
    monkeypatch.delenv("TMUX", raising=False)
    # xterm.js-based terminals (VS Code, Tabby, Hyper) apply minimumContrastRatio to U+1FB00..U+1FB67,
    # and Alacritty/Warp/Terminal.app/Windows Terminal depend on fonts -> stay on universal U+2580..U+259F blocks.
    for safe_quad_term in ("vscode", "Tabby", "Hyper", "Alacritty", "WarpTerminal", "Apple_Terminal"):
        monkeypatch.setenv("TERM_PROGRAM", safe_quad_term)
        assert supports_unicode_sextants() is False, f"{safe_quad_term} must use universal Block Elements"
    for full_sextant_term in ("iTerm.app", "ghostty", "WezTerm", "kitty", "konsole", "rio", "foot"):
        monkeypatch.setenv("TERM_PROGRAM", full_sextant_term)
        assert supports_unicode_sextants() is True, f"{full_sextant_term} supports procedural Sextants"
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.setenv("WT_SESSION", "1")
    assert supports_unicode_sextants() is False
    monkeypatch.delenv("WT_SESSION", raising=False)
    # Explicit TERM_PROGRAM takes precedence over inherited parent terminal env vars (e.g. VS Code launched from Kitty/Ghostty).
    from zettcode.tui.render import detect_graphics_protocol

    class _FakeTTY:
        def isatty(self) -> bool:
            return True

    monkeypatch.setenv("KITTY_WINDOW_ID", "1")
    monkeypatch.setenv("GHOSTTY_RESOURCES_DIR", "/Applications/Ghostty.app/Contents/Resources")
    monkeypatch.setenv("TERM_PROGRAM", "vscode")
    assert supports_unicode_sextants() is False
    assert detect_graphics_protocol(_FakeTTY()) == "iterm2"
    monkeypatch.setenv("TERM_PROGRAM", "Alacritty")
    assert supports_unicode_sextants() is False
    assert detect_graphics_protocol(_FakeTTY()) == "none"
    # Even without TERM_PROGRAM (real Alacritty / GNOME Terminal VTE / WT), inherited KITTY_WINDOW_ID is ignored.
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.setenv("TERM", "alacritty")
    assert supports_unicode_sextants() is False
    assert detect_graphics_protocol(_FakeTTY()) == "none"
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("VTE_VERSION", "7600")
    assert supports_unicode_sextants() is False
    assert detect_graphics_protocol(_FakeTTY()) == "none"
    monkeypatch.delenv("VTE_VERSION", raising=False)
    assert supports_unicode_sextants() is True
    assert detect_graphics_protocol(_FakeTTY()) == "kitty"
    monkeypatch.delenv("KITTY_WINDOW_ID", raising=False)
    monkeypatch.delenv("GHOSTTY_RESOURCES_DIR", raising=False)
    monkeypatch.setenv("ZETTCODE_IMAGE_SYMBOLS", "sextants")
    assert supports_unicode_sextants() is True
    monkeypatch.setenv("ZETTCODE_IMAGE_SYMBOLS", "quadrants")
    assert supports_unicode_sextants() is False
    monkeypatch.delenv("ZETTCODE_IMAGE_SYMBOLS", raising=False)

    if not image_rendering_available():
        pytest.skip("Rust _tui_core extension is not built in this test environment")

    # Exact top-1/3 blue + bottom-2/3 red 4x6 cell must select exact BLOCK SEXTANT-12 (U+1FB02), never '▅'.
    thirds_rows = [bytes([0, 0, 255, 255] * 4)] * 2 + [bytes([255, 0, 0, 255] * 4)] * 4
    thirds_png = _make_png(4, 6, thirds_rows)
    thirds = render_image_bytes(thirds_png, max_cols=1, max_rows=1, background="#000000", sextants=True)
    assert thirds is not None
    assert thirds.lines[0].spans[0].text == "\U0001fb02"

    # 64x64 filled circle exercises curved/diagonal boundaries.
    rows = []
    for y in range(64):
        buf = bytearray()
        for x in range(64):
            dx, dy = x - 32, y - 32
            buf.extend((240, 200, 50, 255) if dx * dx + dy * dy <= 24 * 24 else (20, 25, 40, 255))
        rows.append(bytes(buf))
    circle_png = _make_png(64, 64, rows)

    sext = render_image_bytes(circle_png, max_cols=24, max_rows=12, background="#141928", sextants=True)
    quad = render_image_bytes(circle_png, max_cols=24, max_rows=12, background="#141928", sextants=False)
    assert sext is not None and quad is not None
    sext_chars = "".join(span.text for line in sext.lines for span in line.spans)
    quad_chars = "".join(span.text for line in quad.lines for span in line.spans)
    assert any("\U0001fb00" <= ch <= "\U0001fb6b" for ch in sext_chars)
    assert not any("\U0001fb00" <= ch <= "\U0001fb6b" for ch in quad_chars)


def test_scrollview_tracks_duplicate_identical_image_placements_separately(monkeypatch) -> None:
    from zettcode.tui import Rect, ScrollView, Span, StaticLines, TextLine
    from zettcode.tui.render import Canvas, ImagePlacement

    png = _make_png(2, 2, [bytes([255, 0, 0, 255] * 2)] * 2)
    shared = ImagePlacement(image_id=77, cols=4, rows=2, png_bytes=png)
    lines = (
        TextLine((Span("  ████"),), metadata={"image_placement": (shared, 0, 2)}),
        TextLine((Span("  ████"),), metadata={"image_placement": (shared, 1, 2)}),
        TextLine((Span("gap"),)),
        TextLine((Span("  ████"),), metadata={"image_placement": (shared, 0, 2)}),
        TextLine((Span("  ████"),), metadata={"image_placement": (shared, 1, 2)}),
    )
    monkeypatch.setenv("ZETTCODE_IMAGE_PROTOCOL", "kitty")
    view = ScrollView(StaticLines(lines))
    view.layout(Rect(0, 0, 20, 10))
    canvas = Canvas(20, 10)
    view.render(canvas)
    assert len(canvas.images) == 2
    assert [img.y for img in canvas.images] == [0, 3]
    # Covered cells are cleared to blank background spaces on stateful Kitty protocol.
    assert canvas.row_text(0, 2, 6).strip() == ""

    # On stateless iTerm2 OSC 1337, Chafa symbol cells remain underneath for smooth scroll gliding.
    monkeypatch.setenv("ZETTCODE_IMAGE_PROTOCOL", "iterm2")
    canvas_iterm = Canvas(20, 10)
    view.render(canvas_iterm)
    assert len(canvas_iterm.images) == 2
    assert canvas_iterm.row_text(0, 2, 6) == "████"

    # Partially scrolled image (top row scrolled off viewport) remains native with exact row-slice crop!
    view_partial = ScrollView(StaticLines(lines))
    view_partial.layout(Rect(0, 0, 20, 4))
    view_partial.scroll_to(1)
    canvas_p = Canvas(20, 4)
    view_partial.render(canvas_p)
    assert len(canvas_p.images) == 2
    assert canvas_p.images[0].y == 0
    assert (canvas_p.images[0].src_row_start, canvas_p.images[0].src_row_count, canvas_p.images[0].total_rows) == (
        1,
        1,
        2,
    )
    assert canvas_p.images[1].y == 2
    assert (canvas_p.images[1].src_row_start, canvas_p.images[1].src_row_count, canvas_p.images[1].total_rows) == (
        0,
        2,
        2,
    )


def test_inline_images_runtime_toggle_and_apc_decoder_swallowing() -> None:
    import pytest

    from zettcode.tui.input.decoder import InputDecoder
    from zettcode.tui.render import inline_images_enabled, set_inline_images_enabled

    # APC graphics acknowledgments (e.g. Kitty/iTerm2 Gi=0;OK) must be swallowed and never leak into text input.
    decoder = InputDecoder()
    assert decoder.feed(b"\x1b_Gi=0;OK\x1b\\\x1b_Gi=42;OK\x1b\\") == []
    # Fragmented APC followed by real keystroke: APC dropped, 'a' delivered cleanly.
    assert decoder.feed(b"\x1b_Gi=0;") == []
    events = decoder.feed(b"OK\x1b\\a")
    assert len(events) == 1 and events[0].text == "a"
    # Truncated APC times out cleanly without leaking characters.
    assert decoder.feed(b"\x1b_Gi=0;OK") == []
    assert decoder.flush_escape() is None
    # Alt+_ (ESC _) followed by text or another Alt+_ must still decode normally!
    alt_a = decoder.feed(b"\x1b_a")
    assert len(alt_a) == 2 and (alt_a[0].key, alt_a[0].alt) == ("_", True) and alt_a[1].text == "a"
    assert decoder.feed(b"\x1b_") == []
    alt_only = decoder.flush_escape()
    assert alt_only is not None and (alt_only.key, alt_only.alt) == ("_", True)

    if not image_rendering_available():
        pytest.skip("Rust _tui_core extension is not built in this test environment")

    png = _make_png(4, 2, [bytes([255, 0, 0, 255] * 4)] * 2)
    assert inline_images_enabled() is True
    try:
        set_inline_images_enabled(False)
        assert inline_images_enabled() is False
        assert render_image_bytes(png, max_cols=20, max_rows=10) is None
    finally:
        set_inline_images_enabled(True)
    assert render_image_bytes(png, max_cols=20, max_rows=10) is not None


def test_iterm2_scroll_settle_defers_osc1337_during_active_scroll() -> None:
    from io import StringIO

    from zettcode.tui.render import Canvas, CanvasImage, DifferentialRenderer

    now = [10.0]
    out = StringIO()
    renderer = DifferentialRenderer(out, image_protocol="iterm2", image_settle_delay=0.12, clock=lambda: now[0])
    png = _make_png(2, 2, [bytes([255, 0, 0, 255] * 2)] * 2)

    # First appearance emits immediately (0ms delay).
    c1 = Canvas(20, 10)
    c1.add_image(CanvasImage(image_id=9, x=2, y=3, cols=4, rows=2, png_bytes=png, total_rows=2, src_row_count=2))
    renderer.render(c1)
    assert "1337;File=" in out.getvalue()
    assert renderer.pending_image_delay() is None

    # Active scroll (same image_id/size moved to y=2) defers OSC 1337 and repaints old rect cleanly.
    out.truncate(0)
    out.seek(0)
    now[0] = 10.02
    c2 = Canvas(20, 10)
    c2.add_image(CanvasImage(image_id=9, x=2, y=2, cols=4, rows=2, png_bytes=png, total_rows=2, src_row_count=2))
    renderer.render(c2)
    assert "1337;File=" not in out.getvalue()
    assert "\x1b[4;3H" in out.getvalue()  # old rect y=3 repainted
    delay = renderer.pending_image_delay()
    assert delay is not None and 0.11 <= delay <= 0.12

    # Before settle deadline elapses, still deferred.
    out.truncate(0)
    out.seek(0)
    now[0] = 10.08
    renderer.render(c2)
    assert "1337;File=" not in out.getvalue()

    # Once settle deadline elapses, pending_image_delay == 0.0 and next render snaps in ONE crisp OSC 1337.
    now[0] = 10.15
    assert renderer.pending_image_delay() == 0.0
    renderer.render(c2)
    assert "\x1b[3;3H\x1b]1337;File=inline=1;width=4;height=2;" in out.getvalue()
    assert renderer.pending_image_delay() is None

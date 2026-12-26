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

    assert narrow[0] <= 36 and narrow[1] <= 8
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

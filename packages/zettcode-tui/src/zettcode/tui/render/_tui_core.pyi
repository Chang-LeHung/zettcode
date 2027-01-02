"""Type stubs for the optional Rust ``_tui_core`` PyO3 extension."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TypeAlias

RawCell: TypeAlias = tuple[str, int, bool]
StyleTuple: TypeAlias = tuple[str | None, str | None, bool, bool, bool, bool, bool, bool, str | None]
HalfBlockSpan: TypeAlias = tuple[str, str, str | None]
HalfBlockRow: TypeAlias = list[HalfBlockSpan]
NativeImagePayload: TypeAlias = tuple[int, int, int, int, int, int, bytes]

class RustCanvas:
    @property
    def width(self) -> int: ...
    @property
    def height(self) -> int: ...
    def __init__(self, width: int, height: int) -> None: ...
    def clear(self, style_id: int = 0) -> None: ...
    def copy_from(self, other: RustCanvas) -> None: ...
    def blit_rect(
        self,
        source: RustCanvas,
        dst_x: int,
        dst_y: int,
        src_x: int = 0,
        src_y: int = 0,
        width: int | None = None,
        height: int | None = None,
    ) -> None: ...
    def blit_rect_self(
        self,
        dst_x: int,
        dst_y: int,
        src_x: int = 0,
        src_y: int = 0,
        width: int | None = None,
        height: int | None = None,
    ) -> None: ...
    def blit_row(
        self,
        source: RustCanvas,
        x: int,
        y: int,
        source_x: int = 0,
        source_y: int = 0,
        width: int | None = None,
    ) -> None: ...
    def blit_row_self(
        self,
        x: int,
        y: int,
        source_x: int = 0,
        source_y: int = 0,
        width: int | None = None,
    ) -> None: ...
    def fill(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        style_id: int,
        character: str = " ",
    ) -> None: ...
    def set_cell(self, x: int, y: int, character: str, style_id: int) -> int: ...
    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        style_id: int,
        max_width: int | None = None,
        tab_size: int = 4,
    ) -> int: ...
    def draw_spans(
        self,
        x: int,
        y: int,
        spans: Iterable[tuple[str, int]],
        max_width: int | None = None,
    ) -> int: ...
    def invert_range(self, x: int, y: int, width: int) -> None: ...
    def row_text(self, y: int, left: int, right: int) -> str: ...
    def get_cell_raw(self, x: int, y: int) -> RawCell | None: ...
    def get_row_raw(self, y: int) -> list[RawCell]: ...
    def set_cell_raw(
        self,
        x: int,
        y: int,
        glyph: str,
        style_id: int,
        continuation: bool,
    ) -> None: ...
    def dump(self) -> list[list[RawCell]]: ...

def register_style(
    foreground: str | None,
    background: str | None,
    bold: bool,
    italic: bool,
    dim: bool,
    strike: bool,
    reverse: bool,
    underline: bool = False,
    link: str | None = None,
) -> int: ...
def get_style(style_id: int) -> StyleTuple: ...
def register_wcwidth(func: Callable[[str], int]) -> None: ...
def render_diff(
    current: RustCanvas,
    previous: RustCanvas | None = None,
    depth: int = 16777216,
) -> tuple[str, bool]: ...
def rect_overlaps_diff(
    current: RustCanvas,
    previous: RustCanvas | None,
    x: int,
    y: int,
    cols: int,
    rows: int,
) -> bool: ...
def render_image_halfblocks(
    data: bytes,
    max_cols: int,
    max_rows: int,
    bg_hex: str | None = None,
    sextants: bool = True,
) -> tuple[int, int, list[HalfBlockRow]]: ...
def render_image_file_halfblocks(
    path: str,
    max_cols: int,
    max_rows: int,
    bg_hex: str | None = None,
    sextants: bool = True,
) -> tuple[int, int, list[HalfBlockRow]]: ...
def prepare_terminal_image_png(
    data: bytes,
    max_cols: int,
    max_rows: int,
    prefer_jpeg: bool = False,
) -> NativeImagePayload: ...
def prepare_terminal_image_file_png(
    path: str,
    max_cols: int,
    max_rows: int,
    prefer_jpeg: bool = False,
) -> NativeImagePayload: ...
def crop_terminal_image_rows(
    payload: bytes,
    row_start: int,
    row_count: int,
    total_rows: int,
    prefer_jpeg: bool = True,
) -> bytes: ...

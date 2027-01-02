"""ANSI differential renderer that writes only changed cell ranges."""

from __future__ import annotations

from base64 import b64encode
from collections import OrderedDict
from collections.abc import Callable
from io import StringIO
from time import monotonic
from typing import TextIO

from .canvas import Canvas, _rust_core
from .color import ColorDepth, encode_style
from .image import CanvasImage, detect_graphics_protocol
from .style import Cell, Style

#: Synchronized output (DEC private mode 2026). A terminal that knows it holds back the screen from the first byte
#: after ``BEGIN_SYNC`` to the ``END_SYNC``, then shows the whole frame at once; one that does not know it ignores
#: the mode, as any terminal ignores a private mode it has no name for. Without it, a terminal may refresh while a
#: frame is half parsed, and a quick drag shows what the frame was in the middle of: the old place erased and the
#: new one not yet painted.
BEGIN_SYNC = "\x1b[?2026h"
END_SYNC = "\x1b[?2026l"
#: DECTCEM hide and show, the pair this renderer moves the cursor with.
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"

#: Stands for "no frame has been written yet", which no cursor position equals.
_UNKNOWN = object()

_SGR_BY_DEPTH: dict[ColorDepth, dict[Style, str]] = {
    ColorDepth.MONO: {},
    ColorDepth.ANSI16: {},
    ColorDepth.ANSI256: {},
    ColorDepth.TRUECOLOR: {},
}
_SGR_CACHE_LIMIT = 16384
#: Maximum Kitty uploaded image IDs kept in terminal GPU memory before evicting oldest.
_KITTY_UPLOAD_LIMIT = 32
#: Maximum iTerm2 OSC 1337 encoded payloads (including scrolled row slices) kept in cache.
_ITERM_OSC_CACHE_LIMIT = 64
#: Base64 payload chunk size for Kitty Graphics Protocol transfers.
_KITTY_CHUNK_SIZE = 4096


def _encode_kitty_upload(image_id: int, png_bytes: bytes) -> str:
    """Encode a Kitty Graphics Protocol chunked PNG upload (transmit-only, quiet mode)."""
    encoded = b64encode(png_bytes).decode("ascii")
    if len(encoded) <= _KITTY_CHUNK_SIZE:
        return f"\x1b_Ga=t,f=100,i={image_id},q=2;{encoded}\x1b\\"
    parts: list[str] = []
    for offset in range(0, len(encoded), _KITTY_CHUNK_SIZE):
        chunk = encoded[offset : offset + _KITTY_CHUNK_SIZE]
        more = 1 if offset + _KITTY_CHUNK_SIZE < len(encoded) else 0
        if offset == 0:
            parts.append(f"\x1b_Ga=t,f=100,i={image_id},q=2,m={more};{chunk}\x1b\\")
        else:
            parts.append(f"\x1b_Gm={more},q=2;{chunk}\x1b\\")
    return "".join(parts)


#: OSC 8 hyperlink open/close delimiters (terminated with ST ``ESC \``).
_OSC8_CLOSE = "\x1b]8;;\x1b\\"


def _safe_osc8_url(url: str) -> str:
    """Strip terminal control characters from an OSC 8 target URL so untrusted text cannot escape."""
    return "".join(ch for ch in url if " " <= ch <= "~" or ord(ch) >= 0xA0)


def _cached_encode_style(style: Style, depth: ColorDepth) -> str:
    """Return the cached SGR sequence for ``(style, depth)``."""
    by_style = _SGR_BY_DEPTH.get(depth)
    if by_style is None:
        by_style = {}
        _SGR_BY_DEPTH[depth] = by_style
    sgr = by_style.get(style)
    if sgr is not None:
        return sgr
    if len(by_style) >= _SGR_CACHE_LIMIT:
        by_style.clear()
    sgr = encode_style(style, depth)
    by_style[style] = sgr
    return sgr


class DifferentialRenderer:
    """Write only changed cell ranges since the previous frame.

    The vocabulary is deliberately small: Erase in Display (``ED``), Cursor
    Position (``CUP``), Select Graphic Rendition (``SGR``), the cursor
    show/hide pair, and the begin/end of a synchronized update. Anything else
    would change a mode this renderer has no way to restore.

    A frame that paints something is one synchronized update, drawn with the
    cursor hidden and shown again where a widget wants it at the end, so a
    terminal that cannot hold the update back still does not show the cursor
    running across the cells as they are written.
    """

    def __init__(
        self,
        output: TextIO,
        *,
        color_depth: ColorDepth = ColorDepth.TRUECOLOR,
        image_protocol: str | None = None,
        image_settle_delay: float = 0.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        """Write frames to ``output`` at the given colour depth.

        Args:
            output: Text stream to write ANSI to; a real terminal or a StringIO
                in tests.
            color_depth: How precisely colours may be encoded.
            image_protocol: Native graphics protocol override (``"kitty"``, ``"iterm2"``,
                ``"none"``), or ``None`` to auto-detect on real TTY streams.
            image_settle_delay: Seconds to hold back stateless iTerm2 OSC 1337 re-emission
                while an already-shown image is actively scrolling, letting the Chafa cells
                glide smoothly at 60 FPS and snapping to native Retina pixels once scrolling
                settles. ``0.0`` emits immediately on every frame.
            clock: Monotonic clock used for ``image_settle_delay``.
        """
        self.output = output
        self.color_depth = color_depth
        self.previous: Canvas | None = None
        #: Where the cursor was left by the last frame (``None`` is hidden), or ``_UNKNOWN`` before any frame: a
        #: frame that changes no cell and wants the cursor where it already is has nothing to say.
        self._cursor: tuple[int, int] | None | object = _UNKNOWN
        self._image_protocol_override: str | None = image_protocol
        self._image_protocol: str = detect_graphics_protocol(output) if image_protocol is None else image_protocol
        self._image_settle_delay: float = max(0.0, float(image_settle_delay))
        self._clock: Callable[[], float] = clock
        self._kitty_uploaded: OrderedDict[int, int] = OrderedDict()
        # Maps stable slot (image_id, occurrence_idx) -> (pid, placement_state_tuple) for atomic in-place scroll updates.
        self._kitty_slots: dict[tuple[int, int], tuple[int, tuple[int, int, int, int, int, int, int]]] = {}
        self._kitty_next_pid: int = 1
        self._iterm_placed: tuple[tuple[int, int, int, int, int, int, int, int], ...] = ()
        self._iterm_seen: dict[tuple[int, int, int], tuple[int, int, int, int]] = {}
        self._iterm_settle_at: float | None = None
        self._iterm_osc_cache: OrderedDict[tuple[int, int, int, int, int, int], str] = OrderedDict()

    def pending_image_delay(self, *, now: float | None = None) -> float | None:
        """Return seconds until a deferred iTerm2 scroll-settle image repaint is due, or ``None``."""
        if self._iterm_settle_at is None:
            return None
        current = self._clock() if now is None else now
        return max(0.0, self._iterm_settle_at - current)

    def refresh_image_protocol(self) -> bool:
        """Re-evaluate the active graphics protocol when no explicit override was provided.

        Returns whether the protocol changed, resetting inline-image state when it did.
        """
        if self._image_protocol_override is not None:
            return False
        updated = detect_graphics_protocol(self.output)
        if updated == self._image_protocol:
            return False
        self.reset()
        self._image_protocol = updated
        return True

    def reset(self) -> None:
        """Forget the previous frame so the next render repaints everything."""
        if self._image_protocol == "kitty" and (self._kitty_slots or self._kitty_uploaded):
            try:
                self.output.write("\x1b_Ga=d,d=a,q=2;\x1b\\")
                self.output.flush()
            except OSError:
                pass
        self._kitty_uploaded.clear()
        self._kitty_slots.clear()
        self._iterm_placed = ()
        self._iterm_seen.clear()
        self._iterm_settle_at = None
        self._iterm_osc_cache.clear()
        self.previous = None
        self._cursor = _UNKNOWN

    def render(self, canvas: Canvas, *, cursor: tuple[int, int] | None = None) -> None:
        """Emit only the cells that differ from the previous frame.

        Args:
            canvas: The frame to display.
            cursor: Cell to place the terminal cursor on, or ``None`` to hide it.
                A size change on canvas forces a full repaint regardless.
        """
        full = self.previous is None or (self.previous.width, self.previous.height) != (canvas.width, canvas.height)
        if canvas._rust is not None and (self.previous is None or self.previous._rust is not None):
            prev_rust = None if self.previous is None else self.previous._rust
            body, painted = _rust_core.render_diff(canvas._rust, prev_rust, int(self.color_depth))
            self._finish_frame(body, painted, canvas, cursor, full=full)
            return

        parts: list[str] = []
        append = parts.append
        painted = False
        if full:
            # ED 2 erases the whole display. A resize renumbers every cell, so
            # diffing against the old frame would leave stale glyphs behind.
            append("\x1b[2J")
            painted = True
        depth = self.color_depth
        sgr_map = _SGR_BY_DEPTH.get(depth)
        if sgr_map is None:
            sgr_map = {}
            _SGR_BY_DEPTH[depth] = sgr_map
        sgr_get = sgr_map.get
        prev_cells = None if full or self.previous is None else self.previous.cells
        for y, row in enumerate(canvas.cells):
            previous_row = None if prev_cells is None else prev_cells[y]
            if previous_row is not None and previous_row == row:
                continue  # An untouched row costs no bytes at all.
            painted = True
            start, end = _changed_bounds(row, previous_row)
            # CUP carries a 1-based row and column; the canvas is 0-based.
            append(f"\x1b[{y + 1};{start + 1}H")
            active_style: Style | None = None
            active_link: str | None = None
            last_cell: Cell | None = None
            last_char = " "
            for cell in row[start : end + 1]:
                if cell is last_cell:
                    append(last_char)
                    continue
                if cell.continuation:
                    continue  # The wide glyph's leading cell painted this column.
                cell_style = cell.style
                if cell_style is not active_style and cell_style != active_style:
                    cell_link = cell_style.link
                    if cell_link != active_link:
                        if active_link is not None:
                            append(_OSC8_CLOSE)
                        if cell_link:
                            safe_url = _safe_osc8_url(cell_link)
                            if safe_url:
                                append(f"\x1b]8;;{safe_url}\x1b\\")
                                active_link = cell_link
                            else:
                                active_link = None
                        else:
                            active_link = None
                    sgr = sgr_get(cell_style)
                    if sgr is None:
                        sgr = _cached_encode_style(cell_style, depth)
                    append(sgr)
                    active_style = cell_style
                ch = cell.character or " "
                last_cell = cell
                last_char = ch
                append(ch)
            if active_link is not None:
                append(_OSC8_CLOSE)
            # SGR 0 resets colour and attributes before the next CUP, so a run
            # cannot bleed past the row it belongs to.
            append("\x1b[0m")
        self._finish_frame("".join(parts), painted, canvas, cursor, full=full)

    def _rect_repainted(self, canvas: Canvas, img: CanvasImage, *, full: bool) -> bool:
        """Return whether the current frame's text diff wrote across ``img``'s rectangle."""
        if full or self.previous is None:
            return True
        if canvas._rust is not None and self.previous._rust is not None and hasattr(_rust_core, "rect_overlaps_diff"):
            return bool(
                _rust_core.rect_overlaps_diff(canvas._rust, self.previous._rust, img.x, img.y, img.cols, img.rows)
            )
        x_end = min(canvas.width, img.x + img.cols)
        y_end = min(canvas.height, img.y + img.rows)
        for y in range(max(0, img.y), y_end):
            row = canvas.cells[y]
            prev_row = self.previous.cells[y]
            if row == prev_row:
                continue
            start, end = _changed_bounds(row, prev_row)
            if start < x_end and end >= img.x:
                return True
        return False

    def _repaint_rect(self, canvas: Canvas, x: int, y: int, cols: int, rows: int) -> str:
        """Emit the cells of ``canvas`` inside ``[x, x+cols) x [y, y+rows)`` to clear a removed inline image."""
        x0 = max(0, x)
        x1 = min(canvas.width, x + cols)
        y0 = max(0, y)
        y1 = min(canvas.height, y + rows)
        if x0 >= x1 or y0 >= y1:
            return ""
        depth = self.color_depth
        out = StringIO()
        cells = canvas.cells
        for ry in range(y0, y1):
            row = cells[ry]
            start = x0
            while start > 0 and row[start].continuation:
                start -= 1
            end = x1 - 1
            while end + 1 < canvas.width and row[end + 1].continuation:
                end += 1
            out.write(f"\x1b[{ry + 1};{start + 1}H")
            active_style: Style | None = None
            active_link: str | None = None
            for cell in row[start : end + 1]:
                if cell.continuation:
                    continue
                if cell.style is not active_style and cell.style != active_style:
                    out.write(_cached_encode_style(cell.style, depth))
                    active_style = cell.style
                raw_link = cell.style.link
                cell_link = _safe_osc8_url(raw_link) if raw_link is not None else None
                if cell_link == "":
                    cell_link = None
                if cell_link != active_link:
                    out.write(f"\x1b]8;;{cell_link}\x1b\\" if cell_link is not None else _OSC8_CLOSE)
                    active_link = cell_link
                out.write(cell.character or " ")
            if active_link is not None:
                out.write(_OSC8_CLOSE)
            out.write("\x1b[0m")
        return out.getvalue()

    def _repaint_uncovered_rect(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        cols: int,
        rows: int,
        covered: list[tuple[int, int, int, int]],
    ) -> list[tuple[int, int, int, int]]:
        """Return uncovered ``(rx0, ry, rx1, ry+1)`` strips of ``[x, x+cols) x [y, y+rows)``."""
        x0 = max(0, x)
        x1 = min(canvas.width, x + cols)
        y0 = max(0, y)
        y1 = min(canvas.height, y + rows)
        if x0 >= x1 or y0 >= y1:
            return []
        strips: list[tuple[int, int, int, int]] = []
        for ry in range(y0, y1):
            spans = [(x0, x1)]
            for cx0, cy0, cx1, cy1 in covered:
                if not (cy0 <= ry < cy1):
                    continue
                next_spans: list[tuple[int, int]] = []
                for sx0, sx1 in spans:
                    if cx1 <= sx0 or cx0 >= sx1:
                        next_spans.append((sx0, sx1))
                    else:
                        if sx0 < cx0:
                            next_spans.append((sx0, cx0))
                        if cx1 < sx1:
                            next_spans.append((cx1, sx1))
                spans = next_spans
                if not spans:
                    break
            for sx0, sx1 in spans:
                strips.append((sx0, ry, sx1, ry + 1))
        return strips

    def _emit_images(self, canvas: Canvas, *, painted: bool, full: bool) -> str:
        """Return native terminal graphics escape sequences for ``canvas.images``."""
        proto = self._image_protocol
        if proto not in ("kitty", "iterm2"):
            return ""
        images = canvas.images
        if proto == "kitty":
            # Assign each visible image a stable slot (image_id, occurrence_idx) so scrolling moves
            # and crops the same placement ID atomically in place without delete-then-create flicker.
            counts: dict[int, int] = {}
            desired_slots: dict[tuple[int, int], tuple[CanvasImage, tuple[int, int, int, int, int, int, int]]] = {}
            for img in images:
                occ = counts.get(img.image_id, 0)
                counts[img.image_id] = occ + 1
                state = (
                    img.x,
                    img.y,
                    img.cols,
                    img.rows,
                    img.src_row_start,
                    img.src_row_count,
                    img.total_rows,
                )
                desired_slots[(img.image_id, occ)] = (img, state)
            in_use_ids = {slot[0] for slot in desired_slots}
            out: list[str] = []

            # 1. Upload new image payloads and create/reposition active placements FIRST so the GPU
            #    atomically replaces moved placements with zero blank intermediate frame.
            for slot, (img, state) in desired_slots.items():
                existing = self._kitty_slots.get(slot)
                if (
                    existing is not None
                    and existing[1] == state
                    and not (painted and self._rect_repainted(canvas, img, full=full))
                ):
                    continue
                if img.image_id not in self._kitty_uploaded:
                    out.append(_encode_kitty_upload(img.image_id, img.png_bytes))
                    self._kitty_uploaded[img.image_id] = len(img.png_bytes)
                    self._kitty_uploaded.move_to_end(img.image_id)
                    if len(self._kitty_uploaded) > _KITTY_UPLOAD_LIMIT:
                        for candidate_id in list(self._kitty_uploaded):
                            if len(self._kitty_uploaded) <= _KITTY_UPLOAD_LIMIT:
                                break
                            if candidate_id not in in_use_ids:
                                self._kitty_uploaded.pop(candidate_id, None)
                                out.append(f"\x1b_Ga=d,d=I,i={candidate_id},q=2;\x1b\\")
                else:
                    self._kitty_uploaded.move_to_end(img.image_id)

                if existing is None:
                    pid = self._kitty_next_pid
                    self._kitty_next_pid = (self._kitty_next_pid % 0x7FFF_FFFF) + 1
                else:
                    pid = existing[0]
                self._kitty_slots[slot] = (pid, state)

                crop_params = ""
                if img.px_width > 0 and img.px_height > 0:
                    if img.total_rows > 0 and 0 < img.src_row_count < img.total_rows:
                        crop_y = (img.px_height * img.src_row_start) // img.total_rows
                        crop_y_end = (img.px_height * (img.src_row_start + img.src_row_count)) // img.total_rows
                        crop_h = max(1, min(img.px_height - crop_y, crop_y_end - crop_y))
                    else:
                        crop_y = 0
                        crop_h = img.px_height
                    crop_params = f",x=0,y={crop_y},w={img.px_width},h={crop_h}"
                out.append(
                    f"\x1b[{img.y + 1};{img.x + 1}H"
                    f"\x1b_Ga=p,i={img.image_id},p={pid}{crop_params},c={img.cols},r={img.rows},C=1,q=2;\x1b\\"
                )

            # 2. Delete ONLY slots that truly left the viewport (d=p keeps uploaded payload in GPU RAM).
            for slot in list(self._kitty_slots):
                if slot not in desired_slots:
                    pid, _ = self._kitty_slots.pop(slot)
                    out.append(f"\x1b_Ga=d,d=p,i={slot[0]},p={pid},q=2;\x1b\\")
            return "".join(out)

        # iTerm2 / VS Code OSC 1337:
        # - While an existing image is actively scrolling (same image_id/size, moved y/crop), hold
        #   back OSC 1337 until scroll momentum settles (`image_settle_delay`) so the underlying
        #   Chafa 4x6 cells glide smoothly at 60 FPS with zero async-decode blank flicker.
        # - Once settled (or on brand-new appearance / click-to-enlarge resize), clear any vacated
        #   strips and emit one crisp Retina OSC 1337 payload.
        prev_keys = self._iterm_placed
        prev_set = set(prev_keys)
        desired_keys = tuple(
            (
                img.image_id,
                img.x,
                img.y,
                img.cols,
                img.rows,
                img.src_row_start,
                img.src_row_count,
                img.total_rows,
            )
            for img in images
        )
        desired_set = set(desired_keys)
        new_seen = {
            (img.image_id, img.cols, img.total_rows): (img.x, img.y, img.src_row_start, img.src_row_count)
            for img in images
        }
        actively_scrolling = any(
            (prev_pos := self._iterm_seen.get(ident)) is not None and prev_pos != pos for ident, pos in new_seen.items()
        )
        self._iterm_seen = new_seen

        if self._image_settle_delay > 0.0 and images:
            now = self._clock()
            if actively_scrolling:
                self._iterm_settle_at = now + self._image_settle_delay
                self._iterm_placed = ()
                if full or not prev_keys:
                    return ""
                return "".join(
                    self._repaint_rect(canvas, ox, oy, ocols, orows) for _, ox, oy, ocols, orows, _, _, _ in prev_keys
                )
            if self._iterm_settle_at is not None:
                if now < self._iterm_settle_at:
                    self._iterm_placed = ()
                    if full or not prev_keys:
                        return ""
                    return "".join(
                        self._repaint_rect(canvas, ox, oy, ocols, orows)
                        for _, ox, oy, ocols, orows, _, _, _ in prev_keys
                    )
                self._iterm_settle_at = None
        else:
            self._iterm_settle_at = None

        self._iterm_placed = desired_keys
        desired_rects = [(img.x, img.y, img.x + img.cols, img.y + img.rows) for img in images]
        chunks: list[str] = []
        cleared_rects: list[tuple[int, int, int, int]] = []
        if not full:
            for old_key in prev_keys:
                if old_key not in desired_set:
                    _, ox, oy, ocols, orows, _, _, _ = old_key
                    for sx0, sy0, sx1, sy1 in self._repaint_uncovered_rect(canvas, ox, oy, ocols, orows, desired_rects):
                        cleared_rects.append((sx0, sy0, sx1, sy1))
                        chunks.append(self._repaint_rect(canvas, sx0, sy0, sx1 - sx0, sy1 - sy0))
        for key, img in zip(desired_keys, images, strict=True):
            ix1, iy1 = img.x + img.cols, img.y + img.rows
            overlapped_clear = any(
                img.x < rx1 and ix1 > rx0 and img.y < ry1 and iy1 > ry0 for rx0, ry0, rx1, ry1 in cleared_rects
            )
            if (
                key in prev_set
                and not overlapped_clear
                and not (painted and self._rect_repainted(canvas, img, full=full))
            ):
                continue
            payload_key = (img.image_id, img.cols, img.rows, img.src_row_start, img.src_row_count, img.total_rows)
            osc_body = self._iterm_osc_cache.get(payload_key)
            if osc_body is None:
                raw_bytes = img.png_bytes
                if (
                    img.total_rows > 0
                    and 0 < img.src_row_count < img.total_rows
                    and _rust_core is not None
                    and hasattr(_rust_core, "crop_terminal_image_rows")
                ):
                    try:
                        raw_bytes = bytes(
                            _rust_core.crop_terminal_image_rows(
                                img.png_bytes, img.src_row_start, img.src_row_count, img.total_rows, True
                            )
                        )
                    except BaseException as exc:  # noqa: BLE001 - fall back to uncropped payload
                        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                            raise
                        raw_bytes = img.png_bytes
                encoded = b64encode(raw_bytes).decode("ascii")
                osc_body = (
                    f"\x1b]1337;File=inline=1;width={img.cols};height={img.rows};"
                    f"preserveAspectRatio=1;doNotMoveCursor=1;size={len(raw_bytes)}:{encoded}\x07"
                )
                self._iterm_osc_cache[payload_key] = osc_body
                if len(self._iterm_osc_cache) > _ITERM_OSC_CACHE_LIMIT:
                    self._iterm_osc_cache.popitem(last=False)
            else:
                self._iterm_osc_cache.move_to_end(payload_key)
            chunks.append(f"\x1b[{img.y + 1};{img.x + 1}H{osc_body}")
        return "".join(chunks)

    def _finish_frame(
        self,
        body: str,
        painted: bool,
        canvas: Canvas,
        cursor: tuple[int, int] | None,
        *,
        full: bool = False,
    ) -> None:
        """Append native image overlays, cursor positioning, wrap in synchronized output, and flush."""
        image_ops = self._emit_images(canvas, painted=painted, full=full)
        if image_ops:
            body = f"{body}{image_ops}"
            painted = True
        tail = ""
        if cursor is None:
            # DECTCEM hide: no widget asked for the cursor this frame. A frame that painted hid it before the first
            # cell, so only a frame that painted nothing has to say so.
            if not painted:
                tail = HIDE_CURSOR
        else:
            x, y = cursor
            # Move first, then show: CUP on its own leaves the cursor hidden.
            tail = f"\x1b[{y + 1};{x + 1}H{SHOW_CURSOR}"
        if painted:
            # The cursor goes first, so a terminal that ignores the update still never shows it mid-frame; the
            # tail puts it back where a widget wants it.
            frame = f"{BEGIN_SYNC}{HIDE_CURSOR}{body}{tail}{END_SYNC}"
        elif cursor == self._cursor:
            # Nothing changed on the screen or at the cursor: there is nothing to send.
            self.previous = canvas
            return
        else:
            frame = f"{body}{tail}"
        self._cursor = cursor
        self.output.write(frame)
        self.output.flush()
        self.previous = canvas


def _changed_bounds(row: list[Cell], previous: list[Cell] | None) -> tuple[int, int]:
    """Return an inclusive column range that safely repaints every changed cell.

    Args:
        row: The row being painted.
        previous: The same row one frame earlier, or ``None`` when the frame is
            painted from scratch, in which case the whole row counts as changed.

    Returns:
        ``(start, end)``, both inclusive. The range is widened outward to whole
        glyphs, so it may cover cells that did not change; ``end < start`` means
        the rows are identical and nothing has to be painted.
    """
    length = len(row)
    if previous is None:
        return 0, length - 1

    start = 0
    while start < length:
        a = row[start]
        b = previous[start]
        if a is not b and a != b:
            break
        start += 1
    if start == length:
        # An empty range keeps this a total function: a caller that forgot to
        # skip an identical row gets "nothing to paint" instead of an IndexError.
        return 0, -1
    end = length - 1
    while end > start:
        a = row[end]
        b = previous[end]
        if a is not b and a != b:
            break
        end -= 1

    # A wide glyph occupies a leading cell plus one or more continuation cells.
    # Include its leader so replacing either half never leaves a stale terminal glyph.
    while start > 0 and (row[start].continuation or previous[start].continuation):
        start -= 1
    while end + 1 < length and (row[end + 1].continuation or previous[end + 1].continuation):
        end += 1
    return start, end

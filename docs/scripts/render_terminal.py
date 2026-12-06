"""Render a deterministic, offline conversation with the real TUI into SVG.

Run from the repository root with ``uv run python docs/scripts/render_terminal.py``.
The generated image is shared by the README and the documentation homepage.
No model is started, and all session files stay in a temporary directory.
"""

from __future__ import annotations

import argparse
import os
import tempfile
from collections.abc import Callable
from dataclasses import replace
from html import escape
from pathlib import Path
from unittest.mock import patch

from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.plugins.loader import load_terminal_plugins, terminal_plugins
from zettcode.app.ui.app import ZettCodeApp
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.core import ZettCodeEngine
from zettcode.engine.plugins.loader import screen_entry_points
from zettcode.plugin_api.state import ShellContext
from zettcode.presenters.brand import LOGO_PALETTE, LOGO_PIXELS
from zettcode.presenters.rows import ShellRows
from zettcode.tui import DARK, HEADER, Canvas


class PreviewRows(ShellRows):
    """Keep the real header presentation but never expose a temporary path."""

    def render_header_left(self, context: ShellContext) -> str:
        """Show the illustrative workspace instead of its temporary directory."""
        return f"  {HEADER} zettcode  ~/projects/api"


def preview_plugins() -> tuple[object, ...]:
    """The built-in plugins, with the illustrative header rows in place of the shell's own.

    Everything else a run loads is kept: the presenters that draw the rows, and the palettes. Only the header
    changes, and it changes because the workspace in a documented picture is not the temporary directory the
    preview happens to run in.
    """
    return (PreviewRows(),)


def api_users_body() -> str:
    """The file the sample conversation reads: short enough to show, real enough to count lines for."""
    return "\n".join(
        [
            "from fastapi import APIRouter, HTTPException",
            "",
            "router = APIRouter()",
            '@router.get("/users")',
        ]
    )


def preview(dress: Callable[[ZettCodeApp], None] | None = None) -> Canvas:
    """Paint one sample conversation without a terminal, network, or user store.

    Args:
        dress: Called with the shell once the conversation is scripted and before it is painted, for a picture
            that shows the same conversation with something open over it — the approval prompt, say.
    """
    previous = Path.cwd()
    runtime: ZettCodeEngine | None = None
    with tempfile.TemporaryDirectory(prefix="zettcode-docs-") as directory:
        try:
            workspace = Path(directory)
            config = ZettCodeConfig(
                workspace=workspace,
                store=workspace / "sessions",
                models=(ModelConfig(model="example-model", display_model="Your model", token="example-token"),),
                # The picture shows the companion: it is off in a real start, and the penguin is the one the README wears.
                pet="penguin",
                statusline_hidden=(),
                skills_enabled=False,
                mcp_enabled=False,
            )
            runtime = ZettCodeEngine.preview(config, terminal_plugins)
            runtime.plugins = load_terminal_plugins(
                config, builtins=preview_plugins(), entry_points=screen_entry_points()
            )
            app = ZettCodeApp(TerminalAgent(runtime), theme=replace(DARK, background="#232a2e"))
            clock = [0.0]
            app.transcript.clock = lambda: clock[0]
            transcript = app.transcript
            transcript.begin_turn("Add limit/offset pagination to GET /users, and cover it with a test.")
            transcript.start_thinking()
            transcript.append_thinking("I’ll check the route and tests, then add validated pagination.")
            clock[0] = 1.2
            transcript.complete_thinking()
            for call_id, tool, arguments, output in (
                ("read", "read_file", {"file_path": "src/api/users.py"}, api_users_body()),
                (
                    "edit",
                    "edit",
                    {
                        "file_path": "src/api/users.py",
                        "old_string": '@router.get("/users")',
                        "new_string": (
                            '@router.get("/users")\n'
                            "async def list_users(limit: int = Query(20, le=100), offset: int = 0):"
                        ),
                    },
                    "",
                ),
                ("test", "bash", {"command": "pytest tests/test_users.py -q"}, "6 passed in 0.24s"),
            ):
                transcript.start_tool(call_id, tool, arguments)
                clock[0] += 1.0
                transcript.complete_tool(call_id, output, wait=False)
            transcript.append_answer(
                "Added pagination to **GET /users**.\n\n"
                "- `limit` defaults to 20, capped at 100; `offset` starts at 0 and both are validated.\n\n"
                "All six tests pass, including the new pagination checks."
            )
            transcript.settle_wait("Processed for 12s · 09:41")
            app._session_title = "Pagination for /users"
            app.app.resize(100, 41)
            app.app.mount()
            if dress is not None:
                dress(app)
                app.app.request_layout()
            # The checked-in preview shows the Mac shortcut, regardless of the host that renders it.
            with patch("zettcode.presenters.labels.OPTION", "option"):
                return app.app.render()
        finally:
            os.chdir(previous)
            if runtime is not None:
                # The session's lock file is open until it is released, and Windows will not delete an open file.
                runtime.session_locks.release()


#: What a screen reader announces for the home page's picture; the other pictures name themselves.
DEFAULT_TITLE = "ZettCode — illustrative conversation rendered with the actual terminal widgets"

#: Block characters drawn as rectangles, as ``(left, top, width, height)`` in a 10 × 20 cell. The left
#: eighths are what a bar's partial cell is drawn with.
BLOCKS = {
    "█": (0, 0, 10, 20),
    "▀": (0, 0, 10, 10),
    "▄": (0, 10, 10, 10),
    "▐": (5, 0, 5, 20),
    "▌": (0, 0, 5, 20),
    "▏": (0, 0, 1.25, 20),
    "▎": (0, 0, 2.5, 20),
    "▍": (0, 0, 3.75, 20),
    "▋": (0, 0, 6.25, 20),
    "▊": (0, 0, 7.5, 20),
    "▉": (0, 0, 8.75, 20),
}

#: Shade characters drawn as a whole cell at this much of the foreground; the empty track of a bar is the lightest.
SHADES = {"░": 0.25, "▒": 0.5, "▓": 0.75}


def svg(canvas: Canvas, title: str = DEFAULT_TITLE) -> str:
    """Serialize cell colours and glyphs without ANSI or external font assets."""
    cell_width, cell_height = 10, 20
    width, height = canvas.width * cell_width, canvas.height * cell_height
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" '
        'shape-rendering="crispEdges">',
        f"<title>{escape(title)}</title>",
        f'<rect width="{width}" height="{height}" fill="#232a2e"/>',
        '<g font-family="SFMono-Regular,Consolas,Liberation Mono,monospace" font-size="16" xml:space="preserve">',
    ]
    for row_index, row in enumerate(canvas.cells):
        for column, cell in enumerate(row):
            if cell.continuation:
                continue
            offset_x, offset_y = column * cell_width, row_index * cell_height
            style = cell.style
            if style.background and style.background != "#232a2e":
                parts.append(f'<rect x="{offset_x}" y="{offset_y}" width="10" height="20" fill="{style.background}"/>')
            if cell.character.strip():
                block = BLOCKS.get(cell.character)
                if block is not None:
                    left, top, block_width, block_height = block
                    parts.append(
                        f'<rect x="{offset_x + left:g}" y="{offset_y + top}" width="{block_width:g}" '
                        f'height="{block_height}" fill="{style.foreground or DARK.text}"/>'
                    )
                    continue
                shade = SHADES.get(cell.character)
                if shade is not None:
                    # A shade is the foreground over the background at a fixed strength, so it reads the same
                    # in every font instead of as whatever dither the font's glyph happens to draw.
                    parts.append(
                        f'<rect x="{offset_x}" y="{offset_y}" width="10" height="20" '
                        f'fill="{style.foreground or DARK.text}" fill-opacity="{shade}"/>'
                    )
                    continue
                weight = ' font-weight="700"' if style.bold else ""
                italic = ' font-style="italic"' if style.italic else ""
                parts.append(
                    f'<text x="{offset_x}" y="{offset_y + 16}" fill="{style.foreground or DARK.text}"{weight}{italic}>'
                    f"{escape(cell.character)}</text>"
                )
    parts.extend(("</g>", "</svg>"))
    return "\n".join(parts) + "\n"


def logo_svg() -> str:
    """Export the optional pixel-art rider as an SVG with transparent margins."""
    pixel_size = 2
    canvas_size = max(len(LOGO_PIXELS[0]), len(LOGO_PIXELS)) * pixel_size + 4
    offset_x = (canvas_size - len(LOGO_PIXELS[0]) * pixel_size) // 2
    offset_y = (canvas_size - len(LOGO_PIXELS) * pixel_size) // 2
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_size} {canvas_size}" fill="none" '
        'shape-rendering="crispEdges">',
        "<title>ZettCode pixel robot</title>",
    ]
    for pixel, colour in LOGO_PALETTE.items():
        paths: list[str] = []
        for row, pixels in enumerate(LOGO_PIXELS):
            column = 0
            while column < len(pixels):
                if pixels[column] != pixel:
                    column += 1
                    continue
                start = column
                while column < len(pixels) and pixels[column] == pixel:
                    column += 1
                length = (column - start) * pixel_size
                paths.append(
                    f"M{offset_x + start * pixel_size} {offset_y + row * pixel_size}h{length}v{pixel_size}h-{length}Z"
                )
        parts.append(f'<path d="{"".join(paths)}" fill="{colour}"/>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def main() -> None:
    """Write the preview and optional logo only to the selected asset paths."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("docs/public/terminal.svg"))
    parser.add_argument("--logo-output", type=Path, help="also regenerate the optional pixel-art logo")
    args = parser.parse_args()
    canvas = preview()
    args.output.write_text(svg(canvas), encoding="utf-8")
    if args.logo_output is not None:
        args.logo_output.write_text(logo_svg(), encoding="utf-8")


if __name__ == "__main__":
    main()

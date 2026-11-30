"""The pixel sword-riding robot shared by the terminal banner and documentation assets.

Each character is one square pixel of the robot, its flowing ribbon, the
jade-to-gold flying sword, and golden sparks; ``.`` is transparent. One
eighteen-by-twelve map drives every rendering; the terminal holds two vertically
stacked pixels per cell for a six-row mark, and the documentation scales those
same pixels without resampling them. The brand colours stay fixed in both
themes; only the surrounding text follows the reader's palette.
"""

from __future__ import annotations

from zettcode.plugin_api.pets import pixel_lines
from zettcode.tui.render.style import TextLine

LOGO_PALETTE: dict[str, str] = {
    "H": "#b4ead0",
    "G": "#7fcca0",
    "S": "#4a9a6e",
    "E": "#3a7d5a",
    "D": "#192922",
    "I": "#e2fbdc",
    "p": "#ff9f8a",
    "m": "#f7c987",
    "r": "#5fca94",
    "R": "#3fa877",
    "W": "#d8f3ea",
    "C": "#7fcabd",
    "Y": "#f5c451",
    "O": "#e88b1a",
    "g": "#2b8f5e",
    "K": "#9cd2c4",
}

LOGO_PIXELS: tuple[str, ...] = (
    ".....HHHHHHH......",
    "....HGGGGGGGS...Y.",
    "...EGDDDDDDDGE....",
    "..rEGDIIDDIIGE..O.",
    ".rrEGDDDDDDDGE....",
    "rr.EGDpDmmDpGE..Y.",
    "...r.RRRRRRR...YO.",
    "......GGGGG..WYYO.",
    ".....SG..GSWWCYY..",
    "....K....WWCCY....",
    ".ggKKWWWWWCC......",
    "g..K..CCC.........",
)


def logo_lines() -> tuple[TextLine, ...]:
    """Return the full-size mark: :data:`LOGO_PIXELS` in :data:`LOGO_PALETTE`, six rows of cells."""
    return pixel_lines(LOGO_PIXELS, LOGO_PALETTE)


LOGO_LINES: tuple[TextLine, ...] = logo_lines()

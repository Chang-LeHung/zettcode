"""One word a command takes first, re-exported from the zero-dependency engine leaf :mod:`zettcode.subcommand`.

The completion menu uses it, and so does a plain command registered for a process with no screen; importing this
module must not import the terminal, which is why it is not defined beside ``Widget`` in :mod:`.commands`.
"""

from __future__ import annotations

from zettcode.subcommand import Subcommand, _normalized_modes

__all__ = ["Subcommand", "_normalized_modes"]

"""The headless just-in-time harness of ZettCode: plugin, switchable extension, workspace/library storage, and plain ``/harness``.

A part of the program that lives in a distribution of its own, found through the ``zettcode.plugin`` entry point.
``[harness] jit`` in the configuration decides whether a run starts with it on (it does, unless that is ``false``).
The extension (:mod:`zettcode.jit_harness.extension`) imports the framework's harness lazily when the agent is built.
This distribution has no dependency on ``zettcode-tui`` or ``zettcode-plugin-api``; the terminal's interactive
``/harness`` browser lives in :mod:`zettcode.jit_harness_tui`.
"""

from __future__ import annotations

from .plugin import Harness

__all__ = ["Harness"]

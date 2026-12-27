"""Terminal ``/harness`` browser page and interactive command for ZettCode's just-in-time harness.

Published under ``zettcode.tui`` so headless front ends (SDK, server, gateway, daemons) never pull in ``zettcode-tui``
or ``zettcode-plugin-api``.
"""

from __future__ import annotations

from .command import HarnessCommand
from .page import HarnessPage, HarnessTarget, TableRow, TableView

__all__ = ["HarnessCommand", "HarnessPage", "HarnessTarget", "TableRow", "TableView"]

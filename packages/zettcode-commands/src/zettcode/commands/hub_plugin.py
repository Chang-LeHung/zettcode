"""The optional ``hub`` terminal plugin: exposes ``/hub`` outside ``REQUIRED_TUI_PLUGINS``.

Unbundled from :class:`~zettcode.commands.plugin.CommandsPlugin` so readers may turn it off with
``[plugins] disable = ["hub"]`` without disturbing core commands (``/plugins``, ``/model``, ``/resume``).
"""

from __future__ import annotations

from .hub import HubCommand

__all__ = ["HubPlugin"]


class HubPlugin(HubCommand):
    """``/hub``: session graph, live sessions, daemons, subdaemons, and history."""

    name = "hub"
    description = "Sessions, daemons, and message graph (/hub)"

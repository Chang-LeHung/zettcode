"""Background agents: a session with nobody at the keyboard, which other sessions reach with ``send_message``.

    zettcode daemon spawn          # start one; it prints the session id it is messaged by
    zettcode daemon list           # every daemon on this machine, alive or dead
    zettcode daemon kill <id>      # stop one, and remove its record; the session stays

A daemon is an ordinary session — stored where every session is, resumable in the terminal afterwards — plus a
record of its process under ``~/.zettcode/daemon/<workspace>/<session-id>/`` (:mod:`.state`) and the loop that
answers messages (:mod:`.run`). :mod:`.process` starts it detached and stops it; :mod:`.cli` is the command.
"""

from __future__ import annotations

from zettcode.engine.plugins.children import CHILD_STATE_ENV, PLUGIN_ARGS_ENV

HARNESS_AGY = "agy"

#: Native daemon shell levels. ``ask`` uses live approvals in the terminal inbox.
PERMISSIONS = ("deny", "ask", "safe", "full")
#: External modes are validated against the selected adapter before starting it.
SPAWN_PERMISSIONS = (*PERMISSIONS, "sandbox", "auto", "read-only", "workspace-write")
COLLABORATION_MODES = ("default", "plan")

__all__ = [
    "CHILD_STATE_ENV",
    "COLLABORATION_MODES",
    "PERMISSIONS",
    "PLUGIN_ARGS_ENV",
    "SPAWN_PERMISSIONS",
    "cli",
    "process",
    "run",
    "state",
]

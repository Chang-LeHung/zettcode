"""How a message asks to be handled by a recipient that is busy with a request.

A leaf with no imports, so the broker, the SDK, the server and the shell can name the two modes without one of them
depending on another. The broker's protocol re-exports these names, because that is where they are checked; an
unknown value is refused there, and a missing one means :data:`MODE_STEER`.
"""

from __future__ import annotations

#: Hand the message to the request that is running, so it changes course.
MODE_STEER = "steer"

#: Wait until the request that is running ends.
MODE_FOLLOWUP = "followup"

MODES = (MODE_STEER, MODE_FOLLOWUP)


def approval_mode_for_permission(permission: str) -> str:
    """Map a UI/SDK shell permission level (``deny``/``ask``/``safe``/``full``) to the server ``approvals.mode``.

    ``zettcode-server`` accepts ``"deny"``, ``"auto"``, ``"commands"``, or ``"ask"`` on ``POST /prompts`` and
    ``POST /runs/resume``; UI permissions ``"full"`` and ``"safe"`` must never be sent verbatim.
    """
    raw = permission.strip().lower()
    if raw in ("full", "auto"):
        return "auto"
    if raw == "deny":
        return "deny"
    if raw == "commands":
        return "commands"
    return "ask"


__all__ = ["MODE_FOLLOWUP", "MODE_STEER", "MODES", "approval_mode_for_permission"]

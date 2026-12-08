"""Background agents: a session with nobody at the keyboard, which other sessions reach with ``send_message``.

    zettcode daemon spawn          # start one; it prints the session id it is messaged by
    zettcode daemon list           # every daemon on this machine, alive or dead
    zettcode daemon kill <id>      # stop one, and remove its record; the session stays

A daemon is an ordinary session — stored where every session is, resumable in the terminal afterwards — plus a
record of its process under ``~/.zettcode/daemon/<workspace>/<session-id>/`` (:mod:`.state`) and the loop that
answers messages (:mod:`.run`). :mod:`.process` starts it detached and stops it; :mod:`.cli` is the command.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from zettcode.engine.plugins.children import CHILD_STATE_ENV, PLUGIN_ARGS_ENV
from zettcode.wire import HARNESS_CLAUDE_CODE, HARNESS_ZETTCODE

if TYPE_CHECKING:
    from zettcode.harness import Harness

#: The shell levels a daemon can be given. There is no ``ask``: nobody is there to answer it.
PERMISSIONS = ("deny", "safe", "full")


@dataclass(frozen=True, slots=True)
class ExternalBackend:
    title: str
    load: Callable[[], Harness]
    startup_timeout: float = 30.0


def _claude() -> Harness:
    from zettcode.harness_claude import ClaudeHarness

    return ClaudeHarness()


EXTERNAL_BACKENDS = {HARNESS_CLAUDE_CODE: ExternalBackend("Claude Code", _claude)}
HARNESSES = (HARNESS_ZETTCODE, *EXTERNAL_BACKENDS)


def external_harness_title(value: object) -> str:
    """Display a known backend's title or an unknown harness ID; native sessions have no external title."""
    if not isinstance(value, str) or not value or value == HARNESS_ZETTCODE:
        return ""
    backend = EXTERNAL_BACKENDS.get(value)
    return backend.title if backend is not None else value


__all__ = [
    "CHILD_STATE_ENV",
    "EXTERNAL_BACKENDS",
    "HARNESSES",
    "PERMISSIONS",
    "PLUGIN_ARGS_ENV",
    "ExternalBackend",
    "cli",
    "external_harness_title",
    "process",
    "run",
    "state",
]

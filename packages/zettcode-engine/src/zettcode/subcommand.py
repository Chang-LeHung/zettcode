"""One word a command takes first, kept apart from the widgets the rest of the command contract names.

The completion menu uses it, and so does a plain command registered for a process with no screen; importing this
module must not import the terminal or the agent runtime, so it lives as an engine leaf alongside
:mod:`zettcode.plugin_tui` and :mod:`zettcode.session_mode`.
"""

from __future__ import annotations

from dataclasses import dataclass

from zettcode.session_mode import normalize_session_mode

__all__ = ["Subcommand"]


def _normalized_modes(value: object) -> tuple[str, ...]:
    """Return ``value`` as a tuple of normalized mode names, refusing a bare string or an invalid name.

    ``matches_mode`` compares the names as given, so ``("BOT",)`` would silently never match and a bare
    ``"bot"`` would be read as its characters. Both are mistakes worth failing at creation for.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        raise ValueError(f"Session modes must be a tuple of mode names, not a string: {value!r}")
    if not isinstance(value, (tuple, list, set, frozenset)):
        raise ValueError(f"Session modes must be a tuple of mode names, not {type(value).__name__}")
    return tuple(normalize_session_mode(item) for item in value)


@dataclass(frozen=True, slots=True)
class Subcommand:
    """One word a command takes first, offered by the completion menu once the command is typed.

    Attributes:
        name: The word as typed (``"add"``); it replaces what the reader has typed after the command.
        description: One-line summary shown beside it in the menu.
        needs_more: The word is only the start of an argument (``/config add`` still asks which
            provider). Enter on it fills it in and leaves the rest to the reader; without this,
            Enter on it runs the command with it, as for a model or a level that says everything.
        current: The word names what is in force now. The menu marks it and opens with it highlighted,
            so Enter straight after the space changes nothing.
        modes: Optional session modes (e.g. ``("bot",)``) in which this subcommand is offered by completion.
            Empty means all session modes.
    """

    name: str
    description: str = ""
    needs_more: bool = False
    current: bool = False
    modes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "modes", _normalized_modes(self.modes))

    def matches_mode(self, mode: str) -> bool:
        """Return whether this subcommand should be offered for ``mode``."""
        return not self.modes or mode in self.modes

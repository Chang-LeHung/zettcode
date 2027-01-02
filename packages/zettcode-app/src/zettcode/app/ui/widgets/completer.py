"""Completion for the composer's slash commands and ``@`` resources."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from zettcode.mentions import MentionRegistry
from zettcode.plugin_api.commands import Command
from zettcode.tui import Completer, CompletionItem

if TYPE_CHECKING:
    from ..input_surface import InputSurface

#: A draft's text before the word under the cursor, when that word is the one right after a command.
COMMAND_PREFIX = re.compile(r"(/\S+)[ \t]+")


class CommandCompleter(Completer):
    """Complete the slash commands, their first word, and ``@`` resources on the cursor's line.

    A leading ``/`` filters the commands; a leading ``@`` filters the resources
    the mention providers offer, skills among them. After a command that lists
    subcommands and a space, the menu offers those (``/config `` then ``add``,
    ``remove``, ...). Any further space ends the suggestion: ``/resume abc``
    has moved on to a session id, so the menu steps aside instead of filtering
    anything down to nothing.
    """

    def __init__(
        self,
        commands: Sequence[Command] = (),
        mentions: MentionRegistry | None = None,
        *,
        offer_mentions: Callable[[], bool] | None = None,
        subcommand_items: Callable[[Command, tuple[CompletionItem, ...]], tuple[CompletionItem, ...]] | None = None,
        surface: Callable[[], InputSurface] | None = None,
    ) -> None:
        """Let the host adjust subcommand items or delegate completion to an active ``InputSurface``."""
        self.commands = tuple(commands)
        self.mentions = mentions
        self.offer_mentions = offer_mentions
        self.subcommand_items = subcommand_items
        self._surface = surface

    def __call__(self, text: str, position: int) -> tuple[CompletionItem, ...]:
        """Return the matching commands for the token ending at ``position``.

        Args:
            text: Full draft, newlines included.
            position: Cursor as a code-point index into ``text``.
        """
        # The token is the run of non-space characters under the cursor, so an
        # ``@`` resource is still offered when it sits inside a sentence.
        pos = min(max(position, 0), len(text))
        start = pos
        while start > 0 and not text[start - 1].isspace():
            start -= 1
        token = text[start:pos]
        if self._surface is not None:
            if token.startswith("@"):
                return self._surface().mention_items(token[1:])
            if token.startswith("/") and not any(character.isspace() for character in token):
                return self._surface().slash_items(token)
            if not text.startswith("/"):
                return ()
            match = COMMAND_PREFIX.fullmatch(text[:start])
            if match is None or any(character.isspace() for character in token):
                return ()
            return self._surface().subcommand_items(match.group(1), token)
        if token.startswith("@"):
            if self.mentions is None or (self.offer_mentions is not None and not self.offer_mentions()):
                return ()
            return tuple(
                CompletionItem(mention.token, description=mention.description, type=mention.kind)
                for mention in self.mentions.candidates(token[1:])
            )
        if not token.startswith("/") or any(character.isspace() for character in token):
            return self._subcommands(text[:start], token)
        return tuple(
            CompletionItem(command.name, description=command.description, type=command.type)
            for command in self.commands
            if command.name.startswith(token)
        )

    def _subcommands(self, before: str, token: str) -> tuple[CompletionItem, ...]:
        """Return the words a command takes first, when the cursor is on the word right after its name.

        Only the second word of the draft is offered: ``before`` must be nothing but a command and the
        spaces after it. A word further on is the command's own argument (a session id, a model's
        settings), which the menu has no business filtering.
        """
        match = COMMAND_PREFIX.fullmatch(before)
        if match is None or any(character.isspace() for character in token):
            return ()
        command = next((command for command in self.commands if command.name == match.group(1)), None)
        if command is None:
            return ()
        items = tuple(
            CompletionItem(
                option.name,
                description=" ".join(
                    part for part in (option.description, "(current)" if option.current else "") if part
                ),
                final=not option.needs_more,
                current=option.current,
            )
            for option in command.options()
            if option.name.startswith(token)
        )
        if self.subcommand_items is None:
            return items
        return tuple(item for item in self.subcommand_items(command, items) if item.value.startswith(token))

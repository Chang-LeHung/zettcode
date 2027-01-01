"""Harness-scoped slash commands, ``@`` mentions, and submit routing."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from zettcode.harness import HarnessCommand, HarnessInputCatalog, HarnessMention
from zettcode.mention import MentionProvider, MentionRegistry
from zettcode.plugin_api.commands import Command, CommandContext, CommandResult
from zettcode.session_mode import MODE_GENERAL
from zettcode.tui import CompletionItem

#: Cross-harness session commands always owned by ZettCode, never forwarded to an external harness.
HOST_SESSION_COMMANDS = frozenset({"/model", "/new", "/resume"})

#: Terminal shell commands owned by ZettCode across all harnesses.
HOST_SHELL_COMMANDS = frozenset(
    {
        "/bash",
        "/broker",
        "/codex",
        "/config",
        "/context",
        "/effort",
        "/export",
        "/help",
        "/hub",
        "/keybinds",
        "/permission",
        "/pet",
        "/plugins",
        "/quit",
        "/exit",
        "/sidebar",
        "/statusline",
        "/theme",
        "/title",
        "/tree",
        "/usage",
    }
)

#: All slash commands reserved by the ZettCode host regardless of active harness.
HOST_RESERVED_COMMANDS = HOST_SESSION_COMMANDS | HOST_SHELL_COMMANDS

#: Slash commands explicitly blocked in external harnesses to avoid desynchronizing host session state.
EXTERNAL_BLOCKED_COMMANDS = frozenset({"/clear"})

SubcommandAdjuster = Callable[[Command, tuple[CompletionItem, ...]], tuple[CompletionItem, ...]]


@dataclass(frozen=True, slots=True)
class HostCommandRoute:
    command: Command
    argument: str


@dataclass(frozen=True, slots=True)
class BlockedCommandRoute:
    name: str
    reason: str


@dataclass(frozen=True, slots=True)
class HarnessCommandRoute:
    command: HarnessCommand
    argument: str
    raw: str


@dataclass(frozen=True, slots=True)
class PromptRoute:
    text: str
    expand_host_mentions: bool


SubmitRoute = HostCommandRoute | BlockedCommandRoute | HarnessCommandRoute | PromptRoute


def _split_line(value: str) -> tuple[str, str]:
    name, argument = (value.split(None, 1) + [""])[:2] if value.strip() else ("", "")
    return name, argument.strip()


def _subcommand_completions(
    command: Command,
    prefix: str,
    adjuster: SubcommandAdjuster | None,
    *,
    mode: str = MODE_GENERAL,
) -> tuple[CompletionItem, ...]:
    items = tuple(
        CompletionItem(
            option.name,
            description=" ".join(part for part in (option.description, "(current)" if option.current else "") if part),
            final=not option.needs_more,
            current=option.current,
        )
        for option in command.options()
        if option.matches_mode(mode) and option.name.startswith(prefix)
    )
    if adjuster is None:
        return items
    return tuple(item for item in adjuster(command, items) if item.value.startswith(prefix))


async def _noop_harness_handler(_context: CommandContext) -> CommandResult:
    return CommandResult()


def _harness_command_description(command: HarnessCommand) -> str:
    parts = [part for part in (command.description, command.hint) if part]
    return " · ".join(parts) if parts else "harness command"


class InputSurface(ABC):
    """Per-harness view of slash commands, ``@`` mentions, and submission routing."""

    @abstractmethod
    def slash_items(self, prefix: str) -> tuple[CompletionItem, ...]:
        """Return matching ``/`` completion items for ``prefix``."""

    @abstractmethod
    def subcommand_items(self, command_name: str, prefix: str) -> tuple[CompletionItem, ...]:
        """Return matching second-word options for ``command_name``."""

    @abstractmethod
    def mention_items(self, query: str) -> tuple[CompletionItem, ...]:
        """Return matching ``@`` completion items for ``query`` (without leading ``@``)."""

    @abstractmethod
    def is_command(self, name: str) -> bool:
        """Return whether ``name`` is a valid slash command on this surface."""

    @abstractmethod
    def is_mention(self, token: str) -> bool:
        """Return whether ``token`` (with leading ``@``) is a valid mention on this surface."""

    @abstractmethod
    def help_commands(self) -> tuple[Command, ...]:
        """Return commands to display in ``/help`` for this surface."""

    @abstractmethod
    def route_submit(self, value: str) -> SubmitRoute:
        """Classify a submitted composer draft for execution."""


class NativeInputSurface(InputSurface):
    """Input surface for ZettCode's own native harness."""

    def __init__(
        self,
        commands: Callable[[], Sequence[Command]],
        mentions: Callable[[], MentionRegistry | None],
        *,
        subcommand_items: SubcommandAdjuster | None = None,
        session_mode: Callable[[], str] | None = None,
    ) -> None:
        self._commands = commands
        self._mentions = mentions
        self._subcommand_items = subcommand_items
        self._session_mode = session_mode

    def _current_mode(self) -> str:
        if self._session_mode is None:
            return MODE_GENERAL
        return self._session_mode() or MODE_GENERAL

    def _visible_commands(self) -> tuple[Command, ...]:
        mode = self._current_mode()
        return tuple(command for command in self._commands() if command.matches_mode(mode))

    def _lookup(self, name: str) -> Command | None:
        return next((command for command in self._visible_commands() if command.name == name), None)

    def _lookup_any(self, name: str) -> Command | None:
        return next((command for command in self._commands() if command.name == name), None)

    def slash_items(self, prefix: str) -> tuple[CompletionItem, ...]:
        return tuple(
            CompletionItem(command.name, description=command.description, type=command.type)
            for command in self._visible_commands()
            if command.name.startswith(prefix)
        )

    def subcommand_items(self, command_name: str, prefix: str) -> tuple[CompletionItem, ...]:
        command = self._lookup(command_name)
        if command is None:
            return ()
        return _subcommand_completions(command, prefix, self._subcommand_items, mode=self._current_mode())

    def mention_items(self, query: str) -> tuple[CompletionItem, ...]:
        registry = self._mentions()
        if registry is None:
            return ()
        return tuple(
            CompletionItem(mention.token, description=mention.description, type=mention.kind)
            for mention in registry.candidates(query)
        )

    def is_command(self, name: str) -> bool:
        return self._lookup(name) is not None

    def is_mention(self, token: str) -> bool:
        registry = self._mentions()
        return registry is not None and registry.expand_token(token) is not None

    def help_commands(self) -> tuple[Command, ...]:
        return self._visible_commands()

    def route_submit(self, value: str) -> SubmitRoute:
        if value.startswith("/"):
            name, argument = _split_line(value)
            command = self._lookup(name)
            if command is not None:
                return HostCommandRoute(command, argument)
            restricted = self._lookup_any(name)
            if restricted is not None:
                allowed = "/".join(restricted.modes)
                return BlockedCommandRoute(
                    restricted.name,
                    f"{restricted.name} is only available in {allowed} sessions.",
                )
        return PromptRoute(value, expand_host_mentions=True)


class ExternalInputSurface(InputSurface):
    """Input surface for an external harness: host-reserved commands plus vendor slash/``@`` items."""

    def __init__(
        self,
        harness_id: str,
        harness_title: str,
        host_commands: Sequence[Command],
        catalog: HarnessInputCatalog,
        *,
        file_mentions: MentionProvider | None = None,
        subcommand_items: SubcommandAdjuster | None = None,
        on_discover: Callable[[], None] | None = None,
        session_mode: str = MODE_GENERAL,
        effort_supported: bool = True,
        has_turns: bool = True,
        btw_supported: bool = True,
    ) -> None:
        self.harness_id = harness_id
        self.harness_title = harness_title
        self._session_mode = session_mode or MODE_GENERAL
        self._effort_supported = effort_supported
        self._has_turns = has_turns
        self._btw_supported = btw_supported
        self._all_host = tuple(host_commands)
        self._allowed_host = tuple(
            command
            for command in self._all_host
            if (
                (
                    command.name in HOST_RESERVED_COMMANDS
                    and (command.name != "/codex" or harness_id == "codex")
                    and (command.name != "/effort" or effort_supported)
                    and (command.name != "/export" or has_turns)
                )
                or (
                    command.external_visible
                    and command.matches_mode(self._session_mode)
                    and (command.name != "/btw" or btw_supported)
                    and (command.name != "/recap" or (btw_supported and has_turns))
                )
            )
        )
        self._allowed_by_name = {command.name: command for command in self._allowed_host}
        self._all_host_by_name = {command.name: command for command in self._all_host}
        self._harness_commands = tuple(
            command
            for command in catalog.commands
            if command.name not in HOST_RESERVED_COMMANDS
            and command.name not in EXTERNAL_BLOCKED_COMMANDS
            and (has_turns or command.name != "/compact")
        )
        self._harness_by_name = {command.name: command for command in self._harness_commands}
        self._harness_mentions = catalog.mentions
        self._harness_mention_tokens = {mention.token for mention in catalog.mentions}
        self._file_mentions = file_mentions
        self._subcommand_items = subcommand_items
        self._on_discover = on_discover

    def slash_items(self, prefix: str) -> tuple[CompletionItem, ...]:
        if self._on_discover is not None:
            self._on_discover()
        host = tuple(
            CompletionItem(command.name, description=command.description, type=command.type)
            for command in self._allowed_host
            if command.name.startswith(prefix)
        )
        vendor = tuple(
            CompletionItem(
                command.name,
                description=_harness_command_description(command),
                type=self.harness_id,
            )
            for command in self._harness_commands
            if command.name.startswith(prefix)
        )
        return (*host, *vendor)

    def subcommand_items(self, command_name: str, prefix: str) -> tuple[CompletionItem, ...]:
        command = self._allowed_by_name.get(command_name)
        if command is None:
            return ()
        return _subcommand_completions(command, prefix, self._subcommand_items)

    def _matching_harness_mentions(self, query: str) -> tuple[HarnessMention, ...]:
        folded = query.casefold()
        starts: list[HarnessMention] = []
        contains: list[HarnessMention] = []
        for mention in self._harness_mentions:
            body = mention.token[1:].casefold()
            if not folded or body.startswith(folded):
                starts.append(mention)
            elif folded in body:
                contains.append(mention)
        return (*starts, *contains)

    def mention_items(self, query: str) -> tuple[CompletionItem, ...]:
        if self._on_discover is not None:
            self._on_discover()
        items: list[CompletionItem] = []
        seen: set[str] = set()
        for mention in self._matching_harness_mentions(query):
            if mention.token not in seen:
                seen.add(mention.token)
                items.append(CompletionItem(mention.token, description=mention.description, type=mention.kind))
        if self._file_mentions is not None:
            for file_mention in self._file_mentions.candidates(query):
                if file_mention.token not in seen:
                    seen.add(file_mention.token)
                    items.append(
                        CompletionItem(
                            file_mention.token,
                            description=file_mention.description,
                            type=file_mention.kind,
                        )
                    )
        return tuple(items)

    def is_command(self, name: str) -> bool:
        return name in self._allowed_by_name or name in self._harness_by_name

    def is_mention(self, token: str) -> bool:
        if not token.startswith("@") or len(token) < 2:
            return False
        if token in self._harness_mention_tokens:
            return True
        return self._file_mentions is not None and self._file_mentions.expand(token[1:]) is not None

    def help_commands(self) -> tuple[Command, ...]:
        vendor = tuple(
            Command(
                name=command.name,
                description=f"[{self.harness_id}] {_harness_command_description(command)}",
                handler=_noop_harness_handler,
                type="plugin",
            )
            for command in self._harness_commands
        )
        return (*self._allowed_host, *vendor)

    def route_submit(self, value: str) -> SubmitRoute:
        if not value.startswith("/"):
            return PromptRoute(value, expand_host_mentions=False)
        name, argument = _split_line(value)
        if (host_command := self._allowed_by_name.get(name)) is not None:
            return HostCommandRoute(host_command, argument)
        if name in EXTERNAL_BLOCKED_COMMANDS:
            return BlockedCommandRoute(
                name,
                f"{name} is not available with {self.harness_title}. Use /new to start a fresh session.",
            )
        if not self._effort_supported and name == "/effort":
            return BlockedCommandRoute(
                name,
                f"Reasoning effort is not supported for this {self.harness_title} model.",
            )
        if not self._has_turns and name == "/export":
            return BlockedCommandRoute(
                name,
                "Nothing to export yet \u2014 send a message first.",
            )
        if name == "/recap":
            if not self._btw_supported:
                return BlockedCommandRoute(
                    name,
                    "Configure a native ZettCode model first to use /recap on external sessions.",
                )
            if not self._has_turns:
                return BlockedCommandRoute(
                    name,
                    "Nothing to recap yet \u2014 send a message first.",
                )
        if not self._btw_supported and name == "/btw":
            return BlockedCommandRoute(
                name,
                "Configure a native ZettCode model first to use /btw on external sessions.",
            )
        if not self._has_turns and name == "/compact":
            return BlockedCommandRoute(
                name,
                "Nothing to compact yet \u2014 send a message first.",
            )
        if (vendor_command := self._harness_by_name.get(name)) is not None:
            return HarnessCommandRoute(vendor_command, argument, value)
        if name in self._all_host_by_name:
            return BlockedCommandRoute(
                name,
                f"This command is not available with {self.harness_title}. Use /new or /resume to leave.",
            )
        return PromptRoute(value, expand_host_mentions=False)

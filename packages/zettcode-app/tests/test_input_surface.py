"""Tests for per-harness ``InputSurface`` slash commands, ``@`` mentions, and submit routing."""

from __future__ import annotations

from collections.abc import Sequence

from test_zettcode_app import build_app

from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.app.ui.input_surface import (
    BlockedCommandRoute,
    ExternalInputSurface,
    HarnessCommandRoute,
    HostCommandRoute,
    NativeInputSurface,
    PromptRoute,
)
from zettcode.app.ui.widgets.completer import CommandCompleter
from zettcode.harness import HarnessCommand, HarnessInputCatalog, HarnessMention
from zettcode.mention import Mention, MentionProvider, MentionRegistry
from zettcode.plugin_api.commands import Command, CommandContext, CommandResult
from zettcode.plugin_api.subcommand import Subcommand


async def _ok(_context: CommandContext) -> CommandResult:
    return CommandResult()


def _cmd(name: str, description: str = "desc", kind: str = "app", options: Sequence[Subcommand] = ()) -> Command:
    return Command(
        name=name,
        description=description,
        handler=_ok,
        type=kind,  # type: ignore[arg-type]
        subcommands=(lambda: tuple(options)) if options else None,
    )


class _StubMentions(MentionProvider):
    def __init__(self, kind: str, items: dict[str, str], precedence: int = 0) -> None:
        self._kind = kind
        self._items = items
        self._precedence = precedence

    @property
    def kind(self) -> str:
        return self._kind

    @property
    def precedence(self) -> int:
        return self._precedence

    def candidates(self, query: str) -> tuple[Mention, ...]:
        return tuple(
            Mention(token=f"@{name}", name=name, kind=self._kind, description=desc)
            for name, desc in self._items.items()
            if query.casefold() in name.casefold()
        )

    def expand(self, name: str) -> str | None:
        return self._items.get(name)


def _sample_commands() -> tuple[Command, ...]:
    return (
        _cmd("/model", "choose model", options=(Subcommand("sonnet", "native"),)),
        _cmd("/new", "start a new session", kind="agent"),
        _cmd("/resume", "resume a session", kind="plugin"),
        _cmd("/help", "show help", kind="plugin"),
        _cmd("/codex", "codex options"),
        _cmd("/theme", "change theme"),
        _cmd("/clear", "clear session", kind="plugin"),
        _cmd("/compact", "compact native context", kind="agent"),
        _cmd("/btw", "side question", kind="plugin"),
    )


def test_native_surface_offers_all_commands_and_mentions() -> None:
    commands = _sample_commands()
    registry = MentionRegistry(
        [
            _StubMentions("session", {"peer": "live peer"}, precedence=-20),
            _StubMentions("file", {"src/app.py": "file"}, precedence=0),
        ]
    )
    surface = NativeInputSurface(lambda: commands, lambda: registry)

    slash_names = [item.value for item in surface.slash_items("/")]
    assert "/model" in slash_names and "/btw" in slash_names and "/compact" in slash_names

    mention_tokens = [item.value for item in surface.mention_items("")]
    assert mention_tokens == ["@peer", "@src/app.py"]
    assert surface.is_command("/btw") is True
    assert surface.is_mention("@peer") is True

    route = surface.route_submit("/btw quick check")
    assert isinstance(route, HostCommandRoute)
    assert route.command.name == "/btw" and route.argument == "quick check"

    prompt_route = surface.route_submit("inspect @src/app.py")
    assert prompt_route == PromptRoute("inspect @src/app.py", expand_host_mentions=True)


def test_external_surface_reserves_host_commands_blocks_clear_and_exposes_vendor_items() -> None:
    commands = _sample_commands()
    file_provider = _StubMentions("file", {"README.md": "readme", "src/main.py": "main"})
    catalog = HarnessInputCatalog(
        commands=(
            # Vendor claims /model, /new, and /clear — host rules must win.
            HarnessCommand("/model", "vendor model"),
            HarnessCommand("/new", "vendor new"),
            HarnessCommand("/clear", "vendor clear"),
            HarnessCommand("/compact", "compact vendor context"),
            HarnessCommand("/review", "review changes", hint="<branch>"),
        ),
        mentions=(HarnessMention("@refactor", "refactor skill", kind="skill"),),
    )
    surface = ExternalInputSurface(
        "claude-code",
        "Claude Code",
        commands,
        catalog,
        file_mentions=file_provider,
    )

    slash = {item.value: item for item in surface.slash_items("/")}
    assert "/model" in slash and slash["/model"].type == "app"
    assert "/new" in slash and slash["/new"].type == "agent"
    assert "/help" in slash
    assert "/compact" in slash and slash["/compact"].type == "claude-code"
    assert "/review" in slash and "<branch>" in slash["/review"].description
    # Non-codex harness hides /codex; native-only /btw and blocked /clear are hidden.
    assert "/codex" not in slash
    assert "/btw" not in slash
    assert "/clear" not in slash

    # Mentions include harness skills and workspace files, never host @session.
    mentions = [(item.value, item.type) for item in surface.mention_items("")]
    assert ("@refactor", "skill") in mentions
    assert ("@README.md", "file") in mentions
    assert surface.is_mention("@refactor") is True
    assert surface.is_mention("@README.md") is True
    assert surface.is_mention("@missing") is False

    # Routing: /model and /new always go to host.
    assert isinstance(surface.route_submit("/model opus"), HostCommandRoute)
    assert isinstance(surface.route_submit("/new"), HostCommandRoute)

    # /clear is explicitly blocked with guidance to use /new.
    clear_route = surface.route_submit("/clear")
    assert isinstance(clear_route, BlockedCommandRoute)
    assert "/new" in clear_route.reason

    # Vendor commands route to the external harness.
    review_route = surface.route_submit("/review main")
    assert isinstance(review_route, HarnessCommandRoute)
    assert review_route.command.name == "/review"
    assert review_route.argument == "main"
    assert review_route.raw == "/review main"

    # Native-only commands are blocked.
    btw_route = surface.route_submit("/btw hello")
    assert isinstance(btw_route, BlockedCommandRoute)

    # Plain prompts do not expand host @ mentions.
    prompt_route = surface.route_submit("check @README.md")
    assert prompt_route == PromptRoute("check @README.md", expand_host_mentions=False)

    # /help includes host-reserved commands plus vendor commands annotated with harness ID.
    help_names = {cmd.name: cmd.description for cmd in surface.help_commands()}
    assert "/model" in help_names and "/review" in help_names
    assert "[claude-code]" in help_names["/review"]


def test_codex_surface_includes_codex_command() -> None:
    surface = ExternalInputSurface(
        "codex",
        "Codex",
        _sample_commands(),
        HarnessInputCatalog(commands=(HarnessCommand("/compact", "compact Codex thread"),)),
    )
    slash_names = [item.value for item in surface.slash_items("/")]
    assert "/codex" in slash_names
    assert "/compact" in slash_names


def test_command_completer_delegates_to_dynamic_surface() -> None:
    native = NativeInputSurface(lambda: _sample_commands(), lambda: None)
    external = ExternalInputSurface(
        "agy",
        "AGY",
        _sample_commands(),
        HarnessInputCatalog(
            commands=(HarnessCommand("/grill-me", "interview on plan"),),
            mentions=(HarnessMention("@plan", "plan skill", kind="skill"),),
        ),
    )
    active = [native]
    completer = CommandCompleter(surface=lambda: active[0])

    assert any(item.value == "/btw" for item in completer("/", 1))
    assert not any(item.value == "/grill-me" for item in completer("/", 1))

    active[0] = external
    assert any(item.value == "/grill-me" for item in completer("/", 1))
    assert not any(item.value == "/btw" for item in completer("/", 1))
    assert [item.value for item in completer("use @pl", 7)] == ["@plan"]


def test_app_switches_completer_and_routes_external_commands_and_mentions() -> None:
    app = build_app()
    file_provider = _StubMentions("file", {"notes.md": "notes"})
    session_provider = _StubMentions("session", {"peer": "peer session"}, precedence=-20)
    app.mentions = MentionRegistry([session_provider, file_provider])

    # Native mode offers @peer and @notes.md.
    native_mentions = [item.value for item in app.composer.completer("@", 1)]
    assert "@peer" in native_mentions and "@notes.md" in native_mentions

    # Switch to external harness with a discovered command and skill.
    app._foreground_choice = ForegroundChoice("claude-code", "Claude Code", "sonnet", "Sonnet")
    app._foreground_inputs["claude-code"] = HarnessInputCatalog(
        commands=(HarnessCommand("/review", "review changes"),),
        mentions=(HarnessMention("@tdd", "tdd skill", kind="skill"),),
    )

    ext_slash = [item.value for item in app.composer.completer("/", 1)]
    assert "/model" in ext_slash and "/new" in ext_slash and "/review" in ext_slash and "/btw" in ext_slash
    assert "/fork" not in ext_slash
    assert "/clear" not in ext_slash

    ext_mentions = [item.value for item in app.composer.completer("@", 1)]
    assert "@tdd" in ext_mentions and "@notes.md" in ext_mentions
    assert "@peer" not in ext_mentions

    assert app.composer.is_command("/review") is True
    assert app.composer.is_mention("@notes.md") is True
    assert app.composer.is_mention("@peer") is False

    # Live conversation command updates merge into the cached catalog.
    app._update_foreground_commands("claude-code", (HarnessCommand("/cost", "show session cost"),))
    assert any(item.value == "/cost" for item in app.composer.completer("/", 1))

    # Submitting /review routes to _submit_foreground; /clear is blocked unless pasted (command=False).
    forwarded: list[str] = []
    app._submit_foreground = lambda value: forwarded.append(value) or True  # type: ignore[method-assign]
    assert app.submit("/review main") is True
    assert forwarded == ["/review main"]
    assert app.submit("/clear") is False
    assert app.submit("/clear", command=False) is True
    assert forwarded == ["/review main", "/clear"]


async def test_new_command_restores_native_input_surface() -> None:
    app = build_app(fresh_session=True)
    app._foreground_choice = ForegroundChoice("claude-code", "Claude Code", "sonnet", "Sonnet")
    app._foreground_inputs["claude-code"] = HarnessInputCatalog(
        commands=(HarnessCommand("/review", "review changes"),),
    )
    assert any(item.value == "/review" for item in app.composer.completer("/", 1))
    assert not any(item.value == "/fork" for item in app.composer.completer("/", 1))

    assert app.submit("/new") is True
    assert app.task is not None
    await app.task

    assert app._foreground_choice is None
    assert any(item.value == "/fork" for item in app.composer.completer("/", 1))
    assert not any(item.value == "/review" for item in app.composer.completer("/", 1))


def test_composer_highlights_and_backspaces_external_slash_command_shapes() -> None:
    app = build_app()
    app._foreground_choice = ForegroundChoice("claude-code", "Claude Code", "sonnet", "Sonnet")
    app._foreground_inputs["claude-code"] = HarnessInputCatalog(
        commands=(
            HarnessCommand("/plugin:review", "plugin review"),
            HarnessCommand("/foo.bar", "dotted command"),
            HarnessCommand("/Review", "uppercase command"),
        )
    )
    for token in ("/plugin:review", "/foo.bar", "/Review"):
        app.composer.set_text(token)
        assert app.composer._token_hits() == ((0, len(token), "command"),)
        app.composer.backspace()
        assert app.composer.text == ""

    # A valid prefix like /help must not highlight when followed by non-whitespace (:foo).
    app.composer.set_text("/help:foo")
    assert app.composer._token_hits() == ()

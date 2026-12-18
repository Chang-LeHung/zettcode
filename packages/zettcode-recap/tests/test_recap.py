"""The recap plugin, driven by the shell's two hooks and its own command."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from zettcode.app.plugins import HOST_LINK, HostLink
from zettcode.app.plugins.loader import terminal_context
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.plugin_api.commands import CommandContext
from zettcode.recap import PROMPT, RecapPlugin

SESSION = "s-1"


class FakeSession:
    """What the shell's SDK client offers a recap: one side question, or a refusal."""

    def __init__(self, answer: str = "Fixing the parser; next, run the tests.") -> None:
        self.id = SESSION
        self.answer = answer
        self.asked: list[tuple[str, float | None, str, bool]] = []
        self.locked = False
        self.refuse: Exception | None = None
        #: When set, ``ask`` waits for it, so a test can hold a recap in flight.
        self.gate: asyncio.Event | None = None
        #: When set, ``history`` waits for it, so a test can leave a seed reading while the session changes.
        self.history_gate: asyncio.Event | None = None
        self.history_messages: list[object] = []

    async def ask(
        self, question: str, *, on_event=None, timeout=None, cache="read", origin: str = "reader", watched=None
    ) -> str:
        self.asked.append((question, timeout, cache, origin))
        if self.gate is not None:
            await self.gate.wait()
        if self.refuse is not None:
            raise self.refuse
        return self.answer

    async def history(self):
        # The conversation is the one that was asked for when the call was made, even if the shell has moved on by
        # the time the store answers; only the one the test filled in has messages.
        asked_for = self.id
        if self.history_gate is not None:
            await self.history_gate.wait()
        return self.history_messages if asked_for == SESSION else []


class FakeTranscript:
    def __init__(self) -> None:
        self.notices: list[str] = []
        self.messages: list[str] = []

    def notice(self, text: str) -> None:
        self.notices.append(text)

    def markdown(self, text: str) -> None:
        self.messages.append(text)


class FakeUi:
    def markdown(self, text: str) -> None: ...

    def notice(self, text: str) -> None: ...

    def error(self, text: str) -> None: ...

    def notify(self, text: str, *, level: str = "info") -> None: ...


class FakeHost:
    def __init__(self, session: FakeSession | None = None) -> None:
        self.client = type("Client", (), {"session": session or FakeSession()})()
        self.transcript = FakeTranscript()
        self.redraws = 0
        self.native_session_visible = True

    def request_layout(self) -> None:
        self.redraws += 1


def build(tmp_path: Path, settings: dict[str, object] | None = None, host: FakeHost | None = None):
    """Activate the plugin against a config, with a shell attached when the test wants one."""
    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        plugin_settings={"recap": settings or {}},
    )
    link = HostLink()
    ctx = terminal_context(config, {HOST_LINK: link}, name="recap")
    plugin = RecapPlugin()
    plugin.activate(ctx)
    if host is not None:
        link.attach(host)  # type: ignore[arg-type]
    return plugin, ctx, link


async def settled(predicate, *, ticks: int = 200) -> None:
    """Let the plugin's background tasks run until the condition holds, or fail the test."""
    for _ in range(ticks):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("the plugin did not get where the test waited for")


async def test_coming_back_does_not_cancel_a_recap_the_reader_asked_for(tmp_path):
    """/recap is answered whatever the window does; only the unsolicited one is dropped when the reader returns."""
    session = FakeSession()
    session.gate = asyncio.Event()
    plugin, ctx, _link = build(tmp_path, {"after_seconds": 0}, host=FakeHost(session))
    (command,) = ctx.tui.registered_commands

    pending = await command.handler(CommandContext(argument="", ui=FakeUi()))
    asked = asyncio.ensure_future(pending.run)
    await settled(lambda: bool(session.asked))
    plugin.turn_started()
    session.gate.set()
    result = await asyncio.wait_for(asked, 1.0)

    assert result.notification == "Recap ready", "the command finished instead of being cancelled"
    plugin._cancel()


async def test_an_idle_recap_does_not_run_or_draw_over_an_external_conversation(tmp_path):
    session = FakeSession()
    session.gate = asyncio.Event()
    host = FakeHost(session)
    plugin, _ctx, _link = build(tmp_path, {"after_seconds": 0}, host=host)
    for _ in range(3):
        plugin.turn_ended(True)
    await settled(lambda: bool(session.asked))
    host.native_session_visible = False
    session.gate.set()
    assert plugin._timer is not None
    await asyncio.wait_for(plugin._timer, 1)
    assert not host.transcript.messages

    await plugin._wait_then_recap(plugin._generation)
    assert len(session.asked) == 1
    plugin._cancel()


async def test_the_unsolicited_recap_is_dropped_when_a_turn_starts(tmp_path):
    session = FakeSession()
    session.gate = asyncio.Event()
    plugin, _ctx, _link = build(tmp_path, {"after_seconds": 0}, host=FakeHost(session))
    host = plugin._host()
    assert host is not None

    for _ in range(3):
        plugin.turn_ended(True)
    await settled(lambda: bool(session.asked))
    plugin.turn_started()
    session.gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert host.transcript.messages == [], "nothing is shown for a conversation that has moved on"


async def test_a_command_does_not_forget_the_automatic_recap_that_is_running(tmp_path):
    """Only the unsolicited recap is cancellable, so `/recap` must not take over — or drop — its handle."""
    session = FakeSession()
    session.gate = asyncio.Event()
    plugin, ctx, _link = build(tmp_path, host=FakeHost(session))
    (command,) = ctx.tui.registered_commands
    automatic = asyncio.ensure_future(asyncio.sleep(3600))
    plugin._asking = automatic

    pending = await command.handler(CommandContext(argument="", ui=FakeUi()))
    asked = asyncio.ensure_future(pending.run)
    await settled(lambda: bool(session.asked))
    assert plugin._asking is automatic, "the automatic recap can still be cancelled while a command's runs"

    session.gate.set()
    await asyncio.wait_for(asked, 1.0)
    automatic.cancel()
    plugin._cancel()


async def test_a_seed_read_before_a_session_change_does_not_count_for_the_new_one(tmp_path):
    """The reader can leave a conversation while its history is being read; those messages are not the new one's."""
    session = FakeSession()
    session.history_gate = asyncio.Event()
    session.history_messages = [type("Message", (), {"role": "user", "relay": None})()] * 10
    plugin, _ctx, _link = build(tmp_path, host=FakeHost(session))

    plugin.turn_ended(True)
    await asyncio.sleep(0)  # let the first seed ask the store, which is where it will be held
    session.id = "s-2"
    plugin.turn_ended(True)
    session.history_gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert plugin._turns == 1, "the old conversation's ten messages were dropped"
    plugin._cancel()


async def test_a_new_session_starts_its_own_count(tmp_path):
    """`/new` is a new conversation: the old one's three messages must not make the new one worth a recap."""
    session = FakeSession()
    plugin, _ctx, _link = build(tmp_path, host=FakeHost(session))

    for _ in range(3):
        plugin.turn_ended(True)
    assert plugin._turns == 3

    session.id = "s-2"
    plugin.turn_ended(True)

    assert plugin._turns == 1
    assert plugin.due() is False
    plugin._cancel()


async def test_a_resumed_conversation_is_measured_by_its_stored_messages(tmp_path):
    """One new turn in a long session can be worth a recap the moment the history is read, even if nobody looks away again."""
    session = FakeSession()
    session.history_messages = [
        type("Message", (), {"role": "user", "relay": None})(),
        type("Message", (), {"role": "assistant", "relay": None})(),
    ] * 10
    plugin, _ctx, _link = build(tmp_path, {"after_seconds": 0, "min_since_recap": 1}, host=FakeHost(session))

    plugin.turn_ended(True)
    await settled(lambda: bool(session.asked))

    assert plugin._turns == 10, "the stored user messages count"
    assert session.asked, "and the recap that count makes worthwhile was written"
    plugin._cancel()


def test_the_command_is_offered_and_both_hooks_are_taken(tmp_path):
    """`/recap` says words, so it is a plain command; the two hooks are the terminal's."""
    _plugin, ctx, _link = build(tmp_path)

    assert ctx.tui is not None
    (command,) = ctx.tui.registered_commands
    assert command.name == "/recap" and command.when_busy == "queue"
    assert ctx.commands.commands == ()
    assert ctx.tui.focus_handlers == (), "the wait is about turns, not the window"
    assert len(ctx.tui.turn_start_handlers) == 1 and len(ctx.tui.turn_end_handlers) == 1


def test_the_delay_is_the_shorter_of_its_own_seconds_and_the_cache_lifetime(tmp_path):
    plugin, _ctx, _link = build(tmp_path)

    assert plugin.delay == 180, "min(180, 0.8 × 300)"

    plugin.cache_ttl_seconds = 100
    assert plugin.delay == 80, "a short-lived cache is not worth waiting longer for"


async def test_a_conversation_that_is_too_short_arms_no_wait(tmp_path):
    session = FakeSession()
    plugin, _ctx, _link = build(tmp_path, host=FakeHost(session))

    for _ in range(2):
        plugin.turn_ended(True)
    await asyncio.sleep(0)

    assert plugin._timer is None and session.asked == []
    plugin._cancel()


async def test_a_reader_who_stayed_away_long_enough_gets_a_recap(tmp_path):
    session = FakeSession()
    plugin, _ctx, _link = build(tmp_path, {"after_seconds": 0}, host=FakeHost(session))
    host = plugin._host()
    assert host is not None

    for _ in range(3):
        plugin.turn_ended(True)
    await settled(lambda: bool(session.asked))

    assert session.asked == [(PROMPT, 60.0, "read", "recap")], (
        "one side question, read-only, with a deadline, asked by the plugin"
    )
    assert host.transcript.messages == ["> **Recap** \u00b7 Fixing the parser; next, run the tests."]
    assert host.redraws == 1, "the frame that shows it is asked for"
    plugin._cancel()


async def test_a_new_turn_drops_the_recap_that_was_waiting(tmp_path):
    """The reader asking again is the one thing that makes a recap about the past: it is dropped, not shown late."""
    session = FakeSession()
    plugin, _ctx, _link = build(tmp_path, host=FakeHost(session))

    for _ in range(3):
        plugin.turn_ended(True)
    assert plugin._timer is not None
    plugin.turn_started()
    await settled(lambda: plugin._timer is None)

    assert session.asked == []
    plugin._cancel()


async def test_two_recaps_are_not_made_from_the_same_two_turns(tmp_path):
    plugin, _ctx, _link = build(tmp_path, host=FakeHost())
    plugin._focused = False

    for _ in range(3):
        plugin.turn_ended(True)
    plugin._schedule()
    plugin._since_recap = 0  # as if a recap had just been made

    assert plugin.due() is False, "two more turns are needed before the next one"
    plugin._cancel()


async def test_the_command_summarises_now_and_shows_the_answer(tmp_path):
    session = FakeSession()
    plugin, ctx, _link = build(tmp_path, host=FakeHost(session))
    (command,) = ctx.tui.registered_commands

    pending = await command.handler(CommandContext(argument="", ui=FakeUi()))
    result = await pending.run

    assert result.notification == "Recap ready"
    assert result.message == "> **Recap** \u00b7 Fixing the parser; next, run the tests.", "words are the answer"
    assert session.asked[0][2] == "read"
    assert session.asked[0][3] == "recap", "the plugin's own question, not the reader's"


async def test_the_command_tells_the_reader_why_there_is_no_recap(tmp_path):
    session = FakeSession()
    session.refuse = RuntimeError("the provider refused")
    plugin, ctx, _link = build(tmp_path, host=FakeHost(session))
    (command,) = ctx.tui.registered_commands

    pending = await command.handler(CommandContext(argument="", ui=FakeUi()))
    with pytest.raises(ValueError, match="Could not write a recap: the provider refused"):
        await pending.run


async def test_a_command_before_the_shell_exists_says_so_instead_of_crashing(tmp_path):
    _plugin, ctx, _link = build(tmp_path)
    (command,) = ctx.tui.registered_commands

    with pytest.raises(ValueError, match="not ready yet"):
        await command.handler(CommandContext(argument="", ui=FakeUi()))


async def test_the_settings_of_the_table_are_the_ones_the_recap_uses(tmp_path):
    plugin, _ctx, _link = build(
        tmp_path,
        {"after_seconds": 30, "cache_ttl_seconds": 600, "min_messages": 5, "min_since_recap": 1},
        host=FakeHost(),
    )

    assert plugin.after_seconds == 30 and plugin.cache_ttl_seconds == 600
    assert plugin.delay == 30, "min(30, 480)"
    assert (plugin.min_messages, plugin.min_since_recap) == (5, 1)

    for _ in range(4):
        plugin.turn_ended(True)
    assert plugin.due() is False, "the table asked for five messages"
    plugin.turn_ended(True)
    assert plugin.due() is True
    plugin._cancel()


def test_a_setting_that_could_never_be_meant_is_refused_when_the_plugin_activates(tmp_path):
    with pytest.raises(ValueError, match=r"\[plugins\.recap\] after_seconds must be at least 0"):
        build(tmp_path, {"after_seconds": -1})


def test_the_plugin_also_activates_without_a_screen(tmp_path):
    """Every process loads every plugin; a screenless one gets the plain command, not the panel or the hooks."""
    config = ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="m", token="t"),))
    from zettcode.engine.plugins.context import PluginContext

    plugin = RecapPlugin()
    ctx = PluginContext(config, {})
    plugin.activate(ctx)

    assert plugin._link is None
    (command,) = ctx.commands.commands
    assert command.name == "/recap" and command.when_busy == "refuse"


async def test_a_screenless_recap_asks_through_the_model_service(tmp_path):
    """No shell is needed: the service the SDK binds is the side question, and the answer comes back as a document."""
    from zettcode.engine.plugins.commands import PlainCommandContext, TextCommandResult
    from zettcode.engine.plugins.context import PluginContext
    from zettcode.engine.plugins.llm import ModelAccess
    from zettcode.engine.plugins.services import LLM

    async def ask(question: str, **options: object) -> str:
        assert question == PROMPT and options["origin"] == "recap"
        return "Fixing the parser; next, run the tests."

    access = ModelAccess(())
    access.bind(ask)
    config = ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="m", token="t"),))
    ctx = PluginContext(config, {LLM: access}, name="recap")
    plugin = RecapPlugin()
    plugin.activate(ctx)
    (command,) = ctx.commands.commands
    result = await command.handler(PlainCommandContext())

    assert isinstance(result, TextCommandResult)
    assert result.markdown.startswith("> **Recap**")
    assert "Fixing the parser" in result.markdown
    assert result.notification == "Recap ready"


async def test_recap_command_uses_remote_host_instead_of_primary_llm(tmp_path):
    """In a secondary workbench session, ``/recap`` summarizes that session rather than the primary one."""
    from zettcode.engine.plugins.llm import ModelAccess
    from zettcode.engine.plugins.services import LLM

    primary_calls: list[str] = []

    async def primary_ask(question: str, **options: object) -> str:
        primary_calls.append(question)
        return "wrong primary summary"

    access = ModelAccess(())
    access.bind(primary_ask)
    config = ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="m", token="t"),))
    link = HostLink()
    ctx = terminal_context(config, {HOST_LINK: link, LLM: access}, name="recap")
    plugin = RecapPlugin()
    plugin.activate(ctx)
    primary_host = FakeHost(FakeSession("wrong primary"))
    link.attach(primary_host)  # type: ignore[arg-type]

    remote_session = FakeSession("Refactoring sidebar; next, add tests.")
    remote_host = FakeHost(remote_session)
    remote_host.is_remote = True  # type: ignore[attr-defined]

    (command,) = ctx.tui.registered_commands
    pending = await command.handler(CommandContext(argument="", ui=FakeUi(), host=remote_host))  # type: ignore[arg-type]
    assert pending.run is not None
    result = await pending.run
    assert primary_calls == []
    assert len(remote_session.asked) == 1
    assert remote_session.asked[0][0] == PROMPT
    assert remote_session.asked[0][3] == "recap"
    assert "Refactoring sidebar" in result.message


def test_the_zettcode_range_admits_the_release_the_plugin_runs_on():
    """The plugin installs beside zettcode, so the range it declares has to admit the version in this checkout.

    uv resolves a workspace member for a dependency without checking the declared range, and the lock records no
    specifier, so a zettcode bump past this cap — or a floor raised past what is published — locks, tests green and
    fails only in a reader's environment. The release workflow installs `./zettcode` from this same checkout, which
    satisfies every floor by construction, so it cannot catch it either: widening the range is part of the release
    commit that sets the number.
    """
    from importlib.metadata import version as installed

    from packaging.requirements import Requirement

    from zettcode._compat import tomllib

    project = Path(__file__).resolve().parent.parent / "pyproject.toml"
    settings = tomllib.loads(project.read_text(encoding="utf-8"))
    ranges = [Requirement(line) for line in settings["project"]["dependencies"]]
    (plugin,) = [requirement for requirement in ranges if requirement.name == "zettcode-plugin-api"]

    current = installed("zettcode-plugin-api")
    assert plugin.specifier.contains(current, prereleases=True), (
        f"pyproject.toml requires {plugin}, which excludes zettcode-plugin-api {current}, the release this test runs on"
    )

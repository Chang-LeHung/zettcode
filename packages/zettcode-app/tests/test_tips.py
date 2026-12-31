"""The tips under the waiting row: when they appear, how they change, and that each is true of this program."""

from __future__ import annotations

import re
from typing import Any

import pytest

from zettcode.app import Transcript, TranscriptSource
from zettcode.app.agent.conversation.tips import TipDeck
from zettcode.presenters.text import TIP_AFTER, TIP_EVERY, tip_text
from zettcode.tui import DARK

A, B, C = "first tip", "second tip", "third tip"


def _shipped_declarations() -> list[Any]:
    """Every shipped plugin declaration, instantiated: the built-in agent plugins and this checkout's entry points.

    Discover only distributions shipped in this checkout: never import third-party or user plugins.
    """
    from importlib.metadata import entry_points
    from pathlib import Path

    from zettcode.sdk.builtins import AGENT_PLUGINS

    packages = Path(__file__).resolve().parents[2]
    distributions = {path.parent.name for path in packages.glob("*/pyproject.toml")}
    points = (*entry_points(group="zettcode.plugin"), *entry_points(group="zettcode.tui"))
    classes = [
        *AGENT_PLUGINS,
        *(point.load() for point in points if point.dist is not None and point.dist.name in distributions),
    ]
    return [cls() for cls in dict.fromkeys(classes)]


def _plugin_tips() -> tuple[str, ...]:
    """Every shipped declaration, including default-off memory, not an offline shell's partial bundle.

    Activation filtering belongs to the loader tests; this suite checks even features disabled in the default
    configuration.
    """
    from zettcode.commands.plugin import CommandsPlugin

    plugins = _shipped_declarations()
    # Nested command groups are not entry points: the loaded parent passes their activated tips to the loader.
    groups = [group for plugin in plugins if isinstance(plugin, CommandsPlugin) for group in plugin.groups]
    return tuple(dict.fromkeys(tip for plugin in (*plugins, *groups) for tip in plugin.tips))


def _rendered(transcript: Transcript, width: int = 90) -> list[str]:
    source = TranscriptSource(transcript, theme=DARK)
    return [source.line(index, width).text.rstrip() for index in range(source.count(width))]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def pass_seconds(self, transcript: Transcript, seconds: int) -> None:
        for _ in range(seconds):
            self.now += 1.0
            transcript.advance_frame()


def _running(tips=(A, B, C), *, width: int = 90):
    clock = Clock()
    transcript = Transcript(clock=clock)
    transcript.tip_deck = TipDeck(tips, shuffle=lambda items: None)
    transcript.begin_turn("question")
    return clock, transcript


# -- when a tip is shown -----------------------------------------------------------------------------------------


def test_no_tip_is_shown_until_the_request_has_run_for_a_few_seconds():
    assert tip_text((A, B), 0) is None and tip_text((A, B), TIP_AFTER - 0.1) is None
    assert tip_text((A, B), TIP_AFTER) == A


def test_tip_cadence_is_five_seconds_then_exactly_eight_seconds():
    # Literal times deliberately pin the UX contract independently of the implementation's constants.
    assert TIP_AFTER == 5.0
    assert TIP_EVERY == 8.0
    assert tip_text((A, B, C), 4.999) is None
    for start, tip in ((5, A), (13, B), (21, C), (29, A), (37, B)):
        assert tip_text((A, B, C), start) == tip
        assert tip_text((A, B, C), start + 7.999) == tip


def test_no_tip_when_there_are_none_or_the_time_is_not_known():
    assert tip_text((), 100) is None and tip_text((A,), None) is None


def test_each_tip_stays_for_a_while_and_they_come_round_again():
    assert [tip_text((A, B, C), TIP_AFTER + TIP_EVERY * n + 1) for n in range(5)] == [A, B, C, A, B]
    assert tip_text((A, B, C), TIP_AFTER + TIP_EVERY - 0.1) == A


# -- what is drawn ------------------------------------------------------------------------------------------------


def test_the_tip_stands_under_the_waiting_row_once_it_is_time_and_not_before():
    clock, transcript = _running()

    clock.pass_seconds(transcript, int(TIP_AFTER) - 1)
    assert not any("Tip:" in line for line in _rendered(transcript))

    clock.pass_seconds(transcript, 2)
    rows = _rendered(transcript)
    waiting = next(i for i, line in enumerate(rows) if "Processing" in line)
    assert rows[waiting + 1] == f"  \u2514 Tip: {A}", "directly under it, hung from a hook like a tool's result"


def test_the_tip_is_replaced_by_the_next_as_the_request_goes_on():
    clock, transcript = _running()

    clock.pass_seconds(transcript, int(TIP_AFTER + TIP_EVERY) + 2)

    text = "\n".join(_rendered(transcript))
    assert f"Tip: {B}" in text and f"Tip: {A}" not in text


def test_a_tip_is_one_more_line_in_the_quiet_ink_and_changes_nothing_else_about_the_row():
    clock, transcript = _running()
    clock.pass_seconds(transcript, 3)
    before = _rendered(transcript)
    clock.pass_seconds(transcript, 4)
    after = _rendered(transcript)

    assert len(after) == len(before) + 1
    source = TranscriptSource(transcript, theme=DARK)
    tip_row = next(source.line(i, 90) for i in range(source.count(90)) if "Tip:" in source.line(i, 90).text)
    assert {span.style.foreground for span in tip_row.spans if span.text.strip()} == {
        DARK.hairline,
        DARK.subtle,
        DARK.muted,
    }


def test_a_tip_is_hung_the_way_a_tools_result_is_with_the_same_hook_and_indent():
    from zettcode.plugin_api.presenters import CONTENT_INDENT

    clock, transcript = _running(("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu",))
    clock.pass_seconds(transcript, 7)

    rows = [line for line in _rendered(transcript, 30) if line.strip()]

    tip = rows[rows.index(next(r for r in rows if "Tip:" in r)) :]
    assert tip[0].startswith(" " * CONTENT_INDENT + "\u2514 Tip:")
    assert all(
        r.startswith(" " * CONTENT_INDENT * 2) and not r.startswith(" " * (CONTENT_INDENT * 2 + 1)) for r in tip[1:]
    )


def test_a_tip_longer_than_the_row_wraps_between_words_and_keeps_its_inset():
    clock, transcript = _running(("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu",))
    clock.pass_seconds(transcript, 7)

    rows = [line for line in _rendered(transcript, 30) if line.strip()]

    tip = rows[rows.index(next(r for r in rows if "Tip:" in r)) :]
    assert len(tip) > 1 and all(len(r) <= 30 for r in tip)
    assert len({len(r) - len(r.lstrip()) for r in tip[1:]}) == 1, "the rows after the first line up under its text"


def test_a_settled_row_keeps_no_tip():
    clock, transcript = _running()
    clock.pass_seconds(transcript, 8)
    assert any("Tip:" in line for line in _rendered(transcript))

    transcript.settle_wait("Processed for 8s")

    assert not any("Tip:" in line for line in _rendered(transcript))


def test_without_a_deck_nothing_is_shown_however_long_it_takes():
    clock = Clock()
    transcript = Transcript(clock=clock)
    transcript.begin_turn("question")

    clock.pass_seconds(transcript, 40)

    assert not any("Tip:" in line for line in _rendered(transcript))


def test_a_tip_that_appears_is_a_change_the_loop_draws_and_a_second_that_repeats_it_is_not():
    clock, transcript = _running()
    clock.pass_seconds(transcript, int(TIP_AFTER) - 1)

    clock.now += 1.0
    assert transcript.advance_frame() is True, "the tip is new on screen"
    version = transcript.version
    clock.now += 0.01
    transcript.advance_frame()
    assert transcript.version == version, "a step inside the same second draws nothing new"


# -- the deck ---------------------------------------------------------------------------------------------------


def test_each_request_begins_one_tip_further_along_and_all_the_tips_are_in_every_request():
    deck = TipDeck((A, B, C), shuffle=lambda items: None)

    assert deck.next() == (A, B, C)
    assert deck.next() == (B, C, A)
    assert deck.next() == (C, A, B)
    assert deck.next() == (A, B, C), "and round again"


def test_the_order_is_chosen_once_when_the_deck_is_made():
    deck = TipDeck((A, B, C), shuffle=lambda items: items.reverse())

    assert deck.next() == (C, B, A)


def test_an_empty_deck_hands_out_nothing():
    assert TipDeck((), shuffle=lambda items: None).next() == ()


def test_the_real_deck_is_shuffled_and_hands_out_every_tip():
    tips = _plugin_tips()
    assert sorted(TipDeck(tips).next()) == sorted(tips)


# -- the tips themselves ------------------------------------------------------------------------------------------


def test_the_tips_are_unique_single_sentences_short_enough_to_read_in_a_glance():
    tips = _plugin_tips()
    assert len(set(tips)) == len(tips) >= 15
    for tip in tips:
        assert tip == tip.strip() and "\n" not in tip and tip.endswith("."), tip
        assert len(tip) <= 110, f"too long: {tip}"


def test_complete_shipped_declarations_include_all_41_hints_and_default_off_memory():
    from zettcode.files.plugin import FileResources
    from zettcode.instructions import ProjectInstructions
    from zettcode.memory.plugin import DaemonGuide, Memory
    from zettcode.messaging.plugin import Messaging
    from zettcode.sdk.builtins import SelfCompaction
    from zettcode.sdk.commandline import CommandLine
    from zettcode.skills import SkillResources

    tips = _plugin_tips()
    assert len(tips) == 41
    agent_owners = (
        CommandLine,
        SelfCompaction,
        FileResources,
        ProjectInstructions,
        SkillResources,
        Messaging,
        DaemonGuide,
        Memory,
    )
    assert {tip for owner in agent_owners for tip in owner.tips} <= set(tips)
    assert Memory.default_enabled() is False and Memory.tips


def test_the_tips_name_the_jump_between_the_messages_addressed_to_the_session():
    """The shortcut exists; a reader who never opens /help should still hear of it."""
    assert any(
        "\u2191/\u2193" in tip and "messages you sent" in tip and "another session or external sender" in tip
        for tip in _plugin_tips()
    )


def test_every_command_a_tip_names_is_one_the_shell_has():
    from test_zettcode_app import FakeConfig, build_app

    from zettcode.app.plugins.loader import plain_commands, terminal_context
    from zettcode.plugin_api.host import HOST_LINK, HostLink

    names = {command.name for command in build_app().commands}
    named = {name for tip in _plugin_tips() for name in re.findall(r"(?<![\w/])(/[a-z][a-z-]*)", tip)}

    assert named, "the tips do mention commands"
    # A shipped entry-point declaration brings its own commands (`/bot` comes with the terminal's `bots-ui` part),
    # and the offline shell above loads only the built-ins: ask each declaration that names a command the shell
    # lacks what it registers.
    for plugin in _shipped_declarations():
        if not {name for tip in plugin.tips for name in re.findall(r"(?<![\w/])(/[a-z][a-z-]*)", tip)} - names:
            continue
        ctx = terminal_context(FakeConfig(), {HOST_LINK: HostLink()})  # type: ignore[arg-type]
        plugin.activate(ctx)
        assert ctx.tui is not None
        names.update(command.name for command in (*ctx.tui.registered_commands, *plain_commands(ctx)))
    assert named <= names, f"not commands: {sorted(named - names)}"


@pytest.mark.parametrize("tip", [t for t in _plugin_tips() if "tips = false" in t])
def test_the_tip_that_says_how_to_turn_tips_off_names_a_key_the_configuration_reads(tip):
    from zettcode.config import TRANSCRIPT_KEYS

    assert "tips" in TRANSCRIPT_KEYS and "[transcript]" in tip


def test_the_moments_a_tip_changes_are_whole_seconds_because_the_loop_draws_a_new_picture_only_on_one():
    assert TIP_AFTER == int(TIP_AFTER) and TIP_EVERY == int(TIP_EVERY)

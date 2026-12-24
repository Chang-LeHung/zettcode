"""Alt (or Ctrl) with Up and Down walks back and forth through the messages addressed to this session."""

from __future__ import annotations

from test_zettcode_app import _harness, build_app

from zettcode.messaging.relayed import Relayed
from zettcode.plugin_api.entries import EntryKind, MessageEntry, RelayEntry, TextEntry
from zettcode.wire import VIA_EXTERNAL

BOB = "02b20c86-bbbb-7000-8000-000000000002"


def relayed(text: str, *, sender: str = "bob") -> Relayed:
    return Relayed(sender_id=BOB, sender=sender, text=text)


def conversation(count: int = 5, lines: int = 14):
    """A shell with ``count`` exchanges, each a message of the reader's and an answer ``lines`` rows long."""
    app = build_app()
    harness = _harness(app)
    harness.resize(100, 30)
    for number in range(count):
        app.transcript.user_message(f"question {number}")
        app.transcript.append_answer("\n\n".join(f"answer {number} part {part}" for part in range(lines)))
    harness.render()
    return app, harness


def starts(app) -> list[int]:
    return app.view.transcript_source.user_starts(app.view.line_width)


def block_rows(app, start: int, count: int = 4) -> list[str]:
    """Return the first rows of the block that begins at ``start``."""
    width = app.view.line_width
    return [app.view.source.line(start + offset, width).text for offset in range(count)]


def entry_at(app, start: int):
    return app.view.source.entry_at(start, app.view.line_width)


def test_the_view_knows_where_each_message_the_reader_sent_begins_and_leaves_a_side_question_out():
    app, harness = conversation(3)
    app.transcript.user_message("by the way", side=True)
    app.transcript.append_answer("an aside")
    harness.render()

    found = starts(app)

    assert len(found) == 3 and found == sorted(found)
    for number, start in enumerate(found):
        # A message's block may open with a row of space, so look at the rows it begins with.
        rows = [app.view.source.line(start + offset, app.view.line_width).text for offset in range(3)]
        assert any(f"question {number}" in row for row in rows), rows


def test_the_view_knows_where_each_incoming_message_from_another_session_begins_in_order():
    app, harness = conversation(2)
    app.transcript.relayed_message(relayed("a message from another session"))
    app.transcript.append_answer("the answer to it")
    app.transcript.user_message("question 2")
    app.transcript.append_answer("answer 2")
    harness.render()

    found = starts(app)

    assert len(found) == 4 and found == sorted(found)
    expected = [
        (EntryKind.USER, "question 0"),
        (EntryKind.USER, "question 1"),
        (EntryKind.RELAY, "a message from another session"),
        (EntryKind.USER, "question 2"),
    ]
    for start, (kind, text) in zip(found, expected, strict=True):
        entry = entry_at(app, start)
        assert isinstance(entry, (TextEntry, RelayEntry)) and entry.kind is kind and entry.text == text
        if isinstance(entry, RelayEntry):
            assert not entry.outgoing
            assert "\u2190 agent of session bob" in block_rows(app, start)[2]
        else:
            # A message's block may open with a row of space, so look at the rows it begins with.
            assert any(text in row for row in block_rows(app, start, 3))


def test_a_message_from_an_external_sender_is_a_jump_target_too():
    app, harness = conversation(1)
    app.transcript.relayed_message(
        Relayed(sender_id="ci-bot", sender="ci-bot", text="the build failed", via=VIA_EXTERNAL)
    )
    app.transcript.append_answer("looking into it")
    harness.render()

    found = starts(app)
    assert len(found) == 2
    entry = entry_at(app, found[1])
    assert isinstance(entry, RelayEntry) and entry.external and not entry.outgoing and entry.text == "the build failed"
    assert "\u2190 external source ci-bot" in block_rows(app, found[1])[2]


def test_outgoing_messages_and_side_questions_are_not_jump_targets():
    app, harness = conversation(1)
    app.transcript.sent_message("bob", "on my way", "queued")
    app.transcript.append_answer("sent answer")
    app.transcript.start_tool("m1", "send_message", {"to": "bob", "message": "tool sent note"})
    app.transcript.complete_tool("m1", "Delivered to bob")
    app.transcript.relayed_message(relayed("incoming note"))
    app.transcript.append_answer("incoming answer")
    app.transcript.user_message("an aside", side=True)
    app.transcript.append_answer("aside answer")
    harness.render()

    found = starts(app)
    targets = [entry_at(app, start) for start in found]

    assert len(found) == 2
    assert isinstance(targets[0], TextEntry) and targets[0].text == "question 0"
    assert isinstance(targets[1], RelayEntry) and not targets[1].outgoing and targets[1].text == "incoming note"
    assert any(
        isinstance(entry, MessageEntry) and entry.tool == "send_message" and entry.message == "tool sent note"
        for entry in app.transcript.entries
    ), "the running terminal records an outgoing send_message as a tool entry"
    all_rows = [
        app.view.source.line(index, app.view.line_width).text
        for index in range(app.view.source.count(app.view.line_width))
    ]
    assert any("on my way" in row for row in all_rows), "the sent message is in the transcript, just not a jump target"
    assert any("an aside" in row for row in all_rows), "the side question is in the transcript, just not a jump target"


def test_alt_up_and_alt_down_walk_messages_another_session_sent():
    app = build_app()
    harness = _harness(app)
    harness.resize(100, 30)
    app.transcript.user_message("question 0")
    app.transcript.append_answer("\n\n".join(f"answer 0 part {part}" for part in range(14)))
    app.transcript.user_message("question 1")
    app.transcript.append_answer("\n\n".join(f"answer 1 part {part}" for part in range(14)))
    app.transcript.relayed_message(relayed("first from bob"))
    app.transcript.append_answer("\n\n".join(f"reply 1 part {part}" for part in range(14)))
    app.transcript.relayed_message(relayed("second from bob"))
    app.transcript.append_answer("\n\n".join(f"reply 2 part {part}" for part in range(14)))
    harness.render()
    view = app.view
    found = starts(app)
    assert len(found) == 4
    assert view.follow_tail and view.top > found[-1], "the newest answer is long enough to push the last message off"

    harness.press("alt_up")
    harness.render()
    assert view.top == found[-1]
    assert any("second from bob" in row for row in block_rows(app, view.top))

    harness.press("alt_up")
    harness.render()
    assert view.top == found[-2]
    assert any("first from bob" in row for row in block_rows(app, view.top))

    harness.press("alt_down")
    harness.render()
    assert view.top == found[-1]
    assert any("second from bob" in row for row in block_rows(app, view.top))

    harness.press("alt_down")
    harness.render()
    assert view.follow_tail

    view.scroll_to(found[1])
    harness.render()
    harness.press("alt_down")
    harness.render()
    assert view.top == found[2]
    assert any("first from bob" in row for row in block_rows(app, view.top))

    view.scroll_end()
    harness.render()
    harness.press("ctrl_up")
    harness.render()
    assert view.top == found[-1]
    assert any("second from bob" in row for row in block_rows(app, view.top))

    harness.press("ctrl_down")
    harness.render()
    assert view.follow_tail


def test_alt_up_goes_to_the_message_before_the_top_of_the_view_and_again_to_the_one_before_that():
    app, harness = conversation()
    view = app.view
    found = starts(app)
    assert view.follow_tail and view.top > found[-1], "the newest answer is long enough to push the last message off"

    harness.press("alt_up")
    harness.render()
    assert view.top == found[-1] and not view.follow_tail

    harness.press("alt_up")
    harness.render()
    assert view.top == found[-2]

    for expected in reversed(found[:-2]):
        harness.press("alt_up")
        harness.render()
        assert view.top == expected


def test_alt_up_from_above_the_first_message_goes_to_the_top_and_then_stays():
    app, harness = conversation()
    for _ in range(len(starts(app)) + 1):
        harness.press("alt_up")
        harness.render()

    assert app.view.top == 0
    harness.press("alt_up")
    harness.render()
    assert app.view.top == 0


def test_alt_down_walks_forward_and_after_the_last_message_returns_to_the_newest_line():
    app, harness = conversation()
    view = app.view
    found = starts(app)
    view.scroll_to(found[0])
    harness.render()

    harness.press("alt_down")
    harness.render()
    assert view.top == found[1], "the first message is at the top already, so the next is the second"
    for _ in range(len(found) - 2):
        harness.press("alt_down")
        harness.render()
    assert view.top == found[-1] and not view.follow_tail

    harness.press("alt_down")
    harness.render()
    assert view.follow_tail, "past the last message the view follows the newest line again"
    harness.press("alt_down")
    harness.render()
    assert view.follow_tail


def test_ctrl_up_and_ctrl_down_do_the_same():
    """VS Code's terminal sends Option-Up as the bytes of Ctrl-Up, so both spellings are one key."""
    app, harness = conversation()
    found = starts(app)

    harness.press("ctrl_up")
    harness.render()
    assert app.view.top == found[-1]
    harness.press("ctrl_down")
    harness.render()
    assert app.view.follow_tail


def test_the_keys_belong_to_the_follow_up_list_while_it_has_something_in_it():
    from zettcode.app.ui.followups import FollowUp

    app, harness = conversation()
    app._follow_ups.append(FollowUp("later", ()))  # a message waiting to be sent after the running request

    harness.press("alt_up")
    harness.render()

    assert app._follow_up_selecting, "the key walked into the list"
    assert app.view.follow_tail, "and the transcript did not go back to a message"


def test_the_message_box_does_not_take_the_key_as_history_and_the_draft_is_untouched():
    app, harness = conversation()
    harness.write("half a thought")

    harness.press("alt_up")
    harness.render()

    assert app.composer.text == "half a thought"
    assert app.view.top == starts(app)[-1]


def test_with_no_messages_there_is_nowhere_to_go_and_nothing_breaks():
    app = build_app()
    harness = _harness(app)
    harness.resize(100, 30)
    harness.render()

    harness.press("alt_up")
    harness.press("alt_down")
    harness.render()

    assert app.view.top == 0 and app.view.follow_tail

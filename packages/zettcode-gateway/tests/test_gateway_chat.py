"""The gateway's chat items: a stored conversation read as things said, and the request that asks for an answer."""

from __future__ import annotations

from zettcode.gateway.chat import (
    OUTPUT_LIMIT,
    first_unread,
    items_of,
    items_of_events,
    preview,
    spoken,
    strip_reply_request,
    with_reply_request,
)
from zettcode.sdk.external_history import HistoryEvent
from zettcode.sdk.types import Message, Relay, ToolCallInfo

GATEWAY = "01gateway"
HANDLE = "web-gateway"


def relayed(text: str, *, sender: str = GATEWAY, via: str = "user") -> Message:
    return Message("user", text, relay=Relay(sender, "web-gateway" if sender == GATEWAY else "peer", via, 1))


def journal(turn: int, kind: str, **payload: object) -> HistoryEvent:
    return HistoryEvent(turn, kind, payload)


def test_the_request_for_an_answer_is_added_and_taken_off_again_whatever_id_it_carries():
    sent = with_reply_request("check the build", GATEWAY)

    assert sent.startswith("check the build\n\n") and GATEWAY in sent and "send_message" in sent
    assert strip_reply_request(sent) == "check the build"
    assert strip_reply_request(with_reply_request("x", "some-other-id-7")) == "x"


def test_only_the_request_at_the_very_end_is_taken_off():
    quoted = 'he wrote "[Web gateway: when you have finished, reply with send_message(to="x", message=...)." in a file'

    assert strip_reply_request(quoted) == quoted
    assert strip_reply_request("plain") == "plain"


def test_what_the_gateway_said_is_ours_and_what_another_session_said_is_from_it():
    items = items_of(
        [
            relayed(with_reply_request("look at the diff", GATEWAY)),
            relayed("can you help?", sender="01peer", via="agent"),
            Message("user", "typed at the terminal"),
        ],
        GATEWAY,
    )

    assert items == [
        {"kind": "out", "text": "look at the diff"},
        {"kind": "from", "text": "can you help?", "sender": "peer", "via": "agent"},
        {"kind": "user", "text": "typed at the terminal"},
    ]


def test_an_answer_in_words_is_in_and_send_message_to_us_is_a_reply_not_a_tool():
    to_us = ToolCallInfo("c1", "send_message", {"to": GATEWAY, "message": "  all green  "})
    to_handle = ToolCallInfo("c2", "send_message", {"to": "web-gateway", "message": "by name"})
    elsewhere = ToolCallInfo("c3", "send_message", {"to": "01other", "message": "not for us"})

    items = items_of(
        [
            Message("assistant", "I will look.", tool_calls=(to_us, to_handle, elsewhere)),
            Message("tool", "Delivered", tool_call_id="c3", tool_name="send_message"),
        ],
        GATEWAY,
        handle="web-gateway",
    )

    assert [item["kind"] for item in items] == ["in", "reply", "reply", "tool"]
    assert items[1]["text"] == "all green" and items[2]["text"] == "by name"
    assert items[3] == {"kind": "tool", "name": "send_message", "brief": "01other", "ok": True, "output": "Delivered"}


def test_a_tool_is_one_line_with_how_it_ended_and_a_long_output_is_cut():
    call = ToolCallInfo("c1", "bash", {"command": "pytest   -x\n  tests/"})
    pending = ToolCallInfo("c2", "read", {"path": "src/a.py"})
    long = "x" * (OUTPUT_LIMIT + 50)

    items = items_of(
        [
            Message("assistant", "", tool_calls=(call, pending)),
            Message("tool", long, tool_call_id="c1", tool_name="bash", ok=False),
        ],
        GATEWAY,
    )

    assert items[0]["brief"] == "pytest -x tests/" and items[0]["ok"] is False
    assert str(items[0]["output"]).endswith("\n...") and len(str(items[0]["output"])) == OUTPUT_LIMIT + 4
    assert items[1] == {"kind": "tool", "name": "read", "brief": "src/a.py"}, "a call with no result yet has no ok"


def test_an_assistant_message_with_no_words_and_no_tools_says_nothing():
    assert items_of([Message("assistant", "   ")], GATEWAY) == []


def test_a_compaction_summary_is_a_note():
    assert items_of([Message("summary", "earlier: fixed the parser")], GATEWAY) == [
        {"kind": "note", "text": "earlier: fixed the parser"}
    ]


def test_unread_counts_what_the_session_said_to_us_and_not_what_it_did():
    items = [
        {"kind": "out", "text": "a"},
        {"kind": "in", "text": "b"},
        {"kind": "tool", "name": "x", "brief": ""},
        {"kind": "reply", "text": "c"},
        {"kind": "note", "text": "d"},
    ]

    assert spoken(items) == 2


def test_the_unread_stretch_begins_at_the_oldest_thing_not_read():
    items = [
        {"kind": "out", "text": "a"},
        {"kind": "in", "text": "b"},
        {"kind": "tool", "name": "x", "brief": ""},
        {"kind": "in", "text": "c"},
        {"kind": "note", "text": "d"},
        {"kind": "reply", "text": "e"},
    ]

    assert first_unread(items, 2) == 3, "the two newest said things, past the tool row and the note"
    assert first_unread(items, 3) == 1
    assert first_unread(items, 0) is None and first_unread([], 1) is None
    assert first_unread(items, 9) == 1, "more unread than there is: the oldest said thing it holds"


def test_the_preview_is_the_last_thing_said_with_you_before_ours_and_is_cut_to_a_line():
    assert preview([{"kind": "in", "text": "first"}, {"kind": "out", "text": "second\n  line"}]) == "You: second line"
    assert preview([{"kind": "out", "text": "q"}, {"kind": "tool", "name": "x", "brief": ""}]) == "You: q"
    assert preview([{"kind": "tool", "name": "x", "brief": ""}, {"kind": "note", "text": "n"}]) == ""
    assert preview([{"kind": "in", "text": "w" * 200}], limit=10) == "w" * 9 + "\u2026"
    assert preview([]) == ""


# -- a harness daemon's external history journal ----------------------------------------------------------------
def test_journal_user_events_are_ours_by_id_or_handle_and_another_senders_are_from_them():
    events = [
        journal(1, "user", text="run the tests", sender=HANDLE, via="user", group=None),
        journal(2, "user", text="by id", sender="someone-else", via="agent", sender_id=GATEWAY),
        journal(3, "user", text="by peer", sender="fix-parser", via="agent", group="review"),
        journal(4, "user", text="no sender", sender=None, via=None),
        journal(5, "user", text="same handle, other id", sender=HANDLE, via="user", sender_id="01someone"),
        journal(6, "user", text=with_reply_request("asked for an answer", GATEWAY), sender=HANDLE, via="user"),
    ]

    assert items_of_events(events, GATEWAY, handle=HANDLE) == [
        {"kind": "out", "text": "run the tests"},
        {"kind": "out", "text": "by id"},
        {"kind": "from", "text": "by peer", "sender": "fix-parser", "via": "agent"},
        {"kind": "from", "text": "no sender", "sender": "?", "via": "external"},
        {"kind": "from", "text": "same handle, other id", "sender": HANDLE, "via": "user"},
        {"kind": "out", "text": "asked for an answer"},
    ]


def test_a_journal_user_event_without_our_handle_is_never_taken_for_ours_and_empty_text_is_skipped():
    events = [
        journal(1, "user", text="hi", sender=HANDLE, via="user"),
        journal(1, "user", text="   \n"),
        journal(1, "user", text=7),
        journal(1, "user"),
        HistoryEvent(1, "user", ["not", "a", "mapping"]),  # type: ignore[arg-type]
    ]

    assert items_of_events(events, GATEWAY) == [{"kind": "from", "text": "hi", "sender": HANDLE, "via": "user"}]


def test_journal_assistant_text_is_what_the_agent_said_and_empty_or_damaged_payloads_are_skipped():
    events = [
        journal(1, "assistant", text="Reading it now."),
        journal(2, "assistant", text="  \n "),
        journal(2, "assistant"),
        journal(2, "assistant", text=7),
        journal(3, "assistant", text="Done."),
    ]

    assert items_of_events(events, GATEWAY) == [
        {"kind": "in", "text": "Reading it now."},
        {"kind": "in", "text": "Done."},
    ]


def test_journal_assistant_deltas_of_one_turn_are_one_answer_and_a_later_turn_starts_another():
    events = [
        journal(1, "assistant", text="Hel"),
        journal(1, "assistant", text="lo"),
        journal(1, "assistant", text=" "),
        journal(1, "assistant", text=""),
        journal(1, "assistant", text="world."),
        journal(1, "assistant", text=" Next."),
        journal(1, "tool_call", call_id="c1", name="bash", arguments={"command": "ls"}),
        journal(1, "tool_result", call_id="c1", text="a.py"),
        journal(1, "assistant", text="Aft"),
        journal(1, "assistant", text="er."),
        journal(2, "assistant", text="Next turn."),
    ]

    assert items_of_events(events, GATEWAY) == [
        {"kind": "in", "text": "Hello world. Next."},
        {"kind": "tool", "name": "bash", "brief": "ls", "ok": True, "output": "a.py"},
        {"kind": "in", "text": "After."},
        {"kind": "in", "text": "Next turn."},
    ]


def test_a_journal_send_message_to_us_is_a_reply_and_another_target_is_a_tool():
    events = [
        journal(
            1, "tool_call", call_id="c1", name="send_message", arguments={"to": GATEWAY, "message": "  all green  "}
        ),
        journal(1, "tool_result", call_id="c1", text="web-gateway: started"),
        journal(1, "tool_call", call_id="c2", name="send_message", arguments={"to": HANDLE, "message": "by name"}),
        journal(
            1, "tool_call", call_id="c3", name="send_message", arguments={"to": "01other", "message": "not for us"}
        ),
        journal(1, "tool_result", call_id="c3", text="Delivered", error=True),
        journal(1, "tool_call", call_id="c4", name="send_message", arguments={"to": GATEWAY, "message": 7}),
    ]

    items = items_of_events(events, GATEWAY, handle=HANDLE)

    assert items == [
        {"kind": "reply", "text": "all green"},
        {"kind": "reply", "text": "by name"},
        {"kind": "tool", "name": "send_message", "brief": "01other", "ok": False, "output": "Delivered"},
        {"kind": "tool", "name": "send_message", "brief": GATEWAY},
    ]
    assert spoken(items) == 2, "a reply is something the agent said to us"


def test_journal_tool_calls_are_paired_with_their_results_and_a_long_output_is_cut():
    long = "x" * (OUTPUT_LIMIT + 50)
    events = [
        journal(1, "tool_call", call_id="c1", name="bash", arguments={"command": "pytest  -x\n  tests/"}),
        journal(1, "tool_result", call_id="c1", text=long, error=False, cancelled=False),
        journal(1, "tool_call", call_id="c2", name="read", arguments={"path": "src/a.py"}),
        journal(1, "tool_result", call_id="c2", text=None, error=True),
        journal(1, "tool_call", call_id="c3", name="bash", arguments={"command": "sleep 9"}),
        journal(1, "tool_result", call_id="c3", text="stopped", cancelled=True),
        journal(1, "tool_call", call_id="c4", name="grep", arguments={"pattern": "TODO"}),
        journal(1, "tool_result", call_id="c9", text="for a call that is not here", error=True),
    ]

    items = items_of_events(events, GATEWAY)

    assert [item["kind"] for item in items] == ["tool", "tool", "tool", "tool"], "the orphan result draws nothing"
    assert items[0]["name"] == "bash" and items[0]["brief"] == "pytest -x tests/" and items[0]["ok"] is True
    assert str(items[0]["output"]).endswith("\n...") and len(str(items[0]["output"])) == OUTPUT_LIMIT + 4
    assert items[1] == {"kind": "tool", "name": "read", "brief": "src/a.py", "ok": False}, "no text, so no output"
    assert items[2] == {"kind": "tool", "name": "bash", "brief": "sleep 9", "ok": False, "output": "stopped"}
    assert items[3] == {"kind": "tool", "name": "grep", "brief": "TODO"}, "a call with no result has no ok"


def test_journal_events_the_chat_does_not_draw_are_ignored_and_damaged_ones_are_tolerated():
    events = [
        journal(1, "user", text="go", sender=HANDLE, via="user"),
        journal(1, "reasoning", text="let me think"),
        journal(1, "plan", items=[["pending", "step"]]),
        journal(1, "tool", name="grep"),
        journal(1, "tool_call", call_id="bad-name", name=None, arguments={"command": "ls"}),
        journal(1, "tool_call", call_id="bad-args", name="bash", arguments="not a mapping"),
        journal(1, "tool_result", call_id=5, text="no call id"),
        journal(1, "surprise", text="unknown"),
        journal(1, "end", text="the answer is only in the end event", error=None),
        journal(1, "assistant", text="the answer"),
    ]

    assert items_of_events(events, GATEWAY, handle=HANDLE) == [
        {"kind": "out", "text": "go"},
        {"kind": "tool", "name": "bash", "brief": ""},
        {"kind": "in", "text": "the answer"},
    ]


def test_a_repeated_journal_call_id_pairs_deterministically_with_the_last_result():
    events = [
        journal(1, "tool_call", call_id="c1", name="bash", arguments={"command": "one"}),
        journal(1, "tool_result", call_id="c1", text="first", error=True),
        journal(1, "tool_call", call_id="c1", name="bash", arguments={"command": "two"}),
        journal(1, "tool_result", call_id="c1", text="second"),
    ]

    items = items_of_events(events, GATEWAY)

    assert [(item["brief"], item["ok"], item.get("output")) for item in items] == [
        ("one", True, "second"),
        ("two", True, "second"),
    ]


def test_journal_tool_update_refines_brief_and_compaction_renders_note():
    events = [
        journal(1, "tool_call", call_id="c1", name="run_command", arguments={}),
        journal(
            1, "tool_update", call_id="c1", title="Run tests", status="in_progress", arguments={"command": "pytest -q"}
        ),
        journal(1, "tool_result", call_id="c1", text="ok", error=False),
        # Turn 2 reuses call_id="c1" — must not overwrite turn 1's brief or result.
        journal(2, "tool_call", call_id="c1", name="run_command", arguments={}),
        journal(2, "tool_update", call_id="c1", title="Running build", status="in_progress"),
        journal(2, "compaction", text="Context compacted", tokens_before=40_000, tokens_after=9_000),
    ]
    items = items_of_events(events, GATEWAY)
    assert items == [
        {"kind": "tool", "name": "run_command", "brief": "pytest -q", "ok": True, "output": "ok"},
        {"kind": "tool", "name": "run_command", "brief": "Running build", "status": "in_progress"},
        {"kind": "note", "text": "Context compacted (40,000 → 9,000 tokens)"},
    ]


def test_journal_items_count_only_the_agents_words_as_spoken_and_preview_our_last_line():
    items = items_of_events(
        [
            journal(1, "user", text="run it", sender=HANDLE, via="user"),
            journal(1, "assistant", text="Reading it."),
            journal(1, "tool_call", call_id="c1", name="bash", arguments={"command": "pytest"}),
            journal(1, "tool_result", call_id="c1", text="ok"),
            journal(1, "assistant", text="All green."),
        ],
        GATEWAY,
        handle=HANDLE,
    )

    assert spoken(items) == 2, "what we said and what the agent did are not unread words"
    assert preview(items) == "All green."
    assert preview(items[:1]) == "You: run it"

"""The stored-message decoder without the JSON round trip: marker and error parity tests."""

from __future__ import annotations

import base64
import binascii
import copy
import json

import pytest
from pydantic import ValidationError
from zett_agent.extensions.compaction import CompactedMessage
from zett_agent.messages import (
    AgentMessage,
    AssistantMessage,
    ImageBytesSource,
    ImageContent,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from zett_agent.stop import StopInfo, StopReason
from zett_agent.storage import decode_messages

from zettcode.engine.storage.records import (
    LINES,
    CompactionLine,
    MessageLine,
    _decode_stored_bytes,
    _dump_messages,
    _load_messages,
    _stored_adapter,
    now,
)


def old_load(value: object) -> object:
    """The decoder this module used before the change: JSON dump, runtime decode, no JSON load."""
    if isinstance(value, (tuple, list)) and (not value or not isinstance(value[0], dict)):
        return value
    return tuple(decode_messages(json.dumps(list(value))))  # type: ignore[arg-type]


def envelope(kind: int, data: dict[str, object]) -> dict[str, object]:
    """Build one stored envelope."""
    return {"kind": kind, "data": data}


def marker(data: bytes) -> dict[str, str]:
    """Build the stored form of raw bytes."""
    return {"__kcs_bytes__": base64.b64encode(data).decode("ascii")}


def messages_fixture() -> list[object]:
    """Return concrete runtime messages covering every stored kind and an image payload."""
    image = ImageContent(
        source=ImageBytesSource(data=b"\x89PNG\r\n\x1a\nimage-bytes", media_type="image/png"),
        detail="high",
        alt_text="alt",
    )
    return [
        SystemMessage(content="instructions", attributes={"flag": True}),
        UserMessage(
            content=[TextContent(text="describe"), image],
            attributes={"blob": b"raw-attribute-bytes"},
            include_in_messages=True,
        ),
        AssistantMessage(
            content="answer",
            reasoning="thought",
            tool_calls=(ToolCall("c1", "grep", {"pattern": "x", "blob": b"tool-arg-bytes"}),),
            replay_blocks=({"type": "server_tool_use", "id": "s1", "name": "search", "input": {}},),
            stop=StopInfo(reason=StopReason.MAX_OUTPUT, raw="length", message="cut off"),
            provider="p",
            model="m",
        ),
        ToolMessage(tool_call_id="c1", name="grep", content="result", success=False),
        AgentMessage(content="internal"),
        CompactedMessage(content="summary"),
    ]


def test_envelopes_with_images_and_bytes_match_the_old_decoder():
    messages = messages_fixture()
    envelopes = _dump_messages(messages)  # type: ignore[arg-type]
    raw = json.loads(json.dumps(envelopes))  # what a file read yields
    decoded = _load_messages(raw)
    assert isinstance(decoded, tuple)
    assert len(decoded) == len(messages)
    assert decoded == tuple(messages)
    assert old_load(copy.deepcopy(raw)) == decoded

    image_part = decoded[1].content[1]  # type: ignore[index]
    assert image_part.source.data == b"\x89PNG\r\n\x1a\nimage-bytes"
    assert decoded[1].attributes["blob"] == b"raw-attribute-bytes"
    assert decoded[2].tool_calls[0].arguments["blob"] == b"tool-arg-bytes"


def test_decode_stored_bytes_reuses_unchanged_objects_and_decodes_nested_markers():
    plain = {"a": 1, "b": "text", "c": None, "d": []}
    assert _decode_stored_bytes(plain) is plain
    empty: dict[str, object] = {}
    assert _decode_stored_bytes(empty) is empty
    plain_list = ["x", 1, [], {}]
    assert _decode_stored_bytes(plain_list) is plain_list
    scalar = "hello"
    assert _decode_stored_bytes(scalar) is scalar
    assert _decode_stored_bytes(None) is None

    assert _decode_stored_bytes(marker(b"abc")) == b"abc"
    multi = {"__kcs_bytes__": "YWJj", "extra": 1}
    assert _decode_stored_bytes(multi) is multi

    nested = {"outer": [{"keep": 1}, {"blob": marker(b"xyz")}], "tail": 2}
    decoded = _decode_stored_bytes(nested)
    assert decoded == {"outer": [{"keep": 1}, {"blob": b"xyz"}], "tail": 2}
    assert decoded is not nested
    assert nested["outer"][1]["blob"] == {"__kcs_bytes__": "eHl6"}  # original untouched

    nested_in_marker = {"__kcs_bytes__": marker(base64.b64encode(b"inner"))}
    assert _decode_stored_bytes(nested_in_marker) == b"inner"

    marker_list = [{"__kcs_bytes__": "YWJj"}]
    decoded_list = _decode_stored_bytes(marker_list)
    assert decoded_list == [b"abc"] and decoded_list is not marker_list


def test_decode_stored_bytes_error_matches_object_hook():
    with pytest.raises(binascii.Error):
        _decode_stored_bytes({"__kcs_bytes__": "not-base64!!"})
    with pytest.raises(binascii.Error):
        decode_messages(
            json.dumps([envelope(2, {"content": [{"source": {"data": {"__kcs_bytes__": "not-base64!!"}}}]})])
        )
    with pytest.raises(TypeError):
        _decode_stored_bytes({"__kcs_bytes__": 5})


def test_load_messages_passes_through_already_decoded_values():
    already = [UserMessage(content="one"), AssistantMessage(content="two")]
    assert _load_messages(already) is already
    assert _load_messages(tuple(already)) == tuple(already)
    empty: list[object] = []
    assert _load_messages(empty) is empty
    assert _load_messages([{"not": "an envelope"}][:0]) == []

    # A list whose first item is not an envelope dict is treated as already-decoded.
    mixed = ["raw", {"kind": 2, "data": {"content": "never decoded"}}]
    assert _load_messages(mixed) is mixed


def test_load_messages_accepts_tuples_and_lists_of_envelopes():
    raw = [envelope(2, {"content": "hi"}), envelope(5, {"content": "summary"})]
    assert _load_messages(raw) == (UserMessage(content="hi"), CompactedMessage(content="summary"))
    assert _load_messages(tuple(raw)) == (UserMessage(content="hi"), CompactedMessage(content="summary"))
    assert old_load(raw) == _load_messages(raw)


def test_load_messages_raises_the_same_errors_as_the_old_decoder():
    bad_kind = [envelope(99, {})]
    with pytest.raises(ValueError):
        _load_messages(copy.deepcopy(bad_kind))
    with pytest.raises(ValueError):
        old_load(copy.deepcopy(bad_kind))

    missing_data = [{"kind": 2}]
    with pytest.raises(KeyError):
        _load_messages(copy.deepcopy(missing_data))
    with pytest.raises(KeyError):
        old_load(copy.deepcopy(missing_data))

    bad_content = [envelope(2, {"content": None})]
    with pytest.raises(ValidationError):
        _load_messages(copy.deepcopy(bad_content))
    with pytest.raises(ValidationError):
        old_load(copy.deepcopy(bad_content))

    bad_marker = [envelope(2, {"content": [{"source": {"data": {"__kcs_bytes__": "bad!!"}}}]})]
    with pytest.raises(binascii.Error):
        _load_messages(copy.deepcopy(bad_marker))
    with pytest.raises(binascii.Error):
        old_load(copy.deepcopy(bad_marker))

    with pytest.raises(TypeError):
        _load_messages({"kind": 2, "data": {"content": "hi"}})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _load_messages(None)


def test_stored_adapter_is_cached_by_kind():
    assert _stored_adapter(2) is _stored_adapter(2)
    assert _stored_adapter(3) is not _stored_adapter(2)
    assert _stored_adapter(5).validate_python({"content": "summary"}) == CompactedMessage(content="summary")


def test_message_line_and_compaction_line_decode_through_the_new_path():
    from zett_agent.extensions.events import MessageTiming

    timing = MessageTiming.instant()
    line = MessageLine(
        id="m1",
        session_id="s1",
        request_id="r1",
        message=(
            envelope(
                2,
                {
                    "content": [
                        {"text": "look"},
                        {
                            "source": {"data": marker(b"bytes"), "media_type": "image/png"},
                            "detail": "auto",
                            "alt_text": None,
                        },
                    ]
                },
            ),
        ),
        timing=timing,
        created_at=now(),
    )
    reparsed = LINES.validate_json(line.model_dump_json())
    assert isinstance(reparsed, MessageLine)
    assert not reparsed.message.decoded
    assert reparsed.message[0].content[1].source.data == b"bytes"  # type: ignore[index]

    compaction = CompactionLine(
        id="c1",
        parent="m1",
        version=1,
        message=(CompactedMessage(content="sum"),),
        created_at=now(),
    )
    as_json = json.loads(compaction.model_dump_json())
    as_json["message"] = [envelope(5, {"content": "sum"})]
    reparsed_compaction = LINES.validate_json(json.dumps(as_json).encode())
    assert isinstance(reparsed_compaction, CompactionLine)
    assert reparsed_compaction.message == (CompactedMessage(content="sum"),)

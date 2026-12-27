"""A stored conversation as a chat: the SDK's messages turned into the items a chat view draws.

The gateway shows a session the way a messenger shows a contact, so a conversation is not a transcript of model
turns but a list of things said (by this gateway, by the session) and a few quiet marks for what the agent did in
between. A harness daemon's conversation is its local external history journal, read as the same kinds of items from
its events (:func:`items_of_events`). This module is that translation and nothing else: no I/O, and nothing about
HTTP, so every rule here is a function of the messages and events it is given.

An item is a plain dict with a ``kind``:

* ``out`` -- this gateway said it (a message the stored conversation records as relayed from the gateway's id);
* ``from`` -- another session or program said it to this one (``sender`` and ``via`` say who);
* ``user`` -- what the person at that session typed, when it is a session with a person at it;
* ``in`` -- what the session's agent answered in words;
* ``reply`` -- the agent used ``send_message`` to speak to this gateway, which is the way a daemon answers;
* ``tool`` -- a tool the agent ran, with a short account of its arguments and how it ended;
* ``note`` -- the summary a compaction left in place of older messages.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence

from zettcode.sdk.external_history import (
    ASSISTANT,
    COMPACTION,
    TOOL_CALL,
    TOOL_RESULT,
    TOOL_UPDATE,
    USER,
    HistoryEvent,
)
from zettcode.sdk.types import Message, brief_of

#: The line added after what the reader typed, asking the agent to answer with ``send_message``. A daemon answers a
#: message only when its model chooses to, and a daemon that goes quiet cannot be told from one with nothing to say.
REPLY_REQUEST = (
    '[Web gateway: when you have finished, reply with send_message(to="{id}", message=...). '
    "If there is nothing to report, say so in one line.]"
)

#: Matches the request above whatever id it carries, so the chat shows what the reader typed and not the scaffolding.
_BEFORE, _AFTER = (re.escape(part) for part in REPLY_REQUEST.split("{id}"))
_REPLY_REQUEST = re.compile(rf"\n\n{_BEFORE}[^\"]*{_AFTER}\Z")

#: Longest tool output kept on an item; the chat shows it folded and has no use for more.
OUTPUT_LIMIT = 1_200

#: The tool an agent speaks to another session with.
SEND_TOOL = "send_message"

#: AGY MCP-prefixed broker send tool name (``mcp_zettcode-<16 hex>_send_message``).
_AGY_SEND_TOOL = re.compile(rf"^mcp_zettcode-[0-9a-f]{{16}}_{re.escape(SEND_TOOL)}$")

#: The kinds that are words said to the reader of the chat, as opposed to what the agent did.
SPOKEN = frozenset({"in", "reply"})


def with_reply_request(text: str, gateway_id: str) -> str:
    """Return the text to send: what the reader typed, then the request to answer with ``send_message``."""
    return f"{text}\n\n{REPLY_REQUEST.format(id=gateway_id)}"


def strip_reply_request(text: str) -> str:
    """Return what the reader typed, without the request :func:`with_reply_request` added."""
    return _REPLY_REQUEST.sub("", text)


def items_of(messages: Sequence[Message], gateway_id: str, *, handle: str = "") -> list[dict[str, object]]:
    """Return the chat items for a conversation, oldest first.

    Args:
        messages: The conversation as the SDK reads it.
        gateway_id: The id this gateway is registered under, which marks a message as its own.
        handle: The name the others call this gateway by, which an agent may address a reply to instead of the id.
    """
    results: dict[str, tuple[bool, str]] = {
        message.tool_call_id: (message.ok, message.text)
        for message in messages
        if message.role == "tool" and message.tool_call_id
    }
    ours = {value for value in (gateway_id, handle) if value}
    items: list[dict[str, object]] = []
    for message in messages:
        if message.role == "summary":
            items.append({"kind": "note", "text": message.text})
        elif message.role == "user":
            items.append(_user_item(message, gateway_id))
        elif message.role == "assistant":
            text = message.text.strip()
            if text:
                items.append({"kind": "in", "text": text})
            for call in message.tool_calls:
                items.append(_tool_item(call.id, call.name, call.arguments, results, ours))
    return items


def items_of_events(events: Sequence[HistoryEvent], gateway_id: str, *, handle: str = "") -> list[dict[str, object]]:
    """Return the chat items for a harness daemon's external history journal, oldest first.

    A journal records what a turn visibly did: what was said, the tools it ran and how each ended. Its other events
    are not things a chat draws -- thoughts, a plan, the old bare tool record and the end of a turn (a failure the
    person is told about arrives as a note, and the turn's words are in its assistant events). An adapter may record
    an answer a delta at a time, so the ``assistant`` events of one turn that run together are joined into the one
    ``in`` item they spell out. A ``send_message`` to this gateway is the ``reply`` it is, as in a native
    conversation. A tool result belongs with its call by id; a result whose call is not among ``events`` is dropped,
    and a repeated id pairs every call with the last result recorded for it.

    Args:
        events: The journal's events, oldest first, as the SDK's external history reads them.
        gateway_id: The id this gateway is registered under, which marks a message as its own.
        handle: The name the others call this gateway by, which a daemon's journal records in place of the id.
    """
    results: dict[tuple[int, str], tuple[bool, str | None]] = {}
    updates: dict[tuple[int, str], dict[str, object]] = {}
    for event in events:
        payload = _event_payload(event)
        call_id = payload.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        key = (event.turn, call_id)
        if event.kind == TOOL_RESULT:
            results[key] = _event_result(payload)
        elif event.kind == TOOL_UPDATE:
            record = updates.setdefault(key, {})
            if isinstance(args := payload.get("arguments"), Mapping):
                existing_args = record.get("arguments")
                merged_args: dict[str, object] = dict(existing_args) if isinstance(existing_args, dict) else {}
                merged_args.update(args)
                record["arguments"] = merged_args
            if isinstance(title := payload.get("title"), str) and title.strip():
                record["title"] = title.strip()
            if isinstance(status := payload.get("status"), str) and status.strip():
                record["status"] = status.strip()
    ours = {value for value in (gateway_id, handle) if value}
    items: list[dict[str, object]] = []
    said: list[str] = []
    said_turn: int | None = None
    for event in events:
        payload = _event_payload(event)
        if event.kind == ASSISTANT:
            text = payload.get("text")
            if isinstance(text, str) and text:
                if said and event.turn != said_turn:
                    _add_said(items, said)
                    said.clear()
                said.append(text)
                said_turn = event.turn
            continue
        if said:
            _add_said(items, said)
            said.clear()
        said_turn = None
        if event.kind == USER:
            text = payload.get("text")
            if isinstance(text, str) and text.strip():
                items.append(_event_user_item(payload, text, gateway_id, handle))
        elif event.kind == COMPACTION:
            summary = payload.get("text")
            if isinstance(summary, str) and summary.strip():
                note_text = summary.strip()
                before = payload.get("tokens_before")
                after = payload.get("tokens_after")
                if type(before) is int and type(after) is int:
                    note_text = f"{note_text} ({before:,} → {after:,} tokens)"
                elif type(before) is int:
                    note_text = f"{note_text} (from {before:,} tokens)"
                elif type(after) is int:
                    note_text = f"{note_text} ({after:,} tokens)"
                items.append({"kind": "note", "text": note_text})
        elif event.kind == TOOL_CALL:
            call_id = payload.get("call_id")
            update_rec = updates.get((event.turn, call_id)) if isinstance(call_id, str) else None
            if update_rec is not None and isinstance(upd_args := update_rec.get("arguments"), Mapping):
                base_args = payload.get("arguments")
                combined_args: dict[str, object] = dict(base_args) if isinstance(base_args, Mapping) else {}
                combined_args.update(upd_args)
                payload = {**payload, "arguments": combined_args}
            tool_item = _event_tool_item(payload, results, ours, turn=event.turn)
            if tool_item is not None:
                if update_rec is not None and tool_item.get("kind") == "tool":
                    if not tool_item.get("brief") and isinstance(upd_title := update_rec.get("title"), str):
                        tool_item["brief"] = upd_title
                    if "ok" not in tool_item and isinstance(upd_status := update_rec.get("status"), str):
                        tool_item["status"] = upd_status
                items.append(tool_item)
    if said:
        _add_said(items, said)
    return items


def _add_said(items: list[dict[str, object]], said: list[str]) -> None:
    """Join the assistant events of one turn into the one ``in`` item they spell out, unless they are blank."""
    text = "".join(said).strip()
    if text:
        items.append({"kind": "in", "text": text})


def _event_payload(event: HistoryEvent) -> Mapping[str, object]:
    """Return a journal event's payload, or an empty mapping when a damaged record carried something else."""
    return event.payload if isinstance(event.payload, Mapping) else {}


def _event_user_item(payload: Mapping[str, object], text: str, gateway_id: str, handle: str) -> dict[str, object]:
    """Return what a journal's ``user`` event shows: ours when this gateway sent it, another sender otherwise."""
    text = strip_reply_request(text)
    sender_id = payload.get("sender_id")
    sender = payload.get("sender")
    via = payload.get("via")
    if isinstance(sender_id, str) and sender_id:
        # An event that carries the stable id is believed over any handle: a sender may reuse another's handle.
        ours = sender_id == gateway_id
    else:
        # A daemon's journal records only the sender's handle, so our name is the sole mark of what we sent.
        ours = bool(handle) and isinstance(sender, str) and sender == handle
    if ours:
        return {"kind": "out", "text": text}
    return {
        "kind": "from",
        "text": text,
        "sender": sender if isinstance(sender, str) and sender else "?",
        "via": via if isinstance(via, str) and via else "external",
    }


def _event_result(payload: Mapping[str, object]) -> tuple[bool, str | None]:
    """Return how a journal's ``tool_result`` ended and its output, or ``None`` when it recorded no text."""
    ok = not (bool(payload.get("error")) or bool(payload.get("cancelled")))
    text = payload.get("text")
    return ok, text if isinstance(text, str) else None


def _event_tool_item(
    payload: Mapping[str, object],
    results: dict[tuple[int, str], tuple[bool, str | None]],
    ours: set[str],
    *,
    turn: int,
) -> dict[str, object] | None:
    """Return a journal tool call as the row it draws: a reply when it spoke to this gateway, otherwise a tool."""
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    arguments = payload.get("arguments")
    is_send = name == SEND_TOOL or _AGY_SEND_TOOL.match(name) is not None
    if is_send and isinstance(arguments, Mapping):
        spoken_to = arguments.get("to")
        said = arguments.get("message")
        if isinstance(spoken_to, str) and spoken_to in ours and isinstance(said, str):
            return {"kind": "reply", "text": said.strip()}
    item: dict[str, object] = {
        "kind": "tool",
        "name": name,
        "brief": brief_of(arguments) if isinstance(arguments, Mapping) else "",
    }
    call_id = payload.get("call_id")
    result = results.get((turn, call_id)) if isinstance(call_id, str) else None
    if result is not None:
        ok, output = result
        item["ok"] = ok
        if output is not None:
            item["output"] = output if len(output) <= OUTPUT_LIMIT else output[:OUTPUT_LIMIT] + "\n..."
    return item


def picture_id(data: bytes) -> str:
    """Return the name a picture is served under: a prefix of its hash, so the same file is the same address."""
    return hashlib.sha256(data).hexdigest()[:20]


def _user_item(message: Message, gateway_id: str) -> dict[str, object]:
    text = strip_reply_request(message.text)
    relay = message.relay
    if relay is None:
        item: dict[str, object] = {"kind": "user", "text": text}
    elif relay.sender_id == gateway_id:
        item = {"kind": "out", "text": text}
    else:
        item = {"kind": "from", "text": text, "sender": relay.sender, "via": relay.via}
    if message.pictures:
        # Named, not inlined: the pictures are fetched one by one and cached, not sent again with every refresh.
        item["images"] = [
            {"id": picture_id(picture.data), "media_type": picture.media_type, "bytes": len(picture.data)}
            for picture in message.pictures
        ]
    return item


def _tool_item(
    call_id: str, name: str, arguments: dict[str, object], results: dict[str, tuple[bool, str]], ours: set[str]
) -> dict[str, object]:
    spoken_to = arguments.get("to")
    said = arguments.get("message")
    if name == SEND_TOOL and isinstance(spoken_to, str) and spoken_to in ours and isinstance(said, str):
        return {"kind": "reply", "text": said.strip()}
    item: dict[str, object] = {"kind": "tool", "name": name, "brief": brief_of(arguments)}
    if call_id in results:
        ok, output = results[call_id]
        item["ok"] = ok
        item["output"] = output if len(output) <= OUTPUT_LIMIT else output[:OUTPUT_LIMIT] + "\n..."
    return item


def spoken(items: Iterable[dict[str, object]]) -> int:
    """Return how many things the session said to this gateway: what a chat counts as unread."""
    return sum(1 for item in items if item["kind"] in SPOKEN)


def first_unread(items: Sequence[dict[str, object]], unread: int) -> int | None:
    """Return where the unread stretch begins, as an index into ``items``, or ``None`` when nothing is unread.

    The newest ``unread`` things the session said are the unread ones, so counting back from the end finds the first.
    A page scrolls to it when a chat is opened, as any messenger does. When more is unread than the items hold (the
    page asked for the end of a long conversation) the answer is the oldest thing it holds: the rest is older still.
    """
    if unread <= 0:
        return None
    left = unread
    for at in range(len(items) - 1, -1, -1):
        if items[at]["kind"] in SPOKEN:
            left -= 1
            if left == 0:
                return at
    for at, item in enumerate(items):
        if item["kind"] in SPOKEN:
            return at
    return None


def preview(items: Sequence[dict[str, object]], limit: int = 90) -> str:
    """Return the line a chat list shows under a name: the last thing said, with ``You:`` before what we said."""
    for item in reversed(items):
        kind = item["kind"]
        if kind not in ("out", "in", "reply", "from", "user"):
            continue
        line = " ".join(str(item["text"]).split())
        if not line:
            continue
        if kind == "out":
            line = f"You: {line}"
        return line if len(line) <= limit else line[: limit - 1] + "\u2026"
    return ""

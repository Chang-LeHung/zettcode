"""Project saved external events into a transcript without a vendor conversation."""

from __future__ import annotations

import json
from collections.abc import Sequence

from zettcode.plugin_api.entries import Entry, EntryStatus
from zettcode.sdk.external_history import ASSISTANT, LEGACY_TOOL, TOOL_CALL, TOOL_RESULT, TURN_END, USER, HistoryEvent

from .transcript import Transcript


def replay_external(
    transcript: Transcript,
    events: Sequence[HistoryEvent],
    *,
    has_older: bool,
    show_sender: bool = True,
    anchors: dict[int | str, Entry] | None = None,
) -> None:
    """Draw the visible events, optionally indexing rows by a key stable across prepends."""

    def call_key(event: HistoryEvent) -> str:
        return f"{event.turn}:{event.payload.get('call_id')}"

    calls = {call_key(event) for event in events if event.kind == TOOL_CALL}
    assistant_turns = {event.turn for event in events if event.kind == ASSISTANT}
    arguments: dict[str, str] = {}
    for event in events:
        data = event.payload
        call = call_key(event)
        version = transcript.version
        anchor: int | str = id(event)
        if event.kind == USER:
            text = str(data.get("text", "")) + ("\n[Image attachments]" if data.get("images") else "")
            transcript.user_message(f"{data.get('sender') or 'User'}: {text}" if show_sender else text)
        elif event.kind == ASSISTANT:
            transcript.append_answer(str(data.get("text", "")))
        elif event.kind == TOOL_CALL:
            args = data.get("arguments")
            arguments[call] = json.dumps(args, ensure_ascii=False, indent=2)
            transcript.start_tool(call, str(data.get("name", "Tool")), {})
            anchor = call
        elif event.kind == TOOL_RESULT:
            status = EntryStatus.FAILED if data.get("error") else EntryStatus.COMPLETED
            text = str(data.get("text") or "(no text)")
            if call not in calls:
                transcript.start_tool(call, "Tool result", {})  # the call may be on an older page
                if anchors is not None:
                    anchors[call] = transcript.entries[-1]
            body = f"Arguments: {arguments.pop(call)}\n\n{text}" if call in arguments else text
            transcript.complete_tool(call, body, status=status, wait=False)
        elif event.kind == LEGACY_TOOL:
            transcript.notice(f"{data.get('name')} (older record; no details)")
        elif event.kind == TURN_END:
            if data.get("interrupted"):
                transcript.notice("Interrupted")
            elif error := data.get("error"):
                transcript.error(str(error))
            # At a partial turn boundary an older page may already contain the answer text.
            elif event.turn not in assistant_turns and not (has_older and event.turn == events[0].turn):
                if answer := data.get("text"):
                    transcript.append_answer(str(answer))
        if anchors is not None and event.kind != TOOL_RESULT and transcript.version != version:
            anchors[anchor] = transcript.entries[-1]
    for call, args in arguments.items():
        transcript.complete_tool(
            call, f"Result not confirmed\nArguments: {args}", status=EntryStatus.SKIPPED, wait=False
        )

"""Project saved external events into a transcript without a vendor conversation."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from zettcode.messaging.relayed import Relayed
from zettcode.plugin_api.entries import Entry, EntryStatus, ThinkingEntry
from zettcode.sdk.external_history import (
    ASSISTANT,
    COMPACTION,
    LEGACY_TOOL,
    PLAN,
    REASONING,
    SUBAGENT_ACTIVITY,
    TOOL_CALL,
    TOOL_RESULT,
    TOOL_UPDATE,
    TURN_END,
    USER,
    HistoryEvent,
)

from .external_tools import extract_external_plan
from .transcript import Transcript


def replay_external(
    transcript: Transcript,
    events: Sequence[HistoryEvent],
    *,
    harness: str,
    has_older: bool,
    anchors: dict[int | str, Entry] | None = None,
    on_plan: Callable[[tuple[tuple[str, str], ...]], None] | None = None,
) -> None:
    """Draw the visible events, optionally indexing rows by a key stable across prepends."""

    def call_key(event: HistoryEvent) -> str:
        return f"{event.turn}:{event.payload.get('call_id')}"

    calls = {call_key(event) for event in events if event.kind == TOOL_CALL}
    assistant_turns = {event.turn for event in events if event.kind == ASSISTANT}
    pending: dict[str, None] = {}
    last_reasoning_turn: int | None = None
    for event in events:
        data = event.payload
        call = call_key(event)
        version = transcript.version
        anchor: int | str = id(event)
        if event.kind != REASONING:
            last_reasoning_turn = None
        if event.kind == USER:
            import base64

            raw_imgs = data.get("images")
            decoded_images: list[tuple[bytes, str]] = []
            if isinstance(raw_imgs, list):
                for item in raw_imgs:
                    if (
                        isinstance(item, dict)
                        and isinstance(item.get("data"), str)
                        and isinstance(item.get("media_type"), str)
                    ):
                        try:
                            decoded_images.append((base64.b64decode(item["data"]), item["media_type"]))
                        except Exception:  # noqa: BLE001
                            continue
            base_text = str(data.get("text", ""))
            text = base_text + ("\n[Image attachments]" if raw_imgs and not decoded_images else "")
            sender, via, group = data.get("sender"), data.get("via"), data.get("group")
            sender_id = data.get("sender_id")
            # Earlier foreground journals recorded sender and origin but no stable ID.
            if (
                isinstance(sender, str)
                and isinstance(via, str)
                and (isinstance(sender_id, str) or (sender, via, group) != ("User", "user", None))
            ):
                transcript.relayed_message(
                    Relayed(
                        sender_id if isinstance(sender_id, str) else "",
                        sender,
                        base_text + ("\n[Image attachments]" if raw_imgs else ""),
                        via=via,
                        group=group if isinstance(group, str) else "",
                    )
                )
            else:
                transcript.user_message(text, images=tuple(decoded_images))
        elif event.kind == ASSISTANT:
            transcript.append_answer(str(data.get("text", "")))
        elif event.kind == REASONING:
            if reasoning := str(data.get("text", "")):
                if (
                    last_reasoning_turn == event.turn
                    and transcript.entries
                    and isinstance(previous := transcript.entries[-1], ThinkingEntry)
                ):
                    previous.text += reasoning
                    transcript._changed(previous)
                else:
                    transcript.restore_thinking(reasoning, None)
                    last_reasoning_turn = event.turn
        elif event.kind == PLAN:
            if on_plan is not None and isinstance(raw_items := data.get("items"), list):
                plan = tuple(
                    (str(item[0]), str(item[1]))
                    for item in raw_items
                    if isinstance(item, list) and len(item) == 2 and str(item[1]).strip()
                )
                on_plan(plan)
        elif event.kind == TOOL_CALL:
            pending[call] = None
            name = data.get("name")
            tool_name = name if isinstance(name, str) else "Tool"
            transcript.start_external_tool(harness, call, tool_name, data.get("arguments"))
            if (
                on_plan is not None
                and (extracted := extract_external_plan(harness, tool_name, data.get("arguments"))) is not None
            ):
                on_plan(extracted)
            anchor = call
        elif event.kind == TOOL_UPDATE:
            raw_title = data.get("title")
            raw_args = data.get("arguments")
            transcript.update_external_tool(
                call,
                harness=harness,
                title=raw_title if isinstance(raw_title, str) and raw_title else None,
                arguments=raw_args if isinstance(raw_args, dict) else None,
            )
        elif event.kind == TOOL_RESULT:
            status = (
                EntryStatus.FAILED
                if data.get("error")
                else EntryStatus.SKIPPED
                if data.get("cancelled")
                else EntryStatus.COMPLETED
            )
            output = data.get("text")
            if call not in calls:
                transcript.start_external_tool(harness, call, "Tool result", None)  # call may be on an older page
                if anchors is not None:
                    anchors[call] = transcript.entries[-1]
            pending.pop(call, None)
            transcript.complete_tool(call, output if isinstance(output, str) else "", status=status, wait=False)
        elif event.kind == SUBAGENT_ACTIVITY:
            raw_call_id = data.get("call_id")
            name = str(data.get("name") or "subagent")
            status_str = str(data.get("status") or "progress")
            detail = str(data.get("detail") or "").strip()
            label = (
                detail
                if status_str == "progress" and detail
                else f"{name} ({status_str}): {detail}"
                if detail
                else f"{name} ({status_str})"
            )
            if isinstance(raw_call_id, str) and raw_call_id:
                transcript.update_external_task_activity(f"{event.turn}:{raw_call_id}", label)
            else:
                agent_id = str(data.get("agent_id") or "")
                if agent_id:
                    synth_call = f"{event.turn}:subagent:{agent_id}"
                    if transcript._find_tool(synth_call) is None:
                        pending[synth_call] = None
                        tool_name = "subagent" if harness == "codex" else "Task"
                        transcript.start_external_tool(
                            harness,
                            synth_call,
                            tool_name,
                            {"subagent_type": name, "description": detail or name},
                        )
                        anchor = synth_call
                    if status_str in ("completed", "failed"):
                        pending.pop(synth_call, None)
                        transcript.complete_tool(
                            synth_call,
                            detail or status_str,
                            status=EntryStatus.FAILED if status_str == "failed" else EntryStatus.COMPLETED,
                            wait=False,
                        )
                    else:
                        transcript.update_external_task_activity(synth_call, label)
        elif event.kind == COMPACTION:
            text = str(data.get("text", "") or "Context compacted")
            before = data.get("tokens_before")
            after = data.get("tokens_after")
            if type(before) is int and type(after) is int:
                text = f"{text} ({before:,} → {after:,} tokens)"
            elif type(before) is int:
                text = f"{text} (from {before:,} tokens)"
            elif type(after) is int:
                text = f"{text} ({after:,} tokens)"
            transcript.restore_compaction(text)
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
    for call in pending:
        transcript.complete_tool(call, "Result not confirmed", status=EntryStatus.SKIPPED, wait=False)

"""Scoped foreground messaging tools. The adapter gets results, never broker credentials."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping

from zettcode.broker.models import SendError
from zettcode.harness import Tool, ToolResult
from zettcode.messaging.history import format_history
from zettcode.messaging.messenger import Messenger
from zettcode.modes import MODE_STEER, MODES


def messaging_tools(
    messenger: Messenger, session_id: str, current: Callable[[], bool], *, messaging_only: bool = False
) -> tuple[Tool, ...]:
    actions = ("create", "add", "remove", "leave", "delete")

    def tool(
        name: str,
        description: str,
        properties: dict[str, object],
        required: list[str],
        call: Callable[[Mapping[str, object]], Awaitable[ToolResult]],
    ) -> Tool:
        async def invoke(args: Mapping[str, object]) -> ToolResult:
            client = messenger.client

            def bound() -> bool:
                mine = client.session
                return current() and mine is not None and mine.session_id == session_id

            if (
                not bound()
                or not await client.wait_registered(client.request_timeout)
                or not bound()
                or not any(peer.session_id == session_id for peer in client.roster)
            ):
                return ToolResult("Foreground session is not registered with the broker.", True)
            try:
                return await call(args)
            except SendError as error:
                return ToolResult(str(error), True)

        return Tool(
            name,
            description,
            {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            invoke,
        )

    async def list_sessions(_args: Mapping[str, object]) -> ToolResult:
        return ToolResult(json.dumps([peer.to_wire(include_branch_cache=False) for peer in messenger.peers()]))

    async def list_groups(_args: Mapping[str, object]) -> ToolResult:
        return ToolResult(json.dumps([group.name for group in messenger.groups()]))

    async def send_message(args: Mapping[str, object]) -> ToolResult:
        target, group = args.get("to", ""), args.get("group", "")
        text, mode = args.get("message"), args.get("mode", MODE_STEER)
        if (
            not isinstance(target, str)
            or not isinstance(group, str)
            or not isinstance(text, str)
            or not text.strip()
            or not isinstance(mode, str)
            or mode not in MODES
            or bool(target.strip()) == bool(group.strip())
        ):
            return ToolResult("Provide exactly one of to/group, a nonblank message, and steer or followup.", True)
        if group.strip():
            sent = await messenger.send_group(group.strip().removeprefix("#"), text, mode=mode)
            return ToolResult(
                json.dumps(
                    {
                        "delivered": [(peer.handle, disposition) for peer, disposition in sent.delivered],
                        "failed": sent.failed,
                    }
                )
            )
        target = target.strip()
        answering = messenger.answering
        # A reply to the active sender's ID must never fall back to a lookalike alias.
        exact = answering is not None and target == answering.sender_id
        delivery = await messenger.send(target, text, mode=mode, exact=exact)
        return ToolResult(f"{delivery.to.handle}: {delivery.disposition}")

    async def message_history(args: Mapping[str, object]) -> ToolResult:
        session, group, limit = args.get("session", ""), args.get("group", ""), args.get("limit", 20)
        if not isinstance(session, str) or not isinstance(group, str) or type(limit) is not int or (session and group):
            return ToolResult("Provide at most one of session/group and an integer limit.", True)
        messages, _ = await messenger.history(with_=session, group=group, limit=max(1, min(100, limit)))
        return ToolResult(format_history(messages, session_id))

    async def manage_group(args: Mapping[str, object]) -> ToolResult:
        action, group, members = args.get("action"), args.get("group"), args.get("members", "")
        if (
            not isinstance(action, str)
            or action not in actions
            or not isinstance(group, str)
            or not group.strip()
            or not isinstance(members, str)
        ):
            return ToolResult("Provide a valid action, group name and optional comma-separated members.", True)
        found = await messenger.manage_group(
            action, group, [part.strip() for part in members.split(",") if part.strip()]
        )
        return ToolResult(
            f"Group #{found.name} has {len(found.members)} members." if found else "Group no longer exists."
        )

    string = {"type": "string"}
    trio = (
        tool("list_sessions", "List reachable ZettCode sessions.", {}, [], list_sessions),
        tool("list_groups", "List the broker groups you belong to.", {}, [], list_groups),
        tool(
            "send_message",
            "Send to one session or group.",
            {
                "to": string,
                "group": string,
                "message": string,
                "mode": {"enum": list(MODES)},
            },
            ["message"],
            send_message,
        ),
    )
    if messaging_only:
        return trio
    return (
        *trio,
        tool(
            "message_history",
            "Read recent broker messages with a session or in a group.",
            {
                "session": string,
                "group": string,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            [],
            message_history,
        ),
        tool(
            "manage_group",
            "Create, add/remove members, leave or delete a group.",
            {
                "action": {"enum": list(actions)},
                "group": string,
                "members": string,
            },
            ["action", "group"],
            manage_group,
        ),
    )

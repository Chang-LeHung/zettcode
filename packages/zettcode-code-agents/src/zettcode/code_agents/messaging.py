"""A turn-scoped MCP server that speaks through the agent's existing broker session."""

from __future__ import annotations

import asyncio
import secrets
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

import uvicorn
from mcp.server.mcpserver import MCPServer
from starlette.types import ASGIApp, Receive, Scope, Send

from zettcode.broker.external import ExternalSession
from zettcode.broker.models import SendError

INSTRUCTIONS = (
    "Use the zettcode MCP tools for coordination: list_sessions finds active peers; list_groups shows groups you "
    "belong to; send_message sends to one peer or group. Delivery does not mean the recipient has finished. "
    "Not every message needs a reply. Ignore FYIs, acknowledgements, and unrelated group traffic unless you have "
    "something useful to add. For peer and group messages, call send_message only if a reply or update is needed; "
    "your final text is not sent. For direct user chats, answer normally without duplicating the answer via this tool."
)


def tools(session: ExternalSession, *, hops: int = 0) -> MCPServer[Any]:
    """Bind tool calls to this agent's broker identity and the turn's relay hop count."""
    mcp = MCPServer("zettcode", instructions=INSTRUCTIONS)

    @mcp.tool()
    def list_sessions() -> dict[str, Any]:
        """List connected sessions and their handles, IDs, titles and status."""
        return {"self": session.session_id, "sessions": [peer.to_wire() for peer in session.roster]}

    @mcp.tool()
    def list_groups() -> dict[str, Any]:
        """List the group chats this session can send to, with member session IDs."""
        return {"groups": [{"name": group.name, "members": list(group.members)} for group in session.groups]}

    @mcp.tool()
    async def send_message(
        message: str,
        to: str = "",
        group: str = "",
        mode: Literal["steer", "followup"] = "followup",
    ) -> dict[str, Any]:
        """Send a useful reply or update to one session (to) or one joined group (group).

        Not every message needs a reply. Skip acknowledgements, FYIs and unrelated group traffic unless you have
        something useful to add. Do not repeat a message or send a courtesy reply that would start a reply loop.
        """
        if bool(to.strip()) == bool(group.strip()):
            raise ValueError("specify exactly one of to or group")
        try:
            if group.strip():
                sent = await session.send_group(group.strip(), message, mode=mode, hops=hops)
                return {
                    "group": sent.group,
                    "delivered": [{"to": peer.handle, "disposition": state} for peer, state in sent.delivered],
                    "failed": [{"to": handle, "reason": reason} for handle, reason in sent.failed],
                }
            delivery = await session.send(to.strip(), message, mode=mode, hops=hops)
        except SendError as error:
            raise ValueError(f"{error.reason}: {error}") from None
        return {"to": delivery.to.handle, "disposition": delivery.disposition}

    return mcp


class _TurnServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # This is a task in the gateway, not the process's web server.
        yield


@dataclass(frozen=True, slots=True)
class Endpoint:
    url: str
    token: str = field(repr=False)

    @property
    def authorization(self) -> str:
        return f"Bearer {self.token}"


def _require_bearer(app: ASGIApp, token: bytes) -> ASGIApp:
    async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = [value for name, value in scope["headers"] if name == b"authorization"]
            if len(headers) == 1:
                scheme, _, value = headers[0].partition(b" ")
                if scheme.lower() == b"bearer" and secrets.compare_digest(value, token):
                    await app(scope, receive, send)
                    return
            await send({"type": "http.response.start", "status": 401, "headers": [(b"www-authenticate", b"Bearer")]})
            await send({"type": "http.response.body", "body": b"Unauthorized"})
            return
        await app(scope, receive, send)

    return authenticated


@asynccontextmanager
async def endpoint(session: ExternalSession, *, hops: int = 0) -> AsyncIterator[Endpoint]:
    """Serve MCP on loopback; the bearer is valid only on this turn's listener."""
    path = "/mcp"
    token = secrets.token_urlsafe(32)
    app = tools(session, hops=hops).streamable_http_app(streamable_http_path=path, stateless_http=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = _TurnServer(
            uvicorn.Config(
                _require_bearer(app, token.encode("ascii")),
                lifespan="on",
                ws="none",
                access_log=False,
                log_config=None,
                timeout_graceful_shutdown=2,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("the code agent's messaging tools could not start")
                await asyncio.sleep(0.01)
            yield Endpoint(f"http://127.0.0.1:{port}{path}", token)
        finally:
            server.should_exit = True
            await task

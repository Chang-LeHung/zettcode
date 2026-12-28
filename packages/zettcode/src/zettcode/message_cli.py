"""Send text to a live ZettCode session without starting an agent."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from typing import TYPE_CHECKING
from uuid import uuid4

from zettcode.modes import MODE_FOLLOWUP, MODES

if TYPE_CHECKING:
    from zettcode.broker.external import ExternalPublisher

_TITLE = "ZettCode CLI"


def add_message_arguments(parser: argparse.ArgumentParser) -> None:
    """Declare the same interface for top-level help and direct dispatch."""
    commands = parser.add_subparsers(dest="action", required=True)
    send = commands.add_parser("send", help="send a text message as the local CLI", allow_abbrev=False)
    target = send.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--to",
        metavar="SESSION",
        help="recipient's handle, session ID, or 'self' for the current ZettCode session",
    )
    target.add_argument("--group", metavar="NAME", help="temporarily join an existing group as the local broker owner")
    send.add_argument("--text", required=True, help="message text")
    send.add_argument("--mode", choices=MODES, default=MODE_FOLLOWUP, help="busy-recipient mode (default: followup)")


async def _run(args: argparse.Namespace) -> tuple[int, dict[str, object]]:
    # Python 3.10 asyncio.run does not turn Ctrl-C into cancellation of the main task only.
    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()
    assert owner is not None
    received: signal.Signals | None = None

    def terminate(signum: signal.Signals) -> None:
        nonlocal received
        if received is None:
            received = signum
            owner.cancel()

    signals = (signal.SIGINT, signal.SIGTERM) if os.name == "posix" else ()
    previous = {signum: signal.getsignal(signum) for signum in signals}
    for signum in signals:
        loop.add_signal_handler(signum, terminate, signum)
    receipt: dict[str, object] = {"sender": _TITLE, "via": "external", "mode": args.mode}
    try:
        return await _send(args, receipt)
    except asyncio.CancelledError:
        if "to" in receipt or "delivered" in receipt:
            return 0, {**receipt, "ok": True}
        return 128 + (received or signal.SIGINT), {
            **receipt,
            "ok": False,
            "error": {"reason": "interrupted", "message": "Send interrupted; delivery was not confirmed."},
        }
    finally:
        for signum, handler in previous.items():
            loop.remove_signal_handler(signum)
            if handler is not None:
                signal.signal(signum, handler)


def _resolve_target(target: str) -> tuple[str, bool]:
    """Resolve literal ``self`` strictly from ``ZETTCODE_SESSION_ID``; return ``(target, exact)``."""
    if target != "self":
        return target, False
    from zettcode.broker.models import SendError
    from zettcode.broker.protocol import SESSION_ID
    from zettcode.engine.plugins.environment import SESSION_ENV

    candidate = os.environ.get(SESSION_ENV)
    if candidate is None:
        raise SendError("invalid", "--to self needs a session ID from a ZettCode shell")
    if candidate == "self" or not SESSION_ID.fullmatch(candidate):
        raise SendError("invalid", "--to self got an invalid session ID from its shell")
    return candidate, True


async def _send(args: argparse.Namespace, receipt: dict[str, object]) -> tuple[int, dict[str, object]]:
    from zettcode.broker.external import ExternalError, ExternalPublisher
    from zettcode.broker.models import SendError
    from zettcode.broker.protocol import ACK_TIMEOUT

    try:
        resolved_to, exact = _resolve_target(args.to) if args.group is None else ("", False)
        async with ExternalPublisher(_TITLE, timeout=ACK_TIMEOUT + 5) as publisher:
            if args.group is not None:
                await _send_group(publisher, args.group, args.text, args.mode, receipt)
            else:
                result = await publisher.send(resolved_to, args.text, mode=args.mode, exact=exact)
                receipt.update(to=result.to.to_wire(), disposition=result.disposition)
    except (ExternalError, SendError) as error:
        reason = error.reason if isinstance(error, SendError) else "offline"
        return 1, {**receipt, "ok": False, "error": {"reason": reason, "message": str(error)}}
    return 0, {**receipt, "ok": True}


async def _send_group(
    publisher: ExternalPublisher, group: str, text: str, mode: str, receipt: dict[str, object]
) -> None:
    from zettcode.broker.external import ExternalError, ExternalSession
    from zettcode.broker.models import GroupInfo, Incoming, Receipt, SendError

    def refuse(_: Incoming) -> Receipt:
        return Receipt(False, "the CLI publisher cannot receive messages")

    publisher.require_current_protocol()
    session_id = f"zettcode-cli-{uuid4().hex}"
    session = ExternalSession(
        session_id, _TITLE, directory=publisher.directory, spawner=lambda _: None, on_message=refuse
    )
    join: asyncio.Task[GroupInfo | None] | None = None

    async def cleanup() -> None:
        # Let an in-flight join settle before removal, including when the caller is cancelled. Use the
        # owner's HTTP client, not the temporary WebSocket: membership outlives a disconnect.
        if join is not None:
            await asyncio.gather(join, return_exceptions=True)
            try:
                await publisher.remove_group_member(group, session_id)
            except SendError as error:
                if error.reason not in ("unknown", "invalid"):
                    receipt["cleanup_warning"] = {"reason": error.reason, "message": str(error)}
            except ExternalError as error:
                receipt["cleanup_warning"] = {"reason": "offline", "message": str(error)}
        await session.close()

    try:
        await session.connect()
        receipt["sender_session_id"] = session_id
        join = asyncio.create_task(session.join_group(group))
        await asyncio.shield(join)
        result = await session.send_group(group, text, mode=mode)
        receipt.update(
            group=result.group,
            delivered=[{"to": peer.to_wire(), "disposition": disposition} for peer, disposition in result.delivered],
            failed=[{"handle": handle, "reason": reason} for handle, reason in result.failed],
        )
    finally:
        task = asyncio.create_task(cleanup())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise


def message_program(argv: list[str]) -> int:
    """Print a single JSON receipt; do not start or reload the broker."""
    parser = argparse.ArgumentParser(prog="zettcode message", description=__doc__, allow_abbrev=False)
    add_message_arguments(parser)
    status, receipt = asyncio.run(_run(parser.parse_args(argv)))
    print(json.dumps(receipt))
    return status

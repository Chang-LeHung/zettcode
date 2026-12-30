"""``zettcode hub`` / ``zettcode-im`` command line: manage the independent ``im-hub`` daemon and pairing approvals."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path

from zettcode.filelock import SingletonLock
from zettcode.version import __version__

from .adapter import PLATFORM_META
from .bindings import DEFAULT_IM_DIR, BindingsStore
from .hub import DEFAULT_TURN_TIMEOUT, ImHub, ensure_hub_running, restart_hub, stop_hub
from .worker import Worker

_HUB_ACTIONS: tuple[tuple[str, str], ...] = (
    ("start", "start the background IM hub daemon"),
    ("stop", "stop the background IM hub daemon"),
    ("restart", "restart the background IM hub daemon"),
    ("status", "show hub status and all Bot channel bindings"),
    ("run", "run the IM hub in the foreground"),
    ("logs", "print the tail of the IM hub log"),
)


def _add_hub_actions(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    for action, desc in _HUB_ACTIONS:
        item = subparsers.add_parser(action, help=desc, description=desc)
        item.add_argument("--root", type=Path, default=DEFAULT_IM_DIR, help=f"IM state directory ({DEFAULT_IM_DIR})")
        if action == "run":
            item.add_argument(
                "--turn-timeout",
                type=float,
                default=DEFAULT_TURN_TIMEOUT,
                help=f"seconds to wait for one Bot reply (default: {int(DEFAULT_TURN_TIMEOUT)})",
            )
        if action == "logs":
            item.add_argument("-n", "--lines", type=int, default=40, help="number of lines to print")


def _add_pair_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    pair = subparsers.add_parser("pair", help="list, approve, or reject IM pairing codes")
    pair_sub = pair.add_subparsers(dest="pair_action")
    p_list = pair_sub.add_parser("list", help="list active pending pairing codes")
    p_list.add_argument("--root", type=Path, default=DEFAULT_IM_DIR)
    p_list.add_argument("--bot", default=None, help="filter by bot_id")

    p_app = pair_sub.add_parser("approve", help="approve a 6-character pairing code")
    p_app.add_argument("code", help="6-character pairing code")
    p_app.add_argument("--root", type=Path, default=DEFAULT_IM_DIR)
    p_app.add_argument("--bot", default=None)

    p_rej = pair_sub.add_parser("reject", help="reject a 6-character pairing code")
    p_rej.add_argument("code", help="6-character pairing code")
    p_rej.add_argument("--root", type=Path, default=DEFAULT_IM_DIR)
    p_rej.add_argument("--bot", default=None)


def build_hub_parser(prog: str = "zettcode hub") -> argparse.ArgumentParser:
    """Return the parser for ``zettcode hub [start|stop|restart|status|logs|run|pair]``."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Manage the independent multi-platform IM hub "
            "(WeChat, WeCom, Feishu/Lark, DingTalk, Telegram, Slack, Discord) for ZettCode Bots."
        ),
    )
    sub = parser.add_subparsers(dest="action")
    _add_hub_actions(sub)
    _add_pair_parser(sub)
    return parser


def build_parser() -> argparse.ArgumentParser:
    """Return the parser for the standalone ``zettcode-im`` console script."""
    parser = argparse.ArgumentParser(
        prog="zettcode-im",
        description=(
            "Independent multi-platform IM hub "
            "(WeChat, WeCom, Feishu/Lark, DingTalk, Telegram, Slack, Discord) for ZettCode Bots."
        ),
    )
    parser.add_argument("--version", action="version", version=f"zettcode-im {__version__}")
    sub = parser.add_subparsers(dest="group")

    hub = sub.add_parser("hub", help="manage the independent background IM hub daemon")
    hub_sub = hub.add_subparsers(dest="action")
    _add_hub_actions(hub_sub)
    _add_pair_parser(sub)
    return parser


def hub_program(argv: list[str] | None = None) -> int:
    """Entry point for ``zettcode hub ...``."""
    parser = build_hub_parser()
    args = parser.parse_args(argv)
    action = getattr(args, "action", None)
    if action == "pair":
        return _pair_command(args)
    return _hub_command(args)


def main(argv: list[str] | None = None) -> int:
    """Entry point for the standalone ``zettcode-im`` script."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.group is None:
        parser.print_help()
        return 0
    if args.group == "hub":
        return _hub_command(args)
    if args.group == "pair":
        return _pair_command(args)
    parser.print_help()
    return 2


def _hub_command(args: argparse.Namespace) -> int:
    action = getattr(args, "action", None) or "status"
    root = getattr(args, "root", DEFAULT_IM_DIR)
    store = BindingsStore(root)
    if action == "start":
        try:
            pid = ensure_hub_running(store)
        except RuntimeError as error:
            print(f"could not start im-hub: {error}")
            return 3
        print(f"im-hub running (pid {pid})")
        return 0
    if action == "stop":
        outcome = stop_hub(store)
        print(outcome)
        return 3 if Worker(store.hub_dir).running() else 0
    if action == "restart":
        try:
            pid = restart_hub(store)
        except RuntimeError as error:
            print(f"could not restart im-hub: {error}")
            return 3
        print(f"im-hub restarted (pid {pid})")
        return 0
    if action == "logs":
        text = Worker(store.hub_dir).tail(getattr(args, "lines", 40))
        print(text or f"nothing has been written to {Worker(store.hub_dir).log} yet")
        return 0
    if action == "status":
        worker = Worker(store.hub_dir)
        snap = store.read_status()
        print(f"im-hub:    running (pid {worker.pid()})" if worker.running() else "im-hub:    not running")
        print(f"broker:    {'connected' if worker.running() and snap.broker_connected else 'disconnected'}")
        bindings = store.list_all()
        if not bindings:
            print("bindings:  none (use `/connect` inside any ZettCode session)")
            return 0
        print("bindings:")
        for item in bindings:
            meta = PLATFORM_META.get(item.platform)
            label = meta.title if meta is not None else item.platform
            live = snap.bindings.get(item.binding_id) if worker.running() else None
            state = live.state if live is not None else ("disabled" if not item.enabled else "stopped")
            pending = len(item.active_pending_pairs())
            extra = f" · {pending} pending" if pending else ""
            err = f" · {live.error}" if (live is not None and live.error) else ""
            owner = (
                f"session:{item.target_name or item.session_id[:8]}"
                if item.target_kind == "session" and item.session_id
                else item.bot_id
            )
            print(f"  - {owner} -> {label} [{state}] policy={item.dm_policy} allow={len(item.allow)}{extra}{err}")
        return 0
    if action == "run":
        return asyncio.run(_run_hub(store, turn_timeout=getattr(args, "turn_timeout", DEFAULT_TURN_TIMEOUT)))
    return 2


async def _run_hub(store: BindingsStore, *, turn_timeout: float) -> int:
    store.hub_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    worker = Worker(store.hub_dir)
    lock = SingletonLock(worker.lock)
    if not lock.acquire(wait=0.2):
        print("another im-hub is already running")
        return 3
    worker.write_pid(os.getpid())
    hub = ImHub(store=store, turn_timeout=turn_timeout)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, hub.stop)
        except (NotImplementedError, RuntimeError, ValueError):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(hub.stop))
    print(f"im-hub running (root: {store.root})", flush=True)
    try:
        await hub.run()
        return 0
    finally:
        with contextlib.suppress(OSError):
            worker.pid_file.unlink()
        lock.release()


def _pair_command(args: argparse.Namespace) -> int:
    action = getattr(args, "pair_action", None) or "list"
    store = BindingsStore(getattr(args, "root", DEFAULT_IM_DIR))
    if action == "list":
        bindings = store.list_for_bot(args.bot) if getattr(args, "bot", None) else store.list_all()
        found = False
        for binding in bindings:
            for pair in binding.active_pending_pairs():
                found = True
                who = f"{pair.user_name} ({pair.user_id})" if pair.user_name else pair.user_id
                print(f"{pair.code}  bot={binding.bot_id}  platform={binding.platform}  sender={who}")
        if not found:
            print("no pending pairing requests")
        return 0
    if action == "approve":
        approved = store.approve_pairing_code(args.code, bot_id=args.bot)
        if approved is None:
            print(f"no active pairing code matching {args.code!r}")
            return 2
        binding, sender = approved
        who = f"{sender.user_name} ({sender.user_id})" if sender.user_name else sender.user_id
        print(f"approved {who} for Bot '{binding.bot_id}' on {binding.platform}")
        return 0
    if action == "reject":
        if not store.reject_pairing_code(args.code, bot_id=args.bot):
            print(f"no active pairing code matching {args.code!r}")
            return 2
        print(f"rejected pairing code {args.code.strip().upper()}")
        return 0
    return 2


__all__ = ["build_hub_parser", "build_parser", "hub_program", "main"]


if __name__ == "__main__":
    sys.exit(main())

"""``zettcode start|stop|restart [broker|gateway|hub|all]``: the background processes as one set.

``zettcode broker``, ``zettcode gateway``, and ``zettcode hub`` each manage their own process and keep their own flags.
These three words are the short way to the same actions, and add ``all`` (broker, gateway, and the IM hub when it is
running or has enabled IM bindings, in the order that works: the gateway and IM hub are clients of the broker, so they
stop before the broker and start after it; when the IM hub is neither running nor configured with any enabled binding,
``all`` leaves it alone so users without IM channels do not start it unexpectedly).

* ``start all``: the broker, then the gateway (with the settings it last ran with, or the defaults), then the IM hub
  when it is already running or has enabled IM bindings.
* ``stop all``: the gateway, then the IM hub (when running), then the broker.
* ``restart all``: the gateway stops, the IM hub stops (when running), the broker restarts (and the background agents
  on it with it, after the usual question unless ``-y``), and the gateway (with its saved settings) plus the IM hub
  (when it was running or has enabled IM bindings) start again.

The target defaults to ``all``. A gateway's own flags (``--port``, ``--token``...) belong to ``zettcode gateway``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable

from zettcode.broker import cli as broker_cli
from zettcode.broker.files import broker_dir
from zettcode.daemon.companions import DaemonCompanions
from zettcode.gateway import cli as gateway_cli
from zettcode.gateway import runfile
from zettcode.gateway.settings import Settings, default_directory

#: One thing to do to one process; it is told whether a restart may skip its question.
Step = Callable[[bool], int]

TARGETS = ("broker", "gateway", "hub", "all")


def build_parser(action: str) -> argparse.ArgumentParser:
    """Return the parser for one action: which process, and whether to skip the question a restart may ask."""
    parser = argparse.ArgumentParser(
        prog=f"zettcode {action}",
        description=(
            f"{action.capitalize()} the session broker, the web gateway, the IM hub, "
            "or all active background services (all)."
        ),
    )
    parser.add_argument("target", nargs="?", choices=TARGETS, default="all", help="what to act on (default: all)")
    if action == "restart":
        parser.add_argument(
            "-y",
            "--yes",
            action="store_true",
            help="do not ask before stopping and starting again the background agents running on the broker",
        )
    return parser


def services_program(action: str, argv: list[str]) -> int:
    """Run ``action`` on the named process or on all services; the exit status is the first failure's, else 0."""
    args = build_parser(action).parse_args(argv)
    assume_yes = bool(getattr(args, "yes", False))
    steps = plan(action, args.target)
    status = 0
    for index, step in enumerate(steps):
        outcome = step(assume_yes)
        status = status or outcome
        if outcome and action == "start" and args.target == "all" and index == 0:
            # Both the gateway and the IM hub are clients of the broker (step 0): starting them on a broker that did
            # not start would only fail too, while a gateway failure must not prevent the IM hub from starting. A stop
            # carries on, so that one process that cannot be identified does not keep the rest up.
            break
    return status


def plan(action: str, target: str) -> list[Step]:
    """Return the steps, in order, that ``action`` on ``target`` takes; each is called with ``assume_yes``."""
    broker = {"start": _broker_start, "stop": _broker_stop, "restart": _broker_restart}[action]
    gateway = {"start": _gateway_start, "stop": _gateway_stop, "restart": _gateway_restart}[action]
    hub = {"start": _hub_start, "stop": _hub_stop, "restart": _hub_restart}[action]
    if target == "broker":
        return [broker]
    if target == "gateway":
        return [gateway]
    if target == "hub":
        return [hub]
    if action == "start":
        return [broker, gateway, _hub_start_if_needed]
    if action == "stop":
        return [gateway, _hub_stop_if_running, broker]
    return [_restart_all]


# -- the broker ---------------------------------------------------------------------------------------------------
def _broker_start(assume_yes: bool) -> int:
    return broker_cli.start(broker_dir())


def _broker_stop(assume_yes: bool) -> int:
    return broker_cli.stop(broker_dir())


def _broker_restart(assume_yes: bool) -> int:
    return broker_cli.restart(broker_dir(), DaemonCompanions(), assume_yes=assume_yes)


# -- the gateway --------------------------------------------------------------------------------------------------
def _recorded() -> Settings | None:
    """Return the settings the running gateway was started with, or ``None`` when no record says."""
    record = runfile.read(default_directory())
    return record.settings if record is not None else None


def _gateway_start(assume_yes: bool) -> int:
    return gateway_cli.start(gateway_cli.settings_from([], base=_recorded()))


def _gateway_stop(assume_yes: bool) -> int:
    return gateway_cli.stop(default_directory())


def _gateway_restart(assume_yes: bool) -> int:
    return gateway_cli.restart(gateway_cli.settings_from([], base=_recorded()))


# -- the IM hub ---------------------------------------------------------------------------------------------------
def _hub_running() -> bool:
    try:
        from zettcode.im.bindings import BindingsStore
        from zettcode.im.worker import Worker

        worker = Worker(BindingsStore().hub_dir)
        # Avoid calling is_held() when no lock file exists, because SingletonLock creates parent dirs & lock files.
        if not worker.lock.exists():
            return False
        return worker.running()
    except Exception:  # noqa: BLE001 - missing/unreadable IM state must not break broker/gateway services
        return False


def _hub_has_enabled_bindings() -> bool:
    try:
        from zettcode.im.bindings import BindingsStore

        store = BindingsStore()
        if not store.bindings_path.is_file():
            return False
        return any(binding.enabled for binding in store.list_all())
    except Exception:  # noqa: BLE001 - corrupt or unreadable bindings must not break broker/gateway services
        return False


def _hub_start(assume_yes: bool) -> int:
    from zettcode.im.cli import hub_program

    del assume_yes
    return hub_program(["start"])


def _hub_stop(assume_yes: bool) -> int:
    from zettcode.im.cli import hub_program

    del assume_yes
    return hub_program(["stop"])


def _hub_restart(assume_yes: bool) -> int:
    from zettcode.im.cli import hub_program

    del assume_yes
    return hub_program(["restart"])


def _hub_start_if_needed(assume_yes: bool) -> int:
    """Start the IM hub only when it is already running or has enabled IM bindings."""
    if not (_hub_running() or _hub_has_enabled_bindings()):
        return 0
    return _hub_start(assume_yes)


def _hub_stop_if_running(assume_yes: bool) -> int:
    """Stop the IM hub if it is currently running."""
    if not _hub_running():
        return 0
    return _hub_stop(assume_yes)


def _restart_all(assume_yes: bool) -> int:
    """Restart the broker, the gateway, and (when running or configured) the IM hub.

    The gateway's settings are read before it stops, because stopping removes the record they are kept in.
    """
    recorded = _recorded()
    settings = gateway_cli.settings_from([], base=recorded)
    hub_was_running = _hub_running()
    should_start_hub = hub_was_running or _hub_has_enabled_bindings()
    status = gateway_cli.stop(default_directory(), quiet=True)
    if status:
        return status
    if hub_was_running:
        hub_stop_status = _hub_stop(assume_yes)
        if hub_stop_status:
            # Do not leave a previously running gateway down if the IM hub refused to stop.
            if recorded is not None:
                gateway_cli.start(settings)
            return hub_stop_status
    status = _broker_restart(assume_yes)
    # The gateway (and IM hub when active/configured) comes back either way: a broker that was left as it was (the
    # person said no, or it would not stop) still has a page and IM channels worth serving, and leaving them down after
    # a refused restart would be a surprise.
    started = gateway_cli.start(settings)
    hub_started = _hub_start(assume_yes) if should_start_hub else 0
    return status or started or hub_started


__all__ = ["TARGETS", "build_parser", "plan", "services_program"]

"""``zettcode daemon``: the background agents this machine is running, and how they are started and stopped.

The command is a management surface only. Nothing is ever sent through it — a daemon is reached the way any other
session is, with ``send_message``, using its session id. What is here is the life around that:

    zettcode daemon list
    zettcode daemon tree [--all] [--json] [--current SESSION]
    zettcode daemon model [--harness HARNESS] [-w DIR] [--json]
    zettcode daemon spawn
    zettcode daemon update <session-id>
    zettcode daemon prompt <session-id> TEXT...
    zettcode daemon log <session-id>
    zettcode daemon stop <session-id> [--force]
    zettcode daemon kill <session-id> [--force]
    zettcode daemon delete <session-id>

A daemon runs at the shell level it was started with. A structured inbox choice does not change that level.

The handlers are thin on purpose: they build a :class:`~.state.Registry` or a :class:`~.process.Daemons` and
print what it answers. What to run, how to wait for it and what to do when it dies is in those classes, not here.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.sdk.harnesses import harness_ids
from zettcode.table import block, table

from . import COLLABORATION_MODES, PERMISSIONS, PLUGIN_ARGS_ENV, SPAWN_PERMISSIONS

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Sequence

    from zettcode.engine.plugins.cli import CliOption

    from .state import Record, State

__all__ = ["daemon_program"]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


def _compact_percent(text: str) -> float:
    """Read a percentage with an optional percent sign, as in `/config add`."""
    message = "compaction percentage must be greater than 0 and at most 100"
    try:
        value = float(text.strip().removesuffix("%"))
    except ValueError as error:
        raise argparse.ArgumentTypeError(message) from error
    if not 0 < value <= 100:
        raise argparse.ArgumentTypeError(message)
    return value


def _build_parser(
    *, with_plugins: bool = True
) -> tuple[argparse.ArgumentParser, tuple[tuple[str, CliOption, str], ...]]:
    """Return the parser for ``zettcode daemon`` and the plugin options added to ``spawn``."""
    parser = argparse.ArgumentParser(
        prog="zettcode daemon",
        description="Run and manage background agents: a session another session can message.",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    listing = commands.add_parser(
        "list",
        help="show every daemon on this machine, alive or dead",
        description="Show every daemon recorded under ~/.zettcode/daemon, whichever workspace it works in.",
    )
    listing.add_argument("--json", action="store_true", help="print the daemons as JSON, for a program to read")

    tree = commands.add_parser("tree", help="show sessions and daemons by their recorded parent across workspaces")
    tree.add_argument("--all", action="store_true", help="include all locally indexed history")
    tree.add_argument("--json", action="store_true", help="print flat preorder rows and broker status as JSON")
    tree.add_argument("--current", metavar="SESSION", help="mark this exact session ID as current if it is shown")

    models = commands.add_parser(
        "model",
        help="show the models a daemon can run on, and which one it would pick",
        description=(
            "Show the models ZettCode offers — the configuration's entries, then the models installed plugins "
            "provide — as `spawn --model` takes them: the first is what a ZettCode daemon runs on when no model "
            "is given. With --harness, show the models an installed external harness advertises instead; omitting "
            "--model then uses that harness's own default."
        ),
    )
    models.add_argument(
        "--harness",
        default="zettcode",
        metavar="HARNESS",
        help="the harness whose models to list (default: zettcode; installed external harnesses listed on error)",
    )
    models.add_argument(
        "-w",
        "--workspace",
        metavar="DIR",
        type=Path,
        default=Path.cwd(),
        help=(
            "workspace an external harness's model probe uses (default: the current directory); ZettCode's own "
            "models come from the user configuration and installed plugins"
        ),
    )
    models.add_argument("--json", action="store_true", help="print the models as JSON, for a program to read")

    spawn = commands.add_parser(
        "spawn",
        help="start a daemon and print its session id",
        description=(
            "Start a background agent in a workspace and print the session id other sessions message it by. "
            "Its shell level is the one given."
        ),
    )
    spawn.add_argument(
        "-w",
        "--workspace",
        metavar="DIR",
        type=Path,
        default=Path.cwd(),
        help="directory the daemon works in (default: the current directory)",
    )
    spawn.add_argument(
        "--harness",
        choices=harness_ids(),
        help="the session harness (default: zettcode, or the saved harness on resume)",
    )
    spawn.add_argument(
        "--model", metavar="NAME", default=None, help="the model to run on (default: the harness default)"
    )
    spawn.add_argument(
        "--effort",
        metavar="LEVEL",
        default=None,
        help="reasoning level (native: model midpoint; external: saved or vendor default)",
    )
    spawn.add_argument(
        "--compact",
        metavar="PERCENT",
        type=_compact_percent,
        help="compact at this percentage of the context window (default: the model's configured compact_percent)",
    )
    spawn.add_argument(
        "-n",
        "--name",
        metavar="LABEL",
        default=None,
        help="a label for this daemon, shown by `daemon list` (default: none)",
    )
    spawn.add_argument(
        "--permission",
        metavar="LEVEL",
        choices=SPAWN_PERMISSIONS,
        help=(
            "ZettCode shell level (deny, ask, safe or full; ask uses the live inbox, new sessions default to full), "
            "Claude Code mode (auto or deny; new sessions default to auto), Codex mode (workspace-write default on "
            "supported platforms, approving escalations for you before the live inbox, or read-only), or "
            "Antigravity CLI auto (the default for new sessions). Resumes keep the saved level."
        ),
    )
    spawn.add_argument(
        "--collaboration-mode",
        choices=COLLABORATION_MODES,
        help="Codex collaboration mode: default for new sessions, or plan for structured inbox questions. "
        "Resumes keep the saved mode.",
    )
    spawn.add_argument(
        "--title",
        metavar="TEXT",
        default=None,
        help="what to call its session (default: it names itself from its first answer)",
    )
    spawn.add_argument(
        "--system",
        metavar="TEXT",
        default=None,
        help=(
            "a system prompt that sets its role, added to the one every session runs with (default: none). "
            "It belongs to the daemon, not to the session: `resume` opens the conversation without it"
        ),
    )
    spawn.add_argument(
        "--resume",
        metavar="SESSION",
        default=None,
        help="continue a stored session instead of starting an empty one",
    )
    spawn.add_argument(
        "--parent-session-id",
        metavar="SESSION",
        help=(
            "attach to this live broker session by exact id, or `self` in a ZettCode shell; a resume keeps any "
            "saved parent"
        ),
    )
    spawn.add_argument("--json", action="store_true", help="print the new daemon as JSON, for a program to read")

    stop = commands.add_parser(
        "stop",
        help="stop daemons by session id, and keep them listed so they can be started again",
        description=(
            "Stop each daemon named. Its record stays, shown as dead, so the daemon is still listed and `spawn "
            "--resume ID` starts it again. A daemon in the middle of a turn is not stopped without --force."
        ),
    )
    stop.add_argument("session", metavar="SESSION", nargs="+", help="the session id `daemon list` shows")
    stop.add_argument("--force", action="store_true", help="stop it even in the middle of a turn")
    stop.add_argument("--json", action="store_true", help="print the outcome as JSON, for a program to read")

    kill = commands.add_parser(
        "kill",
        help="stop daemons by session id, and remove their records",
        description=(
            "Stop each daemon named and remove its record without deleting its conversation. "
            "A daemon in the middle of a turn is not stopped without --force."
        ),
    )
    kill.add_argument("session", metavar="SESSION", nargs="+", help="the session id `daemon list` shows")
    kill.add_argument("--force", action="store_true", help="stop it even in the middle of a turn")
    kill.add_argument("--json", action="store_true", help="print the outcome as JSON, for a program to read")

    delete = commands.add_parser(
        "delete",
        help="remove daemon records and their ZettCode conversations",
        description=(
            "Delete each daemon record and, for ZettCode daemons, its stored conversation. Claude Code transcripts "
            "are not deleted. A daemon that is running is refused: stop it first."
        ),
    )
    delete.add_argument("session", metavar="SESSION", nargs="+", help="the session id `daemon list` shows")
    delete.add_argument("--json", action="store_true", help="print the outcome as JSON, for a program to read")

    update = commands.add_parser(
        "update",
        help="change what is recorded about a daemon: its label, or its session's name",
        description=(
            "Change a daemon's label or title. A running ZettCode daemon applies `--title` without interrupting "
            "its turn; for an external harness, stop the daemon first. `--name` may be changed at any time."
        ),
    )
    update.add_argument("session", metavar="SESSION", help="the session id `daemon list` shows")
    update.add_argument(
        "--title",
        metavar="TEXT",
        default=None,
        help="the session's name, shown by `list` and by `zettcode resume`",
    )
    update.add_argument(
        "--name",
        metavar="LABEL",
        default=None,
        help="what the daemon is for, shown by `list` (an empty label clears it)",
    )
    update.add_argument(
        "--model",
        metavar="NAME",
        default=None,
        help=(
            "the model it runs from the next turn on (a running ZettCode daemon; the conversation is kept; "
            "external harnesses change model by stop and spawn --resume)"
        ),
    )
    update.add_argument(
        "--effort",
        metavar="LEVEL",
        default=None,
        help=(
            "the reasoning level it runs from the next turn on (a running ZettCode daemon; external harnesses "
            "change it, where supported, by stop and spawn --resume)"
        ),
    )
    update.add_argument(
        "--permission",
        metavar="LEVEL",
        choices=PERMISSIONS,
        default=None,
        help=(
            "its shell level: deny, ask, safe or full. The daemon is restarted on the same session to take it, so the "
            "conversation is kept and a turn in flight is not"
        ),
    )
    update.add_argument("--json", action="store_true", help="print the daemon as JSON, for a program to read")

    prompt = commands.add_parser(
        "prompt",
        help="send a prompt to a daemon through the session broker",
        description=(
            "Send a daemon a message through the session broker, as a program outside every session would. Its turn "
            "runs and the answer is stored in its session: `zettcode resume <id>` reads it, or `daemon log` shows "
            "what it did. The sender is named, not a session, so the daemon does not answer back."
        ),
    )
    prompt.add_argument("session", metavar="SESSION", help="the session id `daemon list` shows")
    prompt.add_argument("text", metavar="TEXT", nargs="+", help="what to ask it")
    prompt.add_argument("--json", action="store_true", help="print the receipt as JSON, for a program to read")

    log = commands.add_parser(
        "log",
        help="show what a daemon wrote about itself",
        description=(
            "Print the last lines a daemon wrote: the tools it ran, the turns that failed, the settings it took up. "
            "The conversation itself is not here — `zettcode resume <id>` reads that."
        ),
    )
    log.add_argument("session", metavar="SESSION", help="the session id `daemon list` shows")
    log.add_argument(
        "-n", "--lines", type=_positive, default=200, metavar="N", help="how many last lines (default 200)"
    )

    history = commands.add_parser(
        "history",
        help="show a daemon's conversation history (including compaction summaries for native sessions)",
        description=(
            "Print the stored conversation history of a daemon (native or external), including "
            "compaction summaries for native sessions and tool calls."
        ),
    )
    history.add_argument("session", metavar="SESSION", help="the session id `daemon list` shows")
    history.add_argument(
        "-n", "--limit", type=_positive, default=50, metavar="N", help="maximum items to print (default 50)"
    )
    history.add_argument("--json", action="store_true", help="print the history items as JSON")

    # Started by `spawn`, never by hand: it is the process a reader's shell would otherwise own.
    run = commands.add_parser(
        "run",
        help="the process `spawn` starts; not meant to be run by hand",
        description="Run one daemon in this process. `spawn` starts it detached, with the arguments below.",
    )
    run.add_argument("--token", required=True, help=argparse.SUPPRESS)
    run.add_argument("--expected-stopped-token", default=None, help=argparse.SUPPRESS)
    run.add_argument("--expected-permission-revision", default=None, help=argparse.SUPPRESS)
    run.add_argument("--workspace", required=True, type=Path, help=argparse.SUPPRESS)
    run.add_argument("--session", default=None, help=argparse.SUPPRESS)
    run.add_argument("--model", default=None, help=argparse.SUPPRESS)
    run.add_argument("--effort", default=None, help=argparse.SUPPRESS)
    run.add_argument("--compact", type=_compact_percent, help=argparse.SUPPRESS)
    run.add_argument("--name", default=None, help=argparse.SUPPRESS)
    run.add_argument("--title", default=None, help=argparse.SUPPRESS)
    run.add_argument("--harness", default="zettcode", choices=harness_ids(), help=argparse.SUPPRESS)
    run.add_argument("--permission", required=True, choices=SPAWN_PERMISSIONS, help=argparse.SUPPRESS)
    run.add_argument("--collaboration-mode", choices=COLLABORATION_MODES, default="default", help=argparse.SUPPRESS)
    run.add_argument("--system", default=None, help=argparse.SUPPRESS)
    run.add_argument("--parent-session-id", default=None, help=argparse.SUPPRESS)
    run.add_argument("--result-file", default=None, help=argparse.SUPPRESS)
    if not with_plugins:
        return parser, ()
    from zettcode.engine.plugins.cli import add_options, load_cached_options

    added = add_options(spawn, load_cached_options(wait=True))
    # Absence must remain distinguishable from a plugin's declared default on resume (including booleans).
    plugin_keys = {key for _, _, key in added}
    for action in spawn._actions:
        if action.dest in plugin_keys:
            action.default = argparse.SUPPRESS
    return parser, added


def daemon_program(argv: Sequence[str] | None = None) -> int:
    """Run ``zettcode daemon`` for these arguments and return the exit status."""
    words = list(argv) if argv is not None else list(sys.argv[1:])
    parser, plugin_added = _build_parser(with_plugins=words[:1] == ["spawn"])
    args = parser.parse_args(words)
    if args.command == "list":
        return _list(args.json)
    if args.command == "tree":
        return _tree(args.all, args.json, args.current)
    if args.command == "model":
        return _models(args.workspace, args.harness, args.json)
    if args.command == "spawn":
        plugin_values: dict[str, dict[str, object]] = {}
        saved_state = None
        fg_harness = None
        if args.resume:
            from .process import _find_foreground_external
            from .state import Registry

            registry = Registry()
            saved = registry.find(args.resume.strip())
            saved_state = saved.state if saved is not None else None
            if saved_state is not None and saved_state.plugin_arguments is not None:
                plugin_values = {origin: dict(table) for origin, table in saved_state.plugin_arguments.items()}
            elif saved_state is None:
                found = _find_foreground_external(registry, args.workspace.expanduser().resolve(), args.resume.strip())
                if found is not None:
                    fg_harness = found[1].harness
        harness = args.harness or (saved_state.harness if saved_state is not None else fg_harness or "zettcode")
        for origin, option, key in plugin_added:
            if hasattr(args, key):
                plugin_values.setdefault(origin, {})[option.dest] = getattr(args, key)
            elif harness == "zettcode" and not args.resume:
                plugin_values.setdefault(origin, {})[option.dest] = option.default
        return _spawn(args, harness, plugin_values if plugin_values or not args.resume else None)
    if args.command == "update":
        return _update(args)
    if args.command == "prompt":
        return _prompt(args)
    if args.command == "log":
        return _log(args.session, args.lines)
    if args.command == "history":
        return _history(args.session, args.limit, args.json)
    if args.command == "kill":
        return _kill(args.session, args.json, force=args.force, keep=False)
    if args.command == "stop":
        return _kill(args.session, args.json, force=args.force, keep=True)
    if args.command == "delete":
        return _delete(args.session, args.json)
    return _run(args)


def _list(as_json: bool) -> int:
    """Print every daemon recorded, with what it is doing and whether its process is still there."""
    from .state import Registry

    found = sorted(Registry().all(), key=lambda record: record.state.started_at if record.state else 0.0, reverse=True)
    if as_json:
        print(json.dumps([_record_json(record) for record in found], indent=2))
        return EXIT_OK
    if not found:
        print("No daemons. Start one with: zettcode daemon spawn")
        return EXIT_OK
    for index, record in enumerate(found):
        if index:
            print()
        for line in _entry(record):
            print(line)
    if any(record.dead for record in found):
        print("\nA dead record is one whose process is gone; `zettcode daemon kill <id>` removes it.")
    return EXIT_OK


def _tree(include_history: bool, as_json: bool, current_id: str | None) -> int:
    """Print the shared projection without opening or joining a broker session."""
    from dataclasses import asdict

    from zettcode.broker.text import clean_title
    from zettcode.sdk.session_tree import read_session_tree
    from zettcode.table import pad

    tree = read_session_tree(current_id=current_id)
    rows = tree.all if include_history else tree.active
    if as_json:
        entries = [asdict(row) for row in rows]
        for entry in entries:
            del entry["session"]["telemetry"]  # Display metadata is not part of the existing JSON format.
            entry["session"].pop("updated_at", None)
        print(json.dumps({"broker_error": tree.broker_error, "rows": entries}, indent=2))
        return EXIT_OK
    if tree.broker_error:
        print(f"{tree.broker_error}; showing local records only.", file=sys.stderr)
    if not rows:
        print("No indexed sessions or daemons." if include_history else "No active sessions or daemons.")
    for row in rows:
        session = row.session
        label = clean_title(session.title or session.name, 200)
        state = (session.status or "active") if session.active else "offline"
        annotations = ", ".join(part for part in (state, session.kind, row.issue) if part)
        indent = "  " * min(row.depth, 12)
        if row.depth > 12:
            indent += f"[{row.depth}] "
        marker = "* " if row.current else "  "
        branch = "└─ " if row.depth else ""
        workspace = clean_title(session.workspace, 300)
        print(
            f"{marker}{indent}{branch}{session.session_id} [{pad(clean_title(annotations, 100), 0)}]"
            f"{' ' + pad(label, 0) if label else ''}{' — ' + pad(workspace, 0) if workspace else ''}"
        )
    return EXIT_OK


def _entry(record: Record) -> list[str]:
    """Return one daemon as ``list`` prints it: its id and state first, then one field per line."""
    state = record.state
    head = f"{record.session_id}  {record.status}  {_age(record.seconds())}"
    if state is None:
        return [head, *block([("name", "-"), ("workspace", "not recorded")])]
    fields = [
        ("name", state.name or "-"),
        ("title", state.title or "-"),
        ("workspace", _short_path(state.workspace)),
        ("harness", state.harness),
        ("model", f"{state.model or '?'}" + (f" · effort {state.effort}" if state.effort else "")),
        ("context", _context_cell(state)),
        ("input", _tokens_cell(state.input_tokens)),
        ("output", _tokens_cell(state.output_tokens)),
        ("shell", state.permission or "?"),
    ]
    if state.harness != "zettcode":
        fields.append(("collaboration", state.collaboration_mode))
    if state.parent_session_id is not None:
        fields.append(("parent", state.parent_session_id))
    if state.system_prompt:
        fields.append(("role", _role_cell(state.system_prompt)))
    if state.requested_model is not None or state.requested_effort is not None:
        wanted = state.requested_model or state.model or "?"
        level = f" · effort {state.requested_effort}" if state.requested_effort is not None else ""
        fields.append(("next", f"{wanted}{level}"))
    if state.requested_error is not None:
        fields.append(("error", state.requested_error))
    if state.broker is False and not record.dead:
        fields.append(("broker", "offline: not reachable, and it keeps trying"))
    return [head, *block(fields)]


def _tokens_cell(count: int | None) -> str:
    """Return a token count in the short form a line has room for; ``None`` is a daemon that has counted none."""
    if count is None:
        return "-"
    if count < 1_000:
        return str(count)
    # The thresholds are where rounding would carry into the next unit: 999_950 tokens is 1M, not 1000k.
    if count < 999_950:
        return _short(count / 1_000, "k")
    if count < 999_950_000:
        return _short(count / 1_000_000, "M")
    return _short(count / 1_000_000_000, "G")


def _short(value: float, unit: str) -> str:
    """Return one decimal of ``value`` with ``unit``, dropping a ``.0`` that says nothing."""
    return f"{value:.1f}{unit}".replace(f".0{unit}", unit)


def _context_cell(state: State) -> str:
    """Return how full the context was, of what window and as a share of it, when the daemon recorded both."""
    if state.context_tokens is None:
        return "-"
    if not state.context_window or state.context_tokens >= state.context_window:
        # At or past the window this is not a share of it: the shell refuses such a figure for the same reason.
        return _tokens_cell(state.context_tokens)
    share = round(100 * state.context_tokens / state.context_window)
    return f"{_tokens_cell(state.context_tokens)} of {_tokens_cell(state.context_window)} · {share}%"


def _record_json(record: Record) -> dict[str, object]:
    """Return one daemon as plain data."""
    state = record.state
    return {
        "session": record.session_id,
        "name": state.name if state is not None else None,
        "workspace": state.workspace if state is not None else None,
        "harness": state.harness if state is not None else None,
        "model": state.model if state is not None else None,
        "effort": state.effort if state is not None else None,
        "permission": state.permission if state is not None else None,
        "collaboration_mode": state.collaboration_mode if state is not None else None,
        "system_prompt": state.system_prompt if state is not None else None,
        "parent_session_id": state.parent_session_id if state is not None else None,
        "status": record.status,
        "pid": state.pid if state is not None else None,
        "seconds": round(record.seconds(), 1),
        "title": state.title if state is not None else None,
        "requested_model": state.requested_model if state is not None else None,
        "requested_effort": state.requested_effort if state is not None else None,
        "requested_error": state.requested_error if state is not None else None,
        "broker": state.broker if state is not None else None,
        "input_tokens": state.input_tokens if state is not None else None,
        "output_tokens": state.output_tokens if state is not None else None,
        "context_tokens": state.context_tokens if state is not None else None,
        "context_window": state.context_window if state is not None else None,
        "folder": str(record.folder),
    }


def _spawn(args: argparse.Namespace, harness: str, plugin_arguments: dict[str, dict[str, object]] | None) -> int:
    """Start one daemon, wait until it can be messaged, and print what to do with it."""
    from zettcode.sdk.daemons import default_effort

    from .process import Daemons, SpawnFailed

    try:
        record = Daemons().start(
            args.workspace,
            model=args.model,
            # Nobody named a level: the middle of what this model takes, so the daemon reasons as much as the
            # provider is willing to by default instead of the model's own (often the cheapest) setting.
            effort=(args.effort or default_effort(args.model, workspace=args.workspace) or None)
            if harness == "zettcode"
            else args.effort,
            resume=args.resume,
            harness=args.harness,
            name=args.name,
            title=args.title,
            permission=args.permission,
            collaboration_mode=args.collaboration_mode,
            system_prompt=args.system,
            plugin_arguments=plugin_arguments,
            plugin_state=_plugin_state(),
            parent_session_id=args.parent_session_id,
            compact_percent=args.compact,
        )
    except SpawnFailed as error:
        sys.stderr.write(f"zettcode daemon: could not start: {error}\n")
        if error.log is not None:
            sys.stderr.write(f"the daemon's first words are in {error.log}\n")
        return EXIT_FAILED
    state = record.state
    if args.json:
        print(json.dumps(_record_json(record), indent=2))
        return EXIT_OK
    print(f"session  {record.session_id}")
    if state is not None:
        print(f"harness  {state.harness}")
        if state.parent_session_id is not None:
            print(f"parent   {state.parent_session_id}")
        if state.name:
            print(f"name     {state.name}")
        if state.title:
            print(f"title    {state.title}")
        print(f"workspace {state.workspace}")
        print(f"model    {state.model or '?'}" + (f" · effort {state.effort}" if state.effort else ""))
        if args.compact is not None:
            print(f"compact  {str(args.compact).removesuffix('.0')}%")
        print(f"shell    {state.permission or '?'}")
        if state.harness != "zettcode":
            print(f"collaboration {state.collaboration_mode}")
        if state.system_prompt:
            print(f"role     {_role_cell(state.system_prompt)}")
    print()
    print(f'send_message(to="{record.session_id}", message="...")')
    return EXIT_OK


def _models(workspace: Path, harness: str, as_json: bool) -> int:
    """Print the models `spawn --model` can name for `harness`, marking the default where there is one.

    ZettCode's own models are read without building a client or touching a session: the names are the ones
    `spawn --model` matches, including models installed plugins provide. An external harness's catalog is
    discovered for ``workspace`` without opening a conversation.
    """
    if harness != "zettcode":
        return _external_models(workspace, harness, as_json)
    from zettcode.paths import config_path
    from zettcode.sdk.models import available_models

    failures: list[str] = []
    try:
        found = available_models(workspace, failures=failures)
    except ValueError as error:
        sys.stderr.write(f"zettcode daemon: {error}\n")
        return EXIT_FAILED
    for failure in failures:
        sys.stderr.write(f"zettcode daemon: plugin: {failure}\n")
    if not found:
        sys.stderr.write(
            f"zettcode daemon: no models configured in {config_path()}; add one with /config, or in that file\n"
        )
        return EXIT_FAILED
    if as_json:
        print(
            json.dumps(
                [
                    {
                        "name": model.name,
                        "model": model.model,
                        "default": index == 0,
                        "context_window": model.context_window,
                        "multimodal": model.multimodal,
                        "api": model.api,
                        "efforts": list(model.efforts),
                        "provider": model.provider,
                        "token_env": model.token_env,
                    }
                    for index, model in enumerate(found)
                ],
                indent=2,
            )
        )
        return EXIT_OK
    rows: list[tuple[str, ...]] = [("NAME", "MODEL", "SOURCE", "API", "IMAGES", "CONTEXT", "EFFORTS")]
    for index, model in enumerate(found):
        source = "file" if model.provider is None else f"plugin {model.provider}"
        if model.token_env is not None:
            source += f" · needs ${model.token_env}"
        rows.append(
            (
                model.name + (" (default)" if index == 0 else ""),
                model.model,
                source,
                model.api,
                "yes" if model.multimodal else "no",
                f"{model.context_window:,}",
                ", ".join(model.efforts),
            )
        )
    for line in table(rows):
        print(line)
    print("\nPick one with: zettcode daemon spawn --model <name>")
    return EXIT_OK


def _external_models(workspace: Path, harness: str, as_json: bool) -> int:
    """Print the models an installed external harness advertises for ``workspace``."""
    import asyncio

    from zettcode.sdk.harnesses import external_backends

    backends = external_backends()
    backend = backends.get(harness)
    if backend is None:
        available = ", ".join(("zettcode", *backends)) or "zettcode"
        sys.stderr.write(f"zettcode daemon: no harness called {harness!r}; installed: {available}\n")
        return EXIT_FAILED
    resolved = workspace.expanduser().resolve()
    if not resolved.is_dir():
        sys.stderr.write(f"zettcode daemon: {resolved} is not a directory, so {backend.title} has nowhere to look\n")
        return EXIT_FAILED
    try:
        found, fallback = asyncio.run(backend.discover_models(resolved))
    except Exception as error:  # noqa: BLE001 - a broken adapter must not take the command down
        sys.stderr.write(f"zettcode daemon: could not read {backend.title}'s model catalog: {error}\n")
        return EXIT_FAILED
    if not found:
        reason = "the live catalog could not be read" if fallback else "it advertises no models"
        sys.stderr.write(
            f"zettcode daemon: {backend.title} lists no models for {resolved}: {reason}; pass --model a model ID it "
            "accepts, or check that its CLI is installed and signed in\n"
        )
        return EXIT_FAILED
    if fallback:
        sys.stderr.write(
            f"zettcode daemon: live model discovery for {backend.title} failed; showing its static catalog\n"
        )
    if as_json:
        print(
            json.dumps(
                {
                    "harness": backend.descriptor.id,
                    "title": backend.title,
                    "fallback": fallback,
                    "models": [{"id": model.id, "label": model.label} for model in found],
                },
                indent=2,
            )
        )
        return EXIT_OK
    rows: list[tuple[str, ...]] = [("ID", "LABEL")]
    rows.extend((model.id, model.label) for model in found)
    for line in table(rows):
        print(line)
    print(f"\nPick one with: zettcode daemon spawn --harness {backend.descriptor.id} --model <id>")
    print(f"Or omit --model to use {backend.title}'s default")
    return EXIT_OK


def _kill(sessions: Sequence[str], as_json: bool, *, force: bool = False, keep: bool = False) -> int:
    """Stop each daemon named (and remove its record unless ``keep``); report one line per session."""
    from .process import Daemons, StillWorking, UpdateFailed
    from .state import Registry

    registry = Registry()
    daemons = Daemons(registry)
    outcomes: list[dict[str, str]] = []
    failed = False
    for session in sessions:
        record = registry.find(session)
        if record is None:
            failed = True
            outcomes.append({"session": session, "result": "no daemon with that session"})
            continue
        try:
            outcomes.append({"session": session, "result": daemons.stop(record, force=force, keep=keep)})
        except (StillWorking, UpdateFailed) as error:
            failed = True
            outcomes.append({"session": session, "result": f"not stopped: {error}"})
    return _report(outcomes, as_json, failed)


def _delete(sessions: Sequence[str], as_json: bool) -> int:
    """Delete each daemon named, record and conversation; report one line per session."""
    from .process import Daemons, StillRunning, UpdateFailed
    from .state import Registry

    registry = Registry()
    daemons = Daemons(registry)
    outcomes: list[dict[str, str]] = []
    failed = False
    for session in sessions:
        record = registry.find(session)
        if record is None:
            failed = True
            outcomes.append({"session": session, "result": "no daemon with that session"})
            continue
        try:
            outcomes.append({"session": session, "result": daemons.delete(record)})
        except (StillRunning, UpdateFailed) as error:
            failed = True
            outcomes.append({"session": session, "result": f"not deleted: {error}"})
    return _report(outcomes, as_json, failed)


def _report(outcomes: list[dict[str, str]], as_json: bool, failed: bool) -> int:
    """Print one outcome per session, as JSON or as lines, and return the exit status."""
    if as_json:
        print(json.dumps(outcomes, indent=2))
    else:
        for outcome in outcomes:
            print(f"{outcome['session']}  {outcome['result']}")
    return EXIT_FAILED if failed else EXIT_OK


def _update(args: argparse.Namespace) -> int:
    """Change a daemon's label, its session's name, or what it runs on, and print what is recorded now."""
    from .process import Daemons, UpdateFailed
    from .state import Registry

    if (
        args.title is None
        and args.name is None
        and args.model is None
        and args.effort is None
        and args.permission is None
    ):
        sys.stderr.write("nothing to change: give --title, --name, --model, --effort or --permission\n")
        return EXIT_USAGE
    registry = Registry()
    record = registry.find(args.session)
    if record is None:
        sys.stderr.write(f"no daemon with that session: {args.session}\n")
        return EXIT_FAILED
    try:
        updated = Daemons(registry).update(
            record,
            title=args.title,
            name=args.name,
            model=args.model,
            effort=args.effort,
            permission=args.permission,
        )
    except UpdateFailed as error:
        sys.stderr.write(f"zettcode daemon: {error}\n")
        return EXIT_FAILED
    if args.json:
        print(json.dumps(_record_json(updated), indent=2))
        return EXIT_OK
    state = updated.state
    print(f"session  {updated.session_id}")
    if state is not None:
        print(f"harness  {state.harness}")
        if state.parent_session_id is not None:
            print(f"parent   {state.parent_session_id}")
        print(f"name     {state.name or '-'}")
        print(f"title    {state.title or '-'}")
        print(f"model    {state.model or '?'}" + (f" · effort {state.effort}" if state.effort else ""))
        print(f"shell    {state.permission or '?'}")
        if state.harness != "zettcode":
            print(f"collaboration {state.collaboration_mode}")
        if state.system_prompt:
            print(f"role     {_role_cell(state.system_prompt)}")
        if state.requested_model is not None or state.requested_effort is not None:
            wanted = state.requested_model or state.model or "?"
            level = f" · effort {state.requested_effort}" if state.requested_effort is not None else ""
            print(f"next     {wanted}{level}")
        if state.requested_error is not None:
            print(f"error    {state.requested_error}")
        if state.broker is False and not updated.dead:
            print("broker   offline: not reachable, and it keeps trying")
    return EXIT_OK


def _prompt(args: argparse.Namespace) -> int:
    """Send a daemon a prompt through the session broker, and say what the broker did with it."""
    import httpx

    from zettcode.broker.files import broker_dir, read_note
    from zettcode.broker.protocol import PROTOCOL_VERSION, Refused

    from .state import Registry

    record = Registry().find(args.session)
    if record is None:
        sys.stderr.write(f"no daemon with that session: {args.session}\n")
        return EXIT_FAILED
    note = read_note(broker_dir())
    if note is None:
        sys.stderr.write("no session broker is running, so a daemon cannot be reached\n")
        return EXIT_FAILED
    if note.version != PROTOCOL_VERSION:
        sys.stderr.write(f"the session broker speaks protocol {note.version}, not {PROTOCOL_VERSION}; restart it\n")
        return EXIT_FAILED
    text = " ".join(args.text).strip()
    if not text:
        sys.stderr.write("a prompt needs some text\n")
        return EXIT_USAGE
    body = {
        "to": record.session_id,
        "text": text,
        "via": "external",
        "from": {"name": "zettcode daemon prompt"},
    }
    try:
        response = httpx.post(
            f"http://127.0.0.1:{note.port}/messages",
            json=body,
            headers={"Authorization": f"Bearer {note.token}"},
            # The broker waits for the recipient's ack (ten seconds by default) and only then answers; a timeout
            # as short as that would turn "it may still be delivered" into "the broker is unreachable".
            timeout=15.0,
            trust_env=False,
        )
    except httpx.HTTPError as error:
        sys.stderr.write(f"zettcode daemon: the broker could not be reached: {error}\n")
        return EXIT_FAILED
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if response.status_code != 200 or not isinstance(answer, dict):
        refused = Refused.from_wire(answer.get("error") if isinstance(answer, dict) else None)
        sys.stderr.write(f"zettcode daemon: {refused}\n")
        return EXIT_FAILED
    disposition = answer.get("disposition")
    disposition = disposition if isinstance(disposition, str) and disposition else "sent"
    if args.json:
        print(json.dumps({"session": record.session_id, "disposition": disposition}, indent=2))
    else:
        print(f"{record.session_id}  {disposition}")
    return EXIT_OK


def _log(session: str, lines: int) -> int:
    """Print the last lines a daemon wrote about itself."""
    from zettcode.sdk.daemons import daemon_log
    from zettcode.sdk.errors import SessionNotFoundError

    try:
        text = daemon_log(session, lines=lines)
    except SessionNotFoundError:
        sys.stderr.write(f"no daemon with that session: {session}\n")
        return EXIT_FAILED
    print(text or "(nothing logged)")
    return EXIT_OK


def _history(session: str, limit: int, as_json: bool) -> int:
    """Print a daemon's stored conversation history, including native compaction checkpoints."""
    import asyncio

    from zettcode.sdk.daemons import daemon_history_page
    from zettcode.sdk.errors import SessionNotFoundError
    from zettcode.sdk.session import messages_of, open_session_store, store_root_for
    from zettcode.wire import HARNESS_ZETTCODE

    from .state import Registry

    record = Registry().find(session)
    if record is None or record.state is None:
        sys.stderr.write(f"no daemon with that session: {session}\n")
        return EXIT_FAILED
    state = record.state
    effective_limit = max(1, limit)
    if state.harness == HARNESS_ZETTCODE:
        store_root = None
        try:
            store_root = store_root_for(Path(state.workspace))
        except Exception:  # noqa: BLE001 - fall back to default store root when config is unreadable
            store_root = None
        store = open_session_store(store_root, workspace=state.workspace)
        try:
            stored = store.read(record.session_id)
        except (OSError, ValueError) as error:
            sys.stderr.write(f"zettcode daemon: cannot read history: {error}\n")
            return EXIT_FAILED
        if stored.header is None:
            print("(no history)")
            return EXIT_OK
        messages = messages_of(stored, full=True)[-effective_limit:]
        if as_json:
            print(
                json.dumps(
                    [
                        {
                            "role": "compaction" if msg.role == "summary" else msg.role,
                            "text": msg.text,
                            "tool_calls": [call.name for call in msg.tool_calls],
                        }
                        for msg in messages
                    ],
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return EXIT_OK
        for msg in messages:
            if msg.role == "summary":
                print(f"[compaction]\n{msg.text}\n")
            elif msg.role == "user":
                print(f"[user] {msg.text}")
            elif msg.role == "assistant":
                if msg.text:
                    print(f"[assistant] {msg.text}")
                for call in msg.tool_calls:
                    print(f"[tool_call] {call.name}")
            elif msg.role == "tool":
                status = "ok" if msg.ok else "error"
                preview = msg.text.splitlines()[0] if msg.text else ""
                print(f"[tool:{status}] {preview}")
        return EXIT_OK

    from zettcode.sdk.external_history import HistoryEvent

    async def _collect_external() -> tuple[list[HistoryEvent], bool]:
        max_cap = min(effective_limit, 1000)
        collected: list[HistoryEvent] = []
        cursor: int | None = None
        has_more = False
        while len(collected) < max_cap:
            batch = min(200, max_cap - len(collected))
            page = await daemon_history_page(
                state.workspace, record.session_id, state.harness, before=cursor, limit=batch
            )
            if not page.events:
                break
            collected = [*page.events, *collected]
            cursor = page.older
            has_more = cursor is not None
            if cursor is None:
                break
        return collected[-max_cap:], has_more

    try:
        events, truncated = asyncio.run(_collect_external())
    except SessionNotFoundError as error:
        sys.stderr.write(f"zettcode daemon: {error}\n")
        return EXIT_FAILED
    if as_json:
        print(
            json.dumps(
                [{"turn": ev.turn, "kind": ev.kind, "payload": ev.payload} for ev in events],
                indent=2,
                ensure_ascii=False,
            )
        )
        return EXIT_OK
    if truncated:
        print(f"(showing newest {len(events)} external journal events; older events exist)")
    for ev in events:
        if ev.kind == "compaction":
            print(f"[compaction]\n{ev.payload.get('text', '')}\n")
        elif ev.kind in ("user", "assistant", "reasoning"):
            print(f"[{ev.kind}] {ev.payload.get('text', '')}")
        elif ev.kind == "tool_call":
            print(f"[tool_call] {ev.payload.get('name', '')}")
        elif ev.kind == "tool_result":
            first_lines = str(ev.payload.get("text") or "").splitlines()[:1]
            print(f"[tool_result] {first_lines[0] if first_lines else ''}")
        elif ev.kind == "tool":
            name = ev.payload.get("name", "")
            summary = str(ev.payload.get("summary") or ev.payload.get("text") or "").splitlines()[:1]
            print(f"[tool] {name}{(' · ' + summary[0]) if summary else ''}")
        elif ev.kind == "plan":
            raw_items = ev.payload.get("items")
            if not isinstance(raw_items, (list, tuple)):
                raw_items = ev.payload.get("steps")
            step_count = len(raw_items) if isinstance(raw_items, (list, tuple)) else 0
            print(f"[plan] {step_count} steps")
        elif ev.kind == "end":
            if ev.payload.get("interrupted"):
                turn_status = "interrupted"
            elif ev.payload.get("error"):
                turn_status = f"failed: {ev.payload.get('error')}"
            else:
                turn_status = str(ev.payload.get("status") or "completed")
            print(f"[turn:{turn_status}]")
        else:
            print(f"[{ev.kind}] {ev.payload.get('text', '')}")
    return EXIT_OK


def _run(args: argparse.Namespace) -> int:
    """Run the daemon process itself; this is what ``spawn`` starts."""
    import asyncio
    import os

    from zettcode.engine.plugins.environment import SESSION_ENV

    from .run import Options, serve

    # A daemon is a new session boundary. A marker inherited from a manual `run` is not this process's, and its
    # own shells will supply its own; a vendor CLI or MCP child must not attach a grandchild to the caller.
    os.environ.pop(SESSION_ENV, None)

    options = Options(
        workspace=args.workspace,
        token=args.token,
        session=args.session,
        model=args.model,
        effort=args.effort,
        name=args.name,
        title=args.title,
        permission=args.permission,
        collaboration_mode=args.collaboration_mode,
        harness=args.harness,
        system_prompt=args.system,
        plugin_arguments=_plugin_arguments(),
        plugin_state=_plugin_state(),
        parent_session_id=args.parent_session_id,
        compact_percent=args.compact,
        expected_stopped_token=args.expected_stopped_token,
        expected_permission_revision=args.expected_permission_revision,
        result_file=args.result_file,
    )
    try:
        return asyncio.run(serve(options))
    except KeyboardInterrupt:
        return EXIT_OK


def _plugin_state() -> dict[str, dict[str, object]]:
    """Consume the strict inherited-state handoff, never treating malformed state as no backend."""
    import os

    from zettcode.engine.plugins.children import decode_child_state

    from . import CHILD_STATE_ENV

    raw = os.environ.pop(CHILD_STATE_ENV, None)
    return {} if raw is None else decode_child_state(raw)


def _plugin_arguments() -> dict[str, dict[str, object]]:
    """Read and remove the spawn handoff before the daemon starts anything of its own."""
    import os

    from zettcode.engine.plugins.children import decode_child_state

    raw = os.environ.pop(PLUGIN_ARGS_ENV, None)
    return {} if raw is None else decode_child_state(raw)


def _positive(text: str) -> int:
    """Parse a count of lines for ``daemon log``: one at least, refused rather than quietly changed."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("at least one line")
    return value


def _age(seconds: float) -> str:
    """Say how long a daemon has been running, in the short form a table has room for."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


#: How much of a role a line shows: enough to say what the daemon is for, not the paragraph that tells it how.
ROLE_WIDTH = 72


def _role_cell(text: str) -> str:
    """Return a role as one short line: its whitespace collapsed, and a long one cut with a mark."""
    line = " ".join(text.split())
    return line if len(line) <= ROLE_WIDTH else line[: ROLE_WIDTH - 1] + "…"


def _short_path(path: str) -> str:
    """Shorten an absolute path for a table cell: ``~`` for the home directory."""
    try:
        home = str(Path.home())
    except RuntimeError:  # pragma: no cover - no home directory
        return path
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~/" + path[len(home) + 1 :]
    return path


if __name__ == "__main__":
    raise SystemExit(daemon_program())

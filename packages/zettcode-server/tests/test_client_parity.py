"""The Python SDK and the TypeScript client are one interface in two languages, and this keeps them that way.

The rule is in ``docs/internal/clients.md``: the TypeScript name of an operation is the Python name in camelCase, in
the same group (``client.sessions``, ``client.session``). A public method that exists on one side only has to be
listed below with the reason, so a new method cannot drift in unnoticed: it either matches or someone says why not.

The TypeScript side is read from the source, not run, so this needs no Node.
"""

from __future__ import annotations

import inspect
import pathlib
import re

import pytest

from zettcode.sdk import client as sdk_client
from zettcode.sdk import errors as sdk_errors
from zettcode.sdk import events as sdk_events
from zettcode.sdk import harness_library as sdk_harness_library
from zettcode.sdk import session as sdk_session
from zettcode.sdk import types as sdk_types
from zettcode.server.app import FAILURES

ROOT = pathlib.Path(__file__).resolve().parents[3]
TS = ROOT / "clients/typescript/src"

#: Python public members with no TypeScript twin, and why.
PYTHON_ONLY: dict[str, dict[str, str]] = {
    "Client": {
        "aclose": "the process, not the API: a server client holds no resources",
        "closed": "the process, not the API",
        "warm": "pre-warms in-process engine imports and model adapters inside a long-lived host or server process",
        "busy": "a run in this process; the TypeScript client reads the server's run state with `runState()`",
        "report_work": "a daemon driver's enclosing turn in this process, not an HTTP client's state to set",
        "measured_context_tokens": "used by native broker descriptions and daemon records in this process",
        "last_cache_hit_rate": "a legacy per-call observation on native broker descriptions and daemon records, not an HTTP field",
        "session_cache": "legacy lifetime cache accounting for native clients, not an HTTP field",
        "branch_cache": "status-line cache counters for the native Hub, not an HTTP field",
        "config": "the server's configuration; `settings()` and `plugins()` report what a client may see",
        "workspace": "the server serves one workspace; `health()` names it",
        "watch_traffic": "the broker's whole-machine view is for the gateway page, which has its own server",
        "traffic_older": "the broker's whole-machine view is for the gateway page, which has its own server",
        "traffic_graph": "the broker's whole-machine view is for the gateway page, which has its own server",
        "traffic_timeline": "the broker's whole-machine view is for the gateway page, which has its own server",
        "send_group": "group chats are written to from the gateway page, which has its own server",
        "join_group": "group chats are written to from the gateway page, which has its own server",
        "effort": "read with `settings()`, which returns all four of these at once",
        "efforts": "read with `settings()`",
        "harness": "read with `settings()`",
        "model": "read with `settings()`",
        "active_model": "`models()` marks the active entry and says `current: null` when the server has none",
        "permission": "read with `settings()`",
        "permissions": "read with `settings()`",
        "self_compaction_choice": "`selfCompaction()` returns the choice and the effect together",
        "use_compact_percent": "`updateSettings({ compact_percent })`",
        "config_file": "a path on the server's disk",
        "model_entries": "the keys the file writes include what an editor of the file needs; the server sends models "
        "without their token or address, which is what `models()` returns",
        "self_compaction_default": "the server's configuration file is not an HTTP client's to read or write",
        "use_self_compaction_default": "the same: it writes the server's configuration file",
        "join_sessions": "a callback cannot cross HTTP: `messages()` lists what waits and `relay(id)` answers one",
        "deliver": "a message from outside is `POST /messages` here, which the server delivers through the same inbox",
        "inbox": "the queue a front end starts turns from; a server client cannot start a turn in this process",
        "run": "`prompt(...).result` is the same thing, a promise",
        "stream": "an alias of `prompt` in Python",
        "reachable": "the broker is the gateway's concern (`zettcode.gateway`), not the server's: it is a Python process's own line to other sessions",
        "handle": "the same: the name a Python process is registered under",
        "peers": "the same: who else is registered with the broker",
        "watch_peers": "a callback cannot cross HTTP",
        "send_limits": "what the broker accepts; the server exposes `send` and its errors",
        "watch": "another session's turns come over the broker, which only a Python process joins",
        "unwatch": "the same: see `watch`",
        "watch_streams": "the same: see `watch`",
        "send_back": "the answer of a direct turn goes back over the broker, which only a Python process joins",
        "spawn_daemon": "detached processes and active plugin inheritance are the gateway's concern, not this HTTP API",
        "service": "in-process plugin services; the server exposes its own resources over HTTP",
        "find": "in-process plugin services; the server exposes its own resources over HTTP",
        "services": "in-process plugin services; the server exposes its own resources over HTTP",
        "bot_roles": "in-process plugin role templates; `GET /bot-roles` lists them over HTTP, and no TypeScript method calls it yet",
    },
    "Session": {
        "id": "read with `session.info()`, a property cannot be asynchronous",
        "title": "read with `session.info()`",
        "usage": "read with `session.info()`",
        "locked": "read with `session.info()`",
        "mode": "read with `session.info()`",
        "bot_id": "read with `session.info()`",
        "set_mode": "HTTP clients pass mode on `POST /sessions`; `POST /sessions/{session_id}/mode` changes an existing session, and no TypeScript method calls it yet",
        "retake": "the server process holds the lock; a program over HTTP never has one to take back",
        "tasks": "the plan is shown by the terminal's panel; no HTTP client has asked for it yet",
        "side_stream": "the terminal's ephemeral /btw lane; HTTP ask still uses the ordinary run slot",
        "tree": "raw branch choices for the terminal's rewind command; not exposed by this HTTP API yet",
        "nodes_page": "lazy raw-node previews are currently a terminal/SDK capability; no HTTP endpoint yet",
        "node": "original raw-node confirmation is currently a terminal/SDK capability; no HTTP endpoint yet",
        "rewind": "same-session tree selection is currently a terminal/SDK capability; no HTTP endpoint yet",
        "path": "a path on the server's disk",
        "current": "the server has one current session, so it always is",
        "relay": "`client.relay(id)`, which takes the id of a message `messages()` listed",
        "run": "`prompt(...).result` is the same thing, a promise",
        "resume_stream": "`resume` already returns the run that streams",
        "stream": "an alias of `prompt` in Python",
    },
    "Sessions": {
        "context_of": "the server reads a stored session's context report in process without opening a slot; over HTTP "
        "`GET /sessions/current/context` returns the same report, and no TypeScript method calls it yet",
        "history_of": "the web gateway reads sessions of other workspaces in process; the server has one workspace",
        "read_history": "the terminal Hub reads local history across workspaces and harnesses in process",
        "stamp": "the same: a stat of a stored session's file, for a front end that polls",
        "open_elsewhere": "the same: a probe of a stored session's lock file, which only a process on this machine can take",
        "read": "returns the engine's parsed records for a front end that draws the conversation itself; over HTTP "
        "that is `session.history({ full: true })`",
        "read_blocking": "the same, for a thread of the caller's own",
        "install": "switching a conversation in place is `open(id)` over HTTP; the two halves exist so a terminal can "
        "prepare rows between them",
        "saved_branch_cache": "the native Hub recovers selected-branch cache counters in process, including local daemon rows",
        "saved_usage": "the native Hub fills a daemon row from saved session metadata in process; the server serves one "
        "workspace and reads no other project's index",
    },
    "HarnessLibrary": {},
}

#: TypeScript public members with no Python twin, and why.
TYPESCRIPT_ONLY: dict[str, dict[str, str]] = {
    "ZettCodeClient": {
        "baseUrl": "where the server is",
        "health": "the server's liveness",
        "raw": "the transport",
        "settings": "model, effort, permission and harness in one resource; Python reads them as properties",
        "updateSettings": "the same resource, written; `use*` set one field each",
        "messages": "what other sessions sent and nobody answered yet; Python is handed each by `join_sessions`",
        "runState": "the server's run registry",
        "cancelRun": "the server's run registry; Python closes the stream",
        "approve": "a remote event has no methods; Python answers on the event",
        "answer": "a remote event has no methods; Python answers on the event",
        "commands": "the server's command registry; Python's plugins are in-process, so `client.plugins` carries them",
        "runCommand": "the same registry, run over HTTP; Python calls the handler it already holds",
    },
    "Session": {
        "info": "what Python reads as properties",
    },
    "Sessions": {},
    "HarnessLibrary": {},
}

#: Names a type has in both languages. Only listed names are compared; a type that exists on one side is not an error.
SHARED_TYPES = (
    "Compaction",
    "ContextReport",
    "ContextShare",
    "DayTotals",
    "MentionInfo",
    "Message",
    "ModelCheck",
    "ModelInfo",
    "ModelTotals",
    "ResumeInfo",
    "RunResult",
    "SessionInfo",
    "SessionStatsInfo",
    "SessionTotals",
    "ToolRecord",
    "Totals",
    "Usage",
    "WorkspaceUsage",
)

#: Errors about a Python process; they have no HTTP form.
NOT_OVER_HTTP = {"ClientClosedError", "DaemonStartError", "WorkspaceConflictError", "ZettCodeError"}


def camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def python_members(owner: type, extra: tuple[str, ...] = ()) -> set[str]:
    return {name for name, _ in inspect.getmembers(owner) if not name.startswith("_")} | set(extra)


def typescript_members(class_name: str) -> set[str]:
    source = (TS / "client.ts").read_text(encoding="utf-8")
    match = re.search(rf"export class {class_name}\b.*?\n}}\n", source, re.S)
    assert match is not None, f"{class_name} is not in client.ts"
    body = match.group(0)
    names = set(re.findall(r"^  (?:async )?(?:get )?([a-z][A-Za-z0-9]*)\(", body, re.M))
    names |= set(re.findall(r"^  readonly ([a-z][A-Za-z0-9]*)[:=]", body, re.M))
    names.discard("constructor")
    return names


GROUPS = (
    ("Client", sdk_client.Client, ("sessions", "harnesses", "workspace"), "ZettCodeClient"),
    ("Sessions", sdk_client.Sessions, (), "Sessions"),
    ("Session", sdk_session.Session, ("id",), "Session"),
    ("HarnessLibrary", sdk_harness_library.HarnessLibrary, (), "HarnessLibrary"),
)


def typescript_fields(interface: str) -> set[str]:
    """Return the field names of one interface in ``types.ts``, read from the source."""
    source = (TS / "types.ts").read_text(encoding="utf-8")
    match = re.search(rf"export interface {interface} \{{(.*?)\n\}}", source, re.S)
    assert match is not None, f"clients/typescript/src/types.ts has no {interface}"
    return set(re.findall(r"^  ([a-z][A-Za-z0-9_]*)\??:", match.group(1), re.M))


#: Values both languages hand back, and the Python dataclass each is.
PAYLOADS = (
    ("HarnessEntry", sdk_types.HarnessEntry),
    ("HarnessPreview", sdk_types.HarnessPreview),
    ("HarnessRepository", sdk_types.HarnessRepository),
    ("PluginEntry", sdk_types.PluginEntry),
    ("PluginReport", sdk_client.PluginReport),
    ("TriggerInfo", sdk_client.TriggerInfo),
)

#: Fields a payload has in Python only, and why.
PAYLOAD_PYTHON_ONLY: dict[str, dict[str, str]] = {
    "PluginReport": {
        "plain_commands": "the server has no such field: `GET /commands` returns the same registry as data",
    },
}


@pytest.mark.parametrize(("name", "owner"), PAYLOADS, ids=[payload[0] for payload in PAYLOADS])
def test_a_value_both_languages_return_has_the_same_fields(name: str, owner: type):
    """A field renamed on one side arrives empty on the other, and nothing else would say so."""
    fields = set(owner.__dataclass_fields__)
    allowed = PAYLOAD_PYTHON_ONLY.get(name, {})
    stale = sorted(set(allowed) - fields)
    assert stale == [], f"{name}: {stale} are listed as Python-only but do not exist"

    assert fields - set(allowed) == typescript_fields(name)


@pytest.mark.parametrize(("name", "owner", "extra", "ts_class"), GROUPS, ids=[g[0] for g in GROUPS])
def test_every_python_method_has_the_typescript_name_in_camel_case_or_a_reason_not_to(name, owner, extra, ts_class):
    ts = typescript_members(ts_class)
    missing = sorted(
        member for member in python_members(owner, extra) if camel(member) not in ts and member not in PYTHON_ONLY[name]
    )

    assert missing == [], f"{name}: {missing} have no TypeScript twin; add one, or list the reason in PYTHON_ONLY"


@pytest.mark.parametrize(("name", "owner", "extra", "ts_class"), GROUPS, ids=[g[0] for g in GROUPS])
def test_every_typescript_method_has_the_python_name_or_a_reason_not_to(name, owner, extra, ts_class):
    python = {camel(member) for member in python_members(owner, extra)}
    allowed = TYPESCRIPT_ONLY[ts_class]
    extra_ts = sorted(
        member for member in typescript_members(ts_class) if member not in python and member not in allowed
    )

    assert extra_ts == [], (
        f"{ts_class}: {extra_ts} have no Python twin; rename them, or list the reason in TYPESCRIPT_ONLY"
    )


def test_the_reasons_listed_still_describe_something_that_exists():
    """A difference that was fixed must leave the list, or the list stops meaning anything."""
    stale: list[str] = []
    for name, owner, extra, ts_class in GROUPS:
        python = python_members(owner, extra)
        ts = typescript_members(ts_class)
        stale += [f"PYTHON_ONLY[{name}].{m}" for m in PYTHON_ONLY[name] if m not in python or camel(m) in ts]
        stale += [
            f"TYPESCRIPT_ONLY[{ts_class}].{m}" for m in TYPESCRIPT_ONLY[ts_class] if m not in ts or snake(m) in python
        ]

    assert stale == []


def test_the_client_groups_its_sessions_the_way_python_does():
    ts = typescript_members("ZettCodeClient")

    assert {"sessions", "session"} <= ts


def test_the_wire_name_of_every_event_is_the_snake_case_of_its_python_class():
    skipped = {"AnyEvent", "Event", "RawEvent"}
    serialize = (ROOT / "packages/zettcode-server/src/zettcode/server/serialize.py").read_text(encoding="utf-8")
    types = (TS / "types.ts").read_text(encoding="utf-8")
    problems: list[str] = []
    for name in sdk_events.__all__:
        if name in skipped:
            continue
        wire = snake(name)
        if f'"type": "{wire}"' not in serialize:
            problems.append(f"{name}: the server never sends type {wire!r}")
        if f'type: "{wire}"' not in types:
            problems.append(f"{name}: the TypeScript RunEvent has no {wire!r}")

    assert problems == []


def test_the_types_both_languages_share_have_one_name():
    types = (TS / "types.ts").read_text(encoding="utf-8")
    problems = [
        name
        for name in SHARED_TYPES
        if not hasattr(sdk_types, name) or not re.search(rf"export (?:interface|type) {name}\b", types)
    ]

    assert problems == []


def test_every_sdk_error_is_one_http_status_and_code_or_has_no_http_form():
    handled = {kind.__name__ for kind, _status, _code in FAILURES}
    unhandled = sorted(set(sdk_errors.__all__) - handled - NOT_OVER_HTTP)

    assert unhandled == [], f"{unhandled} would reach a client as a 500"

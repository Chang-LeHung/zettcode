"""What a ZettCode session and the broker say to each other, and the limits on it.

The broker is a small HTTP server on a loopback port; every route but ``/health`` wants ``Authorization: Bearer
<token>``, the token being in the note a broker leaves for the processes of its owner (see :mod:`.files`).

HTTP, for anyone who holds the token — a session, a script, a hook, ``curl``::

    GET  /sessions     ->  {"sessions": [...], "limits": {...}}
    POST /messages     {"to", "text", "via"?, "hops"?, "mode"?, "from"?: {"name"}}  ->  {"to": {...}, "disposition"}
    POST /messages/exact   same as a private POST /messages, but "to" must be the exact registered session ID.
                           Never falls back to aliases or to POST /messages on an older broker.
    GET  /health       ->  {"ok": true}
    POST /messages     also takes {"group": "<name>"} instead of "to": every other connected member of that group
                       is handed it  ->  {"group", "delivered": [{"to", "disposition"}], "failed": [...]}
    GET  /groups       ->  {"groups": [{"name", "created", "members": [session ids]}]}  (a key: only its own)
    POST /groups       {"action": "create"|"add"|"remove"|"leave"|"delete", "name", "members"?}
    GET  /history      ?with=<session>|group=<name>&limit=&before=   (X-Session-Key: only the asker's own;
                       the owner's token alone: ?a=&b= or ?group=)  ->  {"messages": [...]}
    GET  /graph        ?window=<count>  ->  {"sessions", "groups", "edges", "recent", "window"?, "last"?}   (token
                       only; for the gateway's graph. An edge is one entry per unordered pair: `a` and `b` with the
                       lowest id first, `count` the messages, `last` when the newest one was. With ``window`` only the
                       newest that many one-to-one messages are counted — `count` is that stretch and `total` the
                       whole history — "window" says `asked`, whether older messages are stored (`more`) and how many
                       sessions this broker has recorded one for (`sessions`), and "last" maps a session id to when it
                       last took part in a one-to-one message, so a list that dates its rows is not dated by a slice.
                       "last" is one-to-one only: a session that has only ever spoken in a group is not in it, as it
                       was not in `edges` before. Both are what a page needs to widen its picture of the recent past
                       and to say how much of the whole it shows. `brief=1` leaves the message body and delivery
                       details out of `recent`, keeping the routing fields a graph of who talked to whom needs)
    GET  /older        ?before=<message id>&limit=  ->  {"messages", "more"}   the stored messages before one
    GET  /timeline     ?since=&until=&limit=  ->  {"messages", "truncated", "span", "now"}   stored messages, to replay on
                       screen (at most MAX_WINDOW; "truncated" says the stretch held more and its start is missing)

A failure is an HTTP status and ``{"error": {"reason", "message"}}``; the reason is what a program acts on. A
message's ``mode`` says what a busy recipient should do with it: ``steer`` (the default) hands it to the request
that is running so it changes course, and ``followup`` waits until that request ends. An idle recipient starts a
turn either way.

A *session* — ZettCode's, or any program that wants to be listed and reached — registers by opening a WebSocket at
``/inbox`` and stays registered for as long as it is open. Over it the broker says::

    {"op": "hello", "protocol": 12, "key": ..., "limits": {...}}      first; ``key`` is this connection's credential
    {"op": "roster", "sessions": [...]}                              on arrival and whenever it changes
    {"op": "groups", "groups": [...]}                                the groups this session is in, likewise
    {"op": "traffic", "kind": "message"|"graph", "message"?}         to an observer: what passed, what changed
    {"op": "done", "n": 1, "handle": ...}                            the answer to a session or leave
    {"op": "refused", "n": 1, "error": {"reason", "message"}}        ... or its refusal
    {"op": "deliver", "id": 9, "recipient_session_id", "from": {...}, "text", "hops", "via", "mode", "images"?}
                                                                  a message for a specific session; answer with an ack

and the session says::

    {"op": "session", "n": 1, "session_id", "title", "workspace", "status", "kind"?, "harness"?}   who I am now
    {"op": "observe"} / {"op": "unobserve"}                          be told of all traffic (the gateway's graph)
    {"op": "leave", "n": 2}                                          I am no one, but stay connected
    {"op": "ack", "id": 9, "accepted": true, "reason": "", "disposition": "started"}  how it took it

A token holder may send ``choice_subscribe`` on that same WebSocket without registering a session. A registered
session may send ``choice_open`` with a fresh UUID ``id``, ``title``, ``body``, an array of ``options`` and optional
booleans ``allow_text`` and ``multiple`` (default false). Options may be empty only for a text-only question.
An explicit boolean ``approval: true`` marks an authorization request, requires exactly ["Deny", "Allow once"]
(or, for a harness approval that can grant Full access for this connection, ["Deny", "Allow once", "Full access"],
or, for a native shell approval that can also upgrade live shell permission,
["Deny", "Allow once", "Sandbox (safe)", "Full access"]),
and forbids text and multiple selections. Ordinary choices with the same labels remain questions. The session may
withdraw with ``choice_cancel`` and the same id. Subscribers receive ``choice_open`` and ``choice_close`` with the
broker-assigned ``session_id`` and request ``id``. A subscriber sends ``choice_answer`` with both ids and exactly
one of: a zero-based integer ``selection`` (single-select), a nonempty ``selections`` array of distinct zero-based
option indices (multi-select), or nonblank literal ``text`` (at most 4096 characters, when allowed).
The first valid answer wins; the requester receives ``choice_result`` with both ids and the matching answer field
(``selection: null`` if the last subscriber disconnects). No live subscriber means opening is refused.
These optional messages are not chat, are never saved, and confer no proof of human input: a direct protocol client
with the existing broker token can subscribe and answer.

A session sends with ``POST /messages`` and ``X-Session-Key: <key>``, which is how the broker knows who the message
is from: the sender's identity is the registration the key belongs to, never something the body says. A request
without a key is from an *external* source, named by ``from.name`` and not listed or replied to. Whoever the
sender, a message carries where it came from (``via``): ``user`` when a reader typed it, ``agent`` when a session's
agent sent it, ``external`` when the sender is not a ZettCode session (it said so itself, and the broker cannot
check it), and a sender that is not a ZettCode session cannot claim to be one of the others.

Who may see what. The token is the one credential, and every session holds it. A request with a session's key is that
session's: it reads only its own history and the groups it is in, and writes only to groups it is in. A request without
one is the broker's owner (the gateway, the command line), who may read any two sessions' history, any group, and
change any group; and a session may ``observe`` every message that passes. These are limits on a model's mistakes, not
walls against a local program that can read the note (and so the token): that is the same process owner, who could read
the sessions' own stores. A group fans a message out to every other member, so one message becomes N-1; what keeps that
from growing is the hop limit and the rule, in the tool's prompt, to answer only when an answer is needed.
For temporary publishers, an owner ``POST /groups`` with ``action: "remove"`` and ``exact: true`` treats
``members`` as exact IDs (no alias lookup, even if an ID is absent). This also works after disconnection.

Compatibility. :data:`PROTOCOL_VERSION` changes whenever anything here changes meaning; a broker speaks one version,
and a session that finds another one ends an older broker or waits for a newer one (see :mod:`.client`). Within a
version a peer ignores fields it does not know. Optional roster fields and the additive ``/messages/exact`` route
leave existing routes and fields unchanged. Delivery is *at most once*: a request lost with its connection may
or may not have been carried out, and nothing retries it. The one exception is a message the broker *held* for a full
inbox: it is offered until the recipient acks it, so a broker that stops between handing it over and hearing the ack
offers it again after a restart (at least once, for that message only).

Everything a hostile or merely broken peer could send is bounded here — a message has a length, a name is reduced to
characters the composer can type, a chain of messages that keep triggering one another stops after :data:`MAX_HOPS`
— because both ends read what a local process hands them.
"""

from __future__ import annotations

import base64
import math
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from zettcode.modes import MODE_STEER, MODES
from zettcode.wire import (
    HARNESS_ZETTCODE,
    VIA_AGENT,
    VIA_EXTERNAL,
    VIA_USER,
    BranchCache,
    ImageData,
    RosterPeer,
    SessionCache,
    cache_hit_fraction,
)

from .text import clean_text, clean_title

#: Bumped whenever this protocol changes meaning. 18: native shell approvals may offer four choices
#: (``Deny``, ``Allow once``, ``Sandbox (safe)``, ``Full access``) to upgrade live daemon shell permission;
#: 17: pictures may accompany a reader-originated non-direct
#: message addressed to a session that accepts direct prompts; 16: harness approvals may offer a third Full access choice;
#: 15: preserve scoped vendor cache and native branch cache
#: in the roster and graph; older brokers strip or reject these measurements.
#: 13: owner group removal can require exact IDs;
#: 12: live questions can take multiple indices;
#: 11: live questions and approvals; 10: a registered external sender can carry forward the hop count.
#: 9: a one-to-one message may carry pictures (``images`` on a send and
#: on a ``deliver``, with a longer line for the ``deliver``); 8: group chats (``group`` on a send, the ``groups`` line,
#: ``/groups``),
#: the persistent ``/history``, and observers (``observe``, the ``traffic`` line); 7: a message says whether a busy recipient should steer its running
#: request with it or wait behind that request (``mode``, default steer); 6 was the HTTP server and its WebSocket per
#: session, 5 lines of JSON on a TCP socket.
PROTOCOL_VERSION = 18

#: The longest message, in characters. Longer than anyone types, shorter than a paste of a file.
MAX_TEXT = 32_000

#: The pictures a one-to-one chat message may carry: how many, how large each is once decoded, and how large they are
#: together. The broker keeps none of them: it hands them over and writes down only how many there were.
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 4 << 20
MAX_IMAGES_BYTES = 8 << 20

#: The longest title the roster keeps; a longer one is cut.
MAX_TITLE = 120

#: The longest workspace path the roster keeps.
MAX_WORKSPACE = 512

#: The longest WebSocket message or request body either end reads, in bytes: a message in the worst case (every
#: character escaped) and a roster of a few hundred sessions both fit. A longer one is refused or ends the connection.
MAX_BODY = 1 << 20

#: The longest ``POST /messages`` body, and the longest line a session reads from the broker: :data:`MAX_BODY` for the
#: words, plus the pictures a message may carry as base64 (a third larger than they are). Everything else a session sends
#: stays within :data:`MAX_BODY`.
MAX_MESSAGE_BODY = MAX_BODY + (MAX_IMAGES_BYTES + 2) // 3 * 4

#: How many sessions a message may pass through. A reader who typed it is hop zero; each session whose agent
#: forwards it adds one. Two agents that answer each other would otherwise spend tokens for ever, so the broker
#: refuses the message that would be hop :data:`MAX_HOPS` + 1.
MAX_HOPS = 12

#: Seconds the broker waits for the session a message was handed to to say it took it.
ACK_TIMEOUT = 10.0

#: Messages one connection may send in :data:`RATE_WINDOW` seconds: a runaway agent is a loop of tool calls, and
#: this is the floor it hits before the hop limit does.
RATE_LIMIT = 20
RATE_WINDOW = 60.0

#: A group chat's name, as it is typed after ``#``. Letters and digits of any script count (``#测试群``), and so do the
#: combining marks that make up a word in many of them (a Hindi vowel sign), so a name can be written in the language the
#: people in it speak; ``_`` and ``-`` are allowed after the first character. Whitespace, punctuation and control or
#: format characters (a zero-width joiner) are not, which keeps a name one visible word in a line of text. It is spelled
#: in one canonical form (:func:`spell_group`) before it is checked, so the same name is the same group however it is typed.
#: It is not proof against look-alike letters from another script (a Cyrillic ``е`` for a Latin ``e``): two such names are
#: two groups, as two user names that differ by one letter are.
GROUP_NAME_MAX = 40


def _group_char(char: str, first: bool) -> bool:
    category = unicodedata.category(char)
    if category[0] in ("L", "N"):
        return True
    return not first and (category[0] == "M" or char in "_-")


#: How many sessions one group may hold: a group is a working party, not a channel.
MAX_GROUP_MEMBERS = 64

#: How many groups one session may be in: each is a stream it is told of, and a session cannot follow dozens.
MAX_GROUPS_PER_SESSION = 20

#: How many groups may exist at once.
MAX_GROUPS = 200

#: A session id as the store writes them (UUIDs), and anything else a test or a plugin invents.
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: What a session is doing, as the broker shows it to the others.
STATUSES = ("idle", "working")

#: How a message reached its recipient, defined where a relayed message is: this is the wire's copy of the same
#: words, so the broker and the application cannot disagree about them.
VIAS = (VIA_USER, VIA_AGENT, VIA_EXTERNAL)

#: What a sender asks a busy recipient to do with a message — :data:`~zettcode.modes.MODE_STEER` (the default) or
#: :data:`~zettcode.modes.MODE_FOLLOWUP` — is named in :mod:`zettcode.modes`, which every front end may import. The
#: names are imported here only because this is where a mode is checked.

#: What a session can say about a turn that is running, for the sessions that watch it: it began, a piece of the answer,
#: that the model is reasoning, a tool started and ended, it ended. A line is at most :data:`MAX_STREAM` characters.
STREAM_TYPES = ("begin", "text", "thinking", "tool", "tool_end", "end")

#: The most a stream line may weigh as JSON, in characters: pieces are small, and a longer one is dropped, not cut.
MAX_STREAM = 16_000

#: What a registered session is: ZettCode itself, or a program standing in for one.
KIND_ZETTCODE = "zettcode"
KIND_EXTERNAL = "external"
KINDS = (KIND_ZETTCODE, KIND_EXTERNAL)

#: The longest name an external sender may give itself.
MAX_NAME = 40


class Refused(Exception):
    """A request that cannot be done, as a reason a program can act on and a sentence a person can read.

    The reasons: ``invalid``, ``empty``, ``too_long``, ``rate``, ``not_registered``, ``duplicate``, ``unknown``,
    ``ambiguous``, ``denied`` (not a member of that group), ``internal`` (the broker failed on one recipient), ``self``, ``loop``, ``rejected``, ``gone``, ``timeout``, ``busy``, and ``auth`` for a request
    without the credential.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason

    def to_wire(self) -> dict[str, str]:
        """Return the ``error`` a line carries."""
        return {"reason": self.reason, "message": str(self)[:300]}

    @classmethod
    def from_wire(cls, raw: object) -> Refused:
        """Read an ``error``; one that is not well formed is still a refusal."""
        if isinstance(raw, Mapping) and isinstance(raw.get("reason"), str) and isinstance(raw.get("message"), str):
            return cls(raw["reason"], raw["message"])
        return cls("invalid", "the other end refused without saying why")


def sniff_image(data: bytes) -> str | None:
    """Return the media type a file's first bytes say it is, or ``None`` when it is not a picture a model takes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def parse_images(raw: object) -> tuple[ImageData, ...]:
    """Read the pictures a send carries, refusing what is not one.

    A picture is ``{"media_type", "data"}`` with the file in base64. What it says it is must be what its first bytes say,
    so a program cannot hand a model something else under an image's name, and each picture and all of them together
    are bounded.

    Raises:
        Refused: ``invalid`` for a malformed or mislabelled picture, ``too_long`` for too many or too large.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise Refused("invalid", "images is a list")
    if len(raw) > MAX_IMAGES:
        raise Refused("too_long", f"a message may carry at most {MAX_IMAGES} pictures")
    pictures: list[ImageData] = []
    total = 0
    for item in raw:
        if not isinstance(item, Mapping) or not isinstance(item.get("data"), str):
            raise Refused("invalid", "a picture is {media_type, data}")
        kind = item.get("media_type")
        if kind not in IMAGE_TYPES:
            raise Refused("invalid", f"a picture is one of: {', '.join(IMAGE_TYPES)}")
        encoded: str = item["data"]
        if len(encoded) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
            raise Refused("too_long", f"a picture is limited to {MAX_IMAGE_BYTES >> 20} MiB")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise Refused("invalid", "a picture's data is not base64") from None
        if not data:
            raise Refused("invalid", "a picture is empty")
        if len(data) > MAX_IMAGE_BYTES:
            raise Refused("too_long", f"a picture is limited to {MAX_IMAGE_BYTES >> 20} MiB")
        if sniff_image(data) != kind:
            raise Refused("invalid", f"a picture said to be {kind} is not")
        total += len(data)
        if total > MAX_IMAGES_BYTES:
            raise Refused("too_long", f"the pictures of a message are limited to {MAX_IMAGES_BYTES >> 20} MiB together")
        pictures.append(ImageData(str(kind), data))
    return tuple(pictures)


def field(raw: Mapping[str, Any], name: str, kind: type, default: Any = None) -> Any:
    """Return a field of a line, or ``default`` when it is missing; a field of the wrong kind is ``invalid``."""
    value = raw.get(name, default)
    if value is None and default is None:
        raise Refused("invalid", f"{name} is required")
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise Refused("invalid", f"{name} must be a {kind.__name__}")
    return value


@dataclass(frozen=True, slots=True)
class PeerInfo(RosterPeer):
    """A registered session, as the broker lists it."""

    session_id: str
    handle: str
    title: str
    workspace: str
    status: str
    kind: str = KIND_ZETTCODE
    #: Whether this session runs a message sent with ``direct`` as its reader's own prompt (see :func:`parse_send`).
    direct: bool = False
    work_started_at: float | None = None
    started_at: float | None = None
    harness: str = HARNESS_ZETTCODE
    model: str | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    cache_hit_rate: float | None = None
    session_cache: SessionCache | None = None
    branch_cache: BranchCache | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    output_rate: float | None = None
    requests: int | None = None

    def to_wire(
        self, *, include_branch_cache: bool = True
    ) -> dict[str, str | bool | int | float | Mapping[str, int | bool | str] | None]:
        """Return the broker entry; vendor tools omit native Hub branch telemetry."""
        return {
            "session_id": self.session_id,
            "handle": self.handle,
            "title": self.title,
            "workspace": self.workspace,
            "status": self.status,
            "kind": self.kind,
            "direct": self.direct,
            **({"work_started_at": self.work_started_at} if self.work_started_at is not None else {}),
            **({"started_at": self.started_at} if self.started_at is not None else {}),
            **({"harness": self.harness} if self.harness != HARNESS_ZETTCODE else {}),
            **({"model": self.model} if self.model else {}),
            **({"context_tokens": self.context_tokens} if self.context_tokens is not None else {}),
            **({"context_window": self.context_window} if self.context_window is not None else {}),
            **({"cache_hit_rate": self.cache_hit_rate} if self.cache_hit_rate is not None else {}),
            **({"session_cache": self.session_cache.to_wire()} if self.session_cache is not None else {}),
            **({"branch_cache": self.branch_cache.to_wire()} if include_branch_cache and self.branch_cache else {}),
            **({"input_tokens": self.input_tokens} if self.input_tokens is not None else {}),
            **({"output_tokens": self.output_tokens} if self.output_tokens is not None else {}),
            **({"output_rate": self.output_rate} if self.output_rate is not None else {}),
            **({"requests": self.requests} if self.requests is not None else {}),
        }

    @classmethod
    def from_wire(cls, raw: object) -> PeerInfo | None:
        """Return the entry a peer described, cleaned, or ``None`` when it is not one.

        Lenient on purpose: this is what a session paints in its menu, so one damaged entry is skipped and the
        rest still show.
        """
        if not isinstance(raw, Mapping):
            return None
        session_id, handle = raw.get("session_id"), raw.get("handle")
        if not isinstance(session_id, str) or not isinstance(handle, str) or not session_id or not handle:
            return None
        return cls(
            session_id,
            handle,
            *_description(raw),
            _kind(raw),
            raw.get("direct") is True,
            work_start(raw),
            timestamp(raw, "started_at"),
            _harness(raw),
            clean_title(raw.get("model"), MAX_TITLE) or None,
            _context_count(raw.get("context_tokens"), allow_zero=_harness(raw) != HARNESS_ZETTCODE),
            _context_count(raw.get("context_window")),
            cache_hit_fraction(raw.get("cache_hit_rate")),
            SessionCache.from_wire(raw.get("session_cache")),
            BranchCache.from_wire(raw.get("branch_cache")) if _harness(raw) == HARNESS_ZETTCODE else None,
            _context_count(raw.get("input_tokens"), allow_zero=True),
            _context_count(raw.get("output_tokens"), allow_zero=True),
            _rate_value(raw.get("output_rate")),
            _context_count(raw.get("requests"), allow_zero=True),
        )


def _context_count(value: object, *, allow_zero: bool = False) -> int | None:
    """Report a bounded count; only external occupancy can attest a measured zero."""
    return value if type(value) is int and (0 if allow_zero else 1) <= value <= 2**53 - 1 else None


def _rate_value(value: object) -> float | None:
    """Report a bounded positive token-per-second measurement."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    rate = float(value)
    return rate if math.isfinite(rate) and 0.0 <= rate <= 1e9 else None


def work_start(raw: Mapping[str, Any]) -> float | None:
    """Read an optional current-turn clock; legacy or malformed clocks never imply an age."""
    return timestamp(raw, "work_started_at") if raw.get("status") == "working" else None


def timestamp(raw: Mapping[str, Any], name: str) -> float | None:
    """Read a positive finite epoch timestamp, without guessing missing clocks."""
    value = raw.get(name)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        clock = float(value)
    except OverflowError:
        return None
    return clock if math.isfinite(clock) and clock > 0 else None


def _description(raw: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return the title, workspace and status of a line, repaired: they describe, so they never refuse."""
    workspace, status = raw.get("workspace"), raw.get("status")
    return (
        clean_title(raw.get("title"), MAX_TITLE),
        clean_text(workspace)[:MAX_WORKSPACE] if isinstance(workspace, str) else "",
        status if isinstance(status, str) and status in STATUSES else "idle",
    )


def _kind(raw: Mapping[str, Any]) -> str:
    kind = raw.get("kind")
    return kind if isinstance(kind, str) and kind in KINDS else KIND_ZETTCODE


def _harness(raw: Mapping[str, Any]) -> str:
    harness = raw.get("harness")
    if not isinstance(harness, str):
        return HARNESS_ZETTCODE
    return clean_text(harness)[:MAX_NAME].strip() or HARNESS_ZETTCODE


def spell_group(raw: object) -> str:
    """Return ``raw`` as a group's name is spelled: ``" #Review "`` is ``review``, ``#Straße`` is ``strasse``.

    Compatibility-normalised (a full-width letter, a decomposed ``é``), stripped of spaces and leading ``#``, and
    case-folded, so one name is one group however it was typed. It does not check the name; see :func:`group_name`.
    """
    if not isinstance(raw, str):
        return ""
    text = unicodedata.normalize("NFKC", raw).strip().lstrip("#")
    return unicodedata.normalize("NFKC", text.casefold())


def group_name(raw: object) -> str:
    """Return the normalised name of a group: ``#Review`` is ``review``.

    Raises:
        Refused: ``invalid`` when it is not a name a group can have.
    """
    name = spell_group(raw)
    if not name or len(name) > GROUP_NAME_MAX or not all(_group_char(c, i == 0) for i, c in enumerate(name)):
        raise Refused("invalid", "a group name is 1-40 letters, digits, '-' or '_' (any language), such as #review")
    return name


def roster_from_wire(raw: object) -> tuple[PeerInfo, ...]:
    """Return the sessions a roster lists, skipping any entry that is not one."""
    if not isinstance(raw, list):
        return ()
    return tuple(entry for entry in (PeerInfo.from_wire(item) for item in raw) if entry is not None)


@dataclass(frozen=True, slots=True)
class Limits:
    """What the broker will accept, told to a session so it can refuse a message before sending it."""

    max_text: int = MAX_TEXT
    max_hops: int = MAX_HOPS
    rate_limit: int = RATE_LIMIT
    rate_window: float = RATE_WINDOW

    def to_wire(self) -> dict[str, Any]:
        """Return the limits as they go over the wire."""
        return {
            "max_text": self.max_text,
            "max_hops": self.max_hops,
            "rate_limit": self.rate_limit,
            "rate_window": self.rate_window,
        }

    @classmethod
    def from_wire(cls, raw: object) -> Limits:
        """Return the limits a broker announced; a missing or odd one keeps this end's own."""
        if not isinstance(raw, Mapping):
            return cls()
        base = cls()

        def number(name: str, fallback: Any) -> Any:
            value = raw.get(name)
            kinds = (int, float) if isinstance(fallback, float) else int
            return value if isinstance(value, kinds) and not isinstance(value, bool) and value > 0 else fallback

        return cls(
            max_text=number("max_text", base.max_text),
            max_hops=number("max_hops", base.max_hops),
            rate_limit=number("rate_limit", base.rate_limit),
            rate_window=float(number("rate_window", base.rate_window)),
        )


@dataclass(frozen=True, slots=True)
class SessionUpdate:
    """What a session says about itself: which it is, what it is called, what it is doing."""

    session_id: str
    title: str = ""
    workspace: str = ""
    status: str = "idle"
    kind: str = KIND_ZETTCODE
    direct: bool = False
    work_started_at: float | None = None
    started_at: float | None = None
    harness: str = HARNESS_ZETTCODE
    model: str | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    cache_hit_rate: float | None = None
    session_cache: SessionCache | None = None
    branch_cache: BranchCache | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    output_rate: float | None = None
    requests: int | None = None

    @classmethod
    def parse(cls, raw: Mapping[str, Any]) -> SessionUpdate:
        """Read an ``update``. The id must be one the store could have written; the rest is repaired."""
        session_id = field(raw, "session_id", str)
        if not SESSION_ID.match(session_id):
            raise Refused("invalid", "a session id is 1-64 letters, digits, '.', '_' or '-'")
        return cls(
            session_id,
            *_description(raw),
            _kind(raw),
            raw.get("direct") is True,
            work_start(raw),
            timestamp(raw, "started_at"),
            _harness(raw),
            clean_title(raw.get("model"), MAX_TITLE) or None,
            _context_count(raw.get("context_tokens"), allow_zero=_harness(raw) != HARNESS_ZETTCODE),
            _context_count(raw.get("context_window")),
            cache_hit_fraction(raw.get("cache_hit_rate")),
            SessionCache.from_wire(raw.get("session_cache")),
            BranchCache.from_wire(raw.get("branch_cache")) if _harness(raw) == HARNESS_ZETTCODE else None,
            _context_count(raw.get("input_tokens"), allow_zero=True),
            _context_count(raw.get("output_tokens"), allow_zero=True),
            _rate_value(raw.get("output_rate")),
            _context_count(raw.get("requests"), allow_zero=True),
        )


def parse_send(
    raw: Mapping[str, Any], limits: Limits, *, may_be_silent: bool = False, registered_external: bool = False
) -> tuple[str, str, str, int, str]:
    """Read and check a ``send``: who it is for, its cleaned text, how it came, its hops, and its mode.

    The text is cleaned (see :func:`~.text.clean_text`) before it is measured, so the limit is on what would be
    delivered. Reader messages and anonymous external sources start a new chain. Registered external senders may
    carry a hop count without changing their external origin. The mode is :data:`MODE_STEER` unless the sender
    asked for :data:`MODE_FOLLOWUP`. ``may_be_silent`` allows no words at all for a message that carries pictures.

    Raises:
        Refused: ``invalid`` for a field of the wrong kind or a mode the recipient does not know, ``empty`` for
            nothing to say, ``too_long`` past the limit, ``loop`` when the message would pass the hop limit.
    """
    to = field(raw, "to", str)
    text = clean_text(field(raw, "text", str, "" if may_be_silent else None))
    via = field(raw, "via", str, VIA_AGENT)
    hops = field(raw, "hops", int, 0)
    mode = field(raw, "mode", str, MODE_STEER)
    if via not in VIAS:
        raise Refused("invalid", "via is 'user', 'agent' or 'external'")
    if mode not in MODES:
        raise Refused("invalid", "mode is 'steer' or 'followup'")
    if hops < 0:
        raise Refused("invalid", "hops is a count")
    if not text.strip() and not may_be_silent:
        raise Refused("empty", "a message needs some text")
    if len(text) > limits.max_text:
        raise Refused("too_long", f"a message is limited to {limits.max_text} characters")
    if via != VIA_AGENT and not (via == VIA_EXTERNAL and registered_external):
        hops = 0
    if hops + 1 > limits.max_hops:
        raise Refused("loop", f"this message has already passed through {hops} sessions; not forwarded")
    return to, text, via, hops, mode

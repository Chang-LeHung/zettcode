"""Side questions: answers that never join the conversation.

A side question — "btw, what does this function do?" — runs in the same session,
so the model sees the conversation it is about, but nothing it produces joins it.
The store writes every message of that request with ``include_in_messages=False``,
the flag the runtime already defines as "record it, never replay it". Nothing has
to be undone in memory afterwards: the next request rebuilds its context from the
stored branch.

The tools are reading ones for the same reason. An edit made while asking a side
question would be invisible to the conversation that continues after it, so the
model would carry on with a false picture of the workspace.

Searching is one of them. The main agent searches with its shell and has no ``glob`` or ``grep``, but a side
question has no shell, so it is given the two search tools here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from zett_agent.agent import AgentRunContext
from zett_agent.extensions.base import AgentExtension
from zett_agent.messages import SystemMessage, UserMessage

#: Attribute marking the message a side question is asked as.
SIDE = "side"

#: Attribute (and stored tag) saying who asked a side question: ``/btw``, or a plugin's own ask.
ORIGIN = "origin"

#: The origin of a side question the reader asked, which is the one a resumed transcript restores by default.
READER = "reader"

#: Attribute (and stored tag) saying the reader watched the exchange on screen.
WATCHED = "watched"

#: Attribute marking a side question that runs in its own ephemeral session: nothing is restored from or written to
#: the session store, and the history it reads is the snapshot staged for that run.
EPHEMERAL = "ephemeral"

#: The terminal's ephemeral side answer only needs to read and search the workspace.
SIDE_ANSWER_TOOLS = frozenset({"read", "read_file", "glob", "grep"})

#: Stored SDK/plugin side questions retain their existing read-only tools.
READ_ONLY_TOOLS = SIDE_ANSWER_TOOLS | {"read_skill", "list_sessions", "message_history"}


def ephemeral_session_id(session_id: str) -> str:
    """Return the isolated session id an ephemeral side run uses for one conversation.

    The id is stable per conversation so the runtime's session map stays bounded, and distinct so zett-agent allows
    the side request beside a main one. The colon keeps it outside the namespace of stored session ids.
    """
    return f"{session_id}:side"


def is_reader(origin: object) -> bool:
    """Return whether an origin names the reader, whose side questions are the ones a front end draws."""
    return origin == READER


def question(text: str, *, origin: str = READER, watched: bool | None = None, ephemeral: bool = False) -> UserMessage:
    """Return the message a side question is asked as.

    Args:
        text: The question.
        origin: Who asked it — :data:`READER` for the reader's own ``/btw``, or the name of the plugin asking for
            itself (``"recap"``). It is written down with the exchange, and a resumed transcript restores only what the
            reader asked.
        watched: Whether a reopened transcript restores this exchange. Left out, it follows ``origin``: a question the
            reader asked comes back, a plugin's own does not. It says nothing about a front end drawing the exchange
            now — a shell still drops a side question it did not begin — so setting it for something never drawn
            restores a row nobody saw.
        ephemeral: Mark a question that runs in its own isolated, non-persistent session beside the conversation.
            Its exchange is never written to the session store; the runner stages the history snapshot it reads.
    """
    attributes: dict[str, Any] = {SIDE: True, ORIGIN: origin, WATCHED: watched_by(origin, watched)}
    if ephemeral:
        attributes[EPHEMERAL] = True
    return UserMessage(content=text, attributes=attributes, include_in_messages=False)


def is_side(message: object) -> bool:
    """Return whether a message is a side question."""
    return isinstance(message, UserMessage) and bool(getattr(message, "attributes", {}).get(SIDE))


def _watched(values: Mapping[str, Any]) -> bool:
    """Return whether a side question's attributes — or a stored line's tags — say the reader watched it.

    ``watched`` is the answer, and it is written beside the origin on every new run, so it is what a stored exchange is
    read from. ``origin`` is not consulted here: it says who asked, for whoever reads the file later, and the two are
    written together, so a file that carries one without the other was not written by this program.

    Without ``watched`` the answer is no. That is the conservative reading, because the two errors are not equal:
    dropping an aside the reader saw costs a line of context, while restoring one they did not ask puts the model's own
    instructions in their mouth. Files from before both tags hold the recap's asks and the reader's ``/btw`` looking
    alike, and the only thing that asked on its own back then was the recap, so those are the lines this keeps off the
    screen; a ``/btw`` from such a file goes with them, which is the price of not keeping the recap's words.
    """
    return bool(values.get(WATCHED, False))


def watched_by(origin: str, watched: bool | None) -> bool:
    """Return whether a side question asked as ``origin`` was watched, when the caller left it out.

    A question the reader asked is restored; a plugin's own is not. This is the one place the rule is written: the
    message and the request that carries it both come through here.
    """
    return is_reader(origin) if watched is None else watched


def is_watched_side(message: object) -> bool:
    """Return whether a side question's message says the reader watched it, False for anything that is not one."""
    if not is_side(message):
        return False
    # ``is_side`` read ``attributes.get`` a moment ago, so a side message always holds a mapping here; the default is
    # for the type checker, which sees only ``object``.
    return _watched(getattr(message, "attributes", {}))


def is_side_run(context: AgentRunContext) -> bool:
    """Return whether the request being prepared is a side question."""
    # Read defensively: a request that never carried an input — a compaction pass
    # over a restored session, or a test's stand-in context — is not a side one.
    return is_side(getattr(context, "input_message", None))


def is_ephemeral_side(message: object) -> bool:
    """Return whether a message is a side question that runs in its own ephemeral session."""
    return is_side(message) and bool(getattr(message, "attributes", {}).get(EPHEMERAL))


def is_ephemeral_side_run(context: AgentRunContext) -> bool:
    """Return whether the request being prepared is an ephemeral side question."""
    return is_ephemeral_side(getattr(context, "input_message", None))


def is_side_line(line: object) -> bool:
    """Return whether a stored line belongs to a side question.

    The store tags every line of that request, so a reader that walks the branch
    — the replay a resumed session builds, the HTML trace an export writes — can
    tell a side exchange from an ordinary one. The message's own
    ``include_in_messages`` flag would not do: instructions carry it too, and
    those are exactly what a trace wants to show.
    """
    tags = getattr(line, "tags", None)
    return isinstance(tags, Mapping) and bool(tags.get(SIDE))


def is_watched_side_line(line: object) -> bool:
    """Return whether a stored line belongs to a side question the reader watched on screen.

    The run is tagged with what the caller said when it asked, and ``watched`` alone is read back: a question a plugin
    asked for itself stays out of a reopened transcript, so the model's instructions to itself do not come back as the
    reader's words. ``origin`` sits beside it for whoever reads the file, and a line carrying neither tag is not
    restored either — see :func:`_watched` for why that is the cheaper error. What a front end draws *live* is a
    separate decision, taken where the run is begun (``app.ui.app``), not here.
    """
    if not is_side_line(line):
        return False
    # ``is_side_line`` returned True, so the line carries tags.
    return _watched(line.tags)  # type: ignore[attr-defined]


class SideQuestions(AgentExtension):
    """Keep one side question's tools to reading.

    The shell marks the run it is about to start, because the hook that registers
    tools runs before the question itself is known. Pruning there rather than
    later matters twice over: the tool list is rebuilt for every request, and the
    guidance a prompt carries is written from that same list, so a write tool
    dropped now is never described to the model either.

    The question itself is a second signal, checked before every turn: it prunes
    the same tools if the mark was not set, which keeps a side question read-only
    even when something else starts it.
    """

    #: After the coding bundle, which is what registers the tools being filtered.
    priority = 120

    def __init__(self) -> None:
        """Start with no side question pending and no history snapshot staged."""
        self._pending = False
        self._snapshots: dict[str, tuple[Any, ...]] = {}

    def begin(self) -> None:
        """Mark the run that is about to start as a side question."""
        self._pending = True

    def end(self) -> None:
        """Forget the mark, so the next run is an ordinary one."""
        self._pending = False

    @property
    def pending(self) -> bool:
        """Return whether a side question is the run in flight."""
        return self._pending

    def stage(self, session_id: str, messages: Sequence[Any]) -> None:
        """Give an ephemeral side run the history snapshot it reads, keyed by its own session id."""
        self._snapshots[session_id] = tuple(messages)

    def discard(self, session_id: str) -> None:
        """Forget a staged snapshot when its run ends, whether or not it consumed it."""
        self._snapshots.pop(session_id, None)

    async def on_tool(self, context: AgentRunContext) -> None:
        """Offer a side question the read tools only, without touching a concurrent main run."""
        if self._pending or is_side_run(context):
            self._read_only(context)

    async def on_state(self, context: AgentRunContext) -> None:
        """Restore the staged history snapshot for an ephemeral side run.

        The session store skips that run entirely, so the instructions built for this request stay and the dialogue
        comes from the snapshot taken when the question was asked.
        """
        if not is_ephemeral_side_run(context):
            return
        session_id = context.config.session_id or ""
        snapshot = self._snapshots.pop(session_id, None)
        if snapshot is None:
            raise RuntimeError("The history snapshot for this ephemeral side question is missing")
        instructions = [message for message in context.state.messages if isinstance(message, SystemMessage)]
        context.replace_messages([*instructions, *snapshot], emit_new=False)

    async def before_turn(self, context: AgentRunContext) -> None:
        """Prune again for a question that carried its own mark."""
        if is_side_run(context):
            self._read_only(context)

    @staticmethod
    def _read_only(context: AgentRunContext) -> None:
        """Drop every registered tool that is not one of the reading ones, and make sure the two search tools are there."""
        # Imported here: the tools bring the schema library, which a request that is not a side question never needs.
        from zettcode.tools.files import glob, grep

        context.server_tools.clear()
        allowed = SIDE_ANSWER_TOOLS if is_ephemeral_side_run(context) else READ_ONLY_TOOLS
        for name in tuple(context.tools):
            if name not in allowed:
                context.tools.pop(name, None)
        for search in (glob, grep):
            if search.name not in context.tools:
                context.register_tool(search)

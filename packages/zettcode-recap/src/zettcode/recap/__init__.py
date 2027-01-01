"""``/recap``: a short account of what this session is doing, for a reader who stepped away.

The plugin watches the turns of the conversation: a turn ending arms a wait, and a turn starting cancels it. When the
reader has not started a new turn for long enough, it asks the session's model for one small summary, reusing the
conversation's warm prompt cache without writing its own content into it (``cache="read"``). ``/recap`` asks for one
at once.

The wait is about the reader's own activity, not about the window: somebody reading the last answer is still there,
and somebody who switched to another application after a turn is as idle as one reading. So the clock is "since the
last turn ended", and any new turn — typed, from another session, or started by a command — cancels it.

It never joins the conversation: the question and the answer are a side question, so the next turn does not read
them, and it is shown as a markdown message whose text is a blockquote — the quote the renderer already draws, with
nothing of its own in the transcript. Nothing about the model's own context changes.

The delay is ``min(after_seconds, 0.8 × cache_ttl_seconds)``, defaulting to ``min(180, 0.8 × 300)`` = 180 seconds:
after that long away, a provider's cached prefix is likely gone, so waiting longer would buy a colder, dearer
summary. All four numbers are written in the plugin's own table, and the reader's value wins:

    [plugins.recap]
    after_seconds = 180       # how long no new turn may start
    cache_ttl_seconds = 300   # the provider's prompt-cache lifetime, which the delay is a fraction of
    min_messages = 3          # a conversation worth summarising
    min_since_recap = 2       # and worth summarising again
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextlib import suppress
from typing import TYPE_CHECKING

from zettcode.plugin_api import (
    HOST_LINK,
    LLM,
    CommandContext,
    CommandHost,
    CommandResult,
    HostLink,
    ModelAccess,
    PlainCommandContext,
    PluginContext,
    TextCommandResult,
    TuiPlugin,
)

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Mapping
    from typing import Any


#: The one place the version is written; ``pyproject.toml`` reads it from here.
__version__ = "0.7.2"

__all__ = ["RecapPlugin", "__version__"]

#: What the model reads. Short by design: a recap is a line to get back to work with, not a summary of the work.
PROMPT = (
    "The user stepped away and is coming back. Recap in under 40 words, 1-2 plain sentences, no markdown. "
    "Lead with the overall goal and current task, then the one next action. Skip root-cause narrative, fix "
    "internals, secondary to-dos, and em-dash tangents."
)

#: How long one recap may take before it is dropped; one that arrives after the reader is working again is noise.
TIMEOUT_SECONDS = 60.0

#: The defaults, which a ``[plugins.recap]`` table overrides. See the module docstring for what they mean.
DEFAULTS: dict[str, object] = {
    "after_seconds": 180,
    "cache_ttl_seconds": 300,
    "min_messages": 3,
    "min_since_recap": 2,
}

#: What a recap line starts with: the label inside the quote the message renderer draws.
PREFIX = "Recap"

#: The character a working row trails off with (the transcript's own ellipsis).
ELLIPSIS = "\u2026"


def quote(text: str) -> str:
    """Return the recap as a Markdown blockquote, one marker per line so a wrapped answer stays inside it."""
    return "\n".join(
        f"> **{PREFIX}** \u00b7 {line}" if at == 0 else f"> {line}" for at, line in enumerate(text.split("\n"))
    )


def _number(given: Mapping[str, object], key: str, *, least: float) -> float:
    """Return one declared setting as a number, refusing one that could never be meant."""
    value = float(given[key])  # type: ignore[arg-type]  # `declare` checked it against the default's type
    if value < least:
        raise ValueError(f"[plugins.recap] {key} must be at least {least:g}, not {value:g}")
    return value


class RecapPlugin(TuiPlugin):
    """Summarise the session when the reader has been away, and on ``/recap``."""

    name = "recap"
    description = "A summary of where the session is, when you step away"

    def __init__(self) -> None:
        """Start with nothing counted and no recap on its way."""
        self._link: HostLink | None = None
        #: The front-end-neutral model service: a process with no screen still has one, bound by its SDK client.
        self._llm: ModelAccess | None = None
        #: Bumped by every turn start: a wait armed for an older one is for a conversation that has moved on.
        self._generation = 0
        self._turns = 0
        self._since_recap = 0
        self._seeded = False
        self._session = ""
        self._timer: asyncio.Task[None] | None = None
        self._asking: asyncio.Task[None] | None = None
        self.after_seconds = 180.0
        self.cache_ttl_seconds = 300.0
        self.min_messages = 3
        self.min_since_recap = 2

    def activate(self, ctx: PluginContext) -> None:
        """Read the settings, take the shell link, and register the command and the two hooks."""
        given = ctx.settings.declare(**DEFAULTS)
        ctx.settings.describe(
            "after_seconds",
            label="Idle delay (s)",
            minimum=0,
            hint="Seconds of inactivity before an automatic session recap (0 or more).",
        )
        ctx.settings.describe(
            "cache_ttl_seconds",
            label="Cache TTL (s)",
            minimum=0,
            hint="Prompt-cache lifetime; auto-recap fires before 80% of this window.",
        )
        ctx.settings.describe(
            "min_messages",
            label="Min turns",
            minimum=1,
            hint="Minimum turns in a session before auto-recap activates (at least 1).",
        )
        ctx.settings.describe(
            "min_since_recap",
            label="Min since recap",
            minimum=1,
            hint="Minimum new turns before another auto-recap may run (at least 1).",
        )
        ctx.settings.on_change(self._apply_settings)
        self._apply_settings(given)
        self._link = ctx.find(HOST_LINK, HostLink)
        self._llm = ctx.find(LLM, ModelAccess)
        if ctx.tui is None:
            # A process with no screen still has the model service; `/recap` is one plain command, and the idle wait
            # stays a terminal feature until the engine gives every front end turn hooks.
            ctx.commands.register(
                "/recap",
                "summarise where this session is",
                self.plain_recap,
                when_busy="refuse",
                external_visible=True,
            )
            return
        # `/recap` asks the shell's own side question, which takes seconds, so it returns the work to do and the shell
        # shows what it is doing until it is answered; Ctrl-C and Escape stop it.
        ctx.tui.register_command(
            "recap",
            "summarise where this session is",
            self.command,
            when_busy="queue",
            external_visible=True,
        )
        ctx.tui.register_turn_start_handler(self.turn_started)
        ctx.tui.register_turn_end_handler(self.turn_ended)

    def _apply_settings(self, given: Mapping[str, object]) -> bool:
        """Validate and apply recap timing settings at startup or live from ``/config``."""
        self.after_seconds = _number(given, "after_seconds", least=0)
        self.cache_ttl_seconds = _number(given, "cache_ttl_seconds", least=0)
        self.min_messages = int(_number(given, "min_messages", least=1))
        self.min_since_recap = int(_number(given, "min_since_recap", least=1))
        # Cancel any sleeping idle wait (never an in-flight model call where _timer is _asking) and re-arm if due.
        if self._asking is None or self._asking.done():
            if self._timer is not None and not self._timer.done():
                self._timer.cancel()
                self._timer = None
            if self._session and self.due():
                with suppress(RuntimeError):
                    self._schedule()
        return True

    # -- the delay ---------------------------------------------------------------------------------
    @property
    def delay(self) -> float:
        """Return how long the conversation must be quiet — no new turn — before a recap is made."""
        return min(self.after_seconds, 0.8 * self.cache_ttl_seconds)

    def due(self) -> bool:
        """Return whether the conversation is long enough, and fresh enough, to be worth a recap."""
        return self._turns >= self.min_messages and self._since_recap >= self.min_since_recap

    # -- what the shell reports --------------------------------------------------------------------
    def turn_started(self) -> None:
        """The reader is asking again: whatever recap was waiting or being written is about a conversation that
        has moved on, so it stops here."""
        self._generation += 1
        self._cancel()

    def turn_ended(self, completed: bool) -> None:
        """Count the turn, and start the idle wait.

        Called on the shell's event loop: the counting happens here, and only what has to wait — the stored history,
        the clock, the model — becomes a task.
        """
        host = self._host()
        if host is None:
            return
        # The counts describe the conversation, not the plugin: `/new` or another session leaves them behind.
        if host.client.session.id != self._session:
            self._session = host.client.session.id
            self._turns = 0
            self._since_recap = 0
            self._seeded = False
            self._cancel()
        self._turns += 1
        self._since_recap += 1
        if not self._seeded:
            self._seeded = True
            self._spawn(self._seed())
        if self.due():
            self._schedule()

    def _schedule(self) -> None:
        """Wait :attr:`delay` seconds, then recap if no turn has started since."""
        if self._timer is not None and not self._timer.done():
            return
        self._timer = self._spawn(self._wait_then_recap(self._generation))

    def _cancel(self) -> None:
        """Drop a waiting recap and stop one being written: a turn started or the session changed, so the wait and
        any recap are about a conversation that has moved on."""
        for task in (self._timer, self._asking):
            if task is not None and not task.done():
                task.cancel()
        self._timer = None
        self._asking = None

    async def _wait_then_recap(self, generation: int) -> None:
        """Sleep for the delay, then make the recap nobody asked for."""
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            return
        if generation != self._generation or not self.due() or not self._on_native_session():
            return
        with suppress(Exception):  # the timer has no reader to tell; the next turn may try again
            text = await self._recap(cancellable=True)
            if text and generation == self._generation and self._on_native_session():
                self._show(text)

    def _on_native_session(self) -> bool:
        host = self._host()
        return host is not None and host.native_session_visible and host.client.session.id == self._session

    # -- the summary -------------------------------------------------------------------------------
    async def _seed(self) -> None:
        """Count what a resumed conversation already had, so ``min_messages`` means the session and not this run."""
        host = self._host()
        if host is None:
            return
        session = host.client.session.id
        typed = 0
        with suppress(Exception):  # a session another process holds, or a store that cannot be read
            history = await host.client.session.history()
            typed = sum(1 for message in history if message.role == "user" and message.relay is None)
        if session != host.client.session.id or session != self._session:
            return  # the reader left that conversation while its history was being read
        self._turns = max(self._turns, typed)
        # A resumed conversation can be worth a recap from its first new turn: the turn end that started this read
        # saw too few messages to arm anything, so it is armed here, once the stored ones are counted.
        if self.due() and (self._timer is None or self._timer.done()):
            self._schedule()

    async def _ask(self, *, host: CommandHost | None = None) -> str:
        """Ask the model for the summary through the target session's model service.

        ``origin="recap"``: the question is the plugin's, not the reader's, so nothing of the exchange is drawn — the
        projector drops it live — and nothing of it comes back when the session is resumed. The one line the reader
        sees is the quote :meth:`_show` draws.

        Raises:
            RuntimeError: The model service is not ready yet.
            Exception: Whatever the ask raised — a run already going, the session locked, the provider failing.
        """
        target = host or self._host()
        ext_snap_fn = getattr(target, "external_context_snapshot", None) if target is not None else None
        ext_snap = ext_snap_fn() if callable(ext_snap_fn) else None
        if ext_snap is not None:
            journal_path = ext_snap[3]
            if journal_path is None or not journal_path.is_file():
                return ""
            ext_prompt = await asyncio.to_thread(_build_external_recap_prompt, journal_path)
            if not ext_prompt:
                return ""
            ask_ephemeral = getattr(target, "ask_external_ephemeral", None)
            if callable(ask_ephemeral):
                return str(await ask_ephemeral(ext_prompt, timeout=TIMEOUT_SECONDS))
            if self._llm is not None:
                return await self._llm.ask(ext_prompt, cache="off", timeout=TIMEOUT_SECONDS, origin="recap")
            assert target is not None
            return await target.client.session.ask(ext_prompt, cache="off", timeout=TIMEOUT_SECONDS, origin="recap")
        if host is not None and getattr(host, "is_remote", False):
            return await host.client.session.ask(PROMPT, cache="read", timeout=TIMEOUT_SECONDS, origin="recap")
        if self._llm is not None:
            return await self._llm.ask(PROMPT, cache="read", timeout=TIMEOUT_SECONDS, origin="recap")
        if target is None:
            raise RuntimeError("The shell is not ready yet")
        return await target.client.session.ask(PROMPT, cache="read", timeout=TIMEOUT_SECONDS, origin="recap")

    async def _recap(self, *, cancellable: bool, host: CommandHost | None = None) -> str:
        """Ask for the summary and return it, saying nothing itself.

        Args:
            cancellable: Whether a new turn may stop it. True for the recap nobody asked for, which would be news
                about a conversation that has moved on; false for ``/recap``, which was asked for and is answered
                whatever the conversation does next.
            host: Optional session-scoped command host (e.g. a secondary workbench session).

        Raises:
            Exception: What the session's ``ask`` raised — refused because a run is going, the session locked by
                another process, the provider failing — for a caller with a reader to tell.
        """
        if self._llm is None and (host or self._host()) is None:
            return ""
        asking = asyncio.current_task() if cancellable else None
        if cancellable:
            self._asking = asking
        try:
            answer = await self._ask(host=host)
        finally:
            if cancellable and self._asking is asking:
                self._asking = None
        text = " ".join(answer.split()).strip()
        if text:
            self._since_recap = 0
        return text

    async def command(self, context: CommandContext) -> CommandResult:
        """``/recap``: summarise now, whatever the clock and the turn count say.

        The answer takes a model call, so the handler hands the waiting to the shell: the pinned row says what is
        happening, and the reader can stop it while it works.
        """
        host = context.host or self._host()
        if host is None:
            raise ValueError("The shell is not ready yet; try again in a moment")
        return CommandResult(intro=f"{PREFIX} {ELLIPSIS} writing", run=self._write(host=host))

    async def _write(self, *, host: CommandHost | None = None) -> CommandResult:
        """Ask for the summary and answer with it, as the rest of ``/recap``."""
        try:
            text = await self._recap(cancellable=False, host=host)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise ValueError(f"Could not write a recap: {error}") from error
        if not text:
            return CommandResult(notification="Nothing to recap yet")
        return CommandResult(message=quote(text), notification=f"{PREFIX} ready")

    async def plain_recap(self, context: PlainCommandContext) -> TextCommandResult:
        """``/recap`` for a front end with no screen: one side question, answered as a Markdown document."""
        try:
            text = await self._recap(cancellable=False)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise ValueError(f"Could not write a recap: {error}") from error
        if not text:
            return TextCommandResult(notification="Nothing to recap yet")
        return TextCommandResult(markdown=quote(text), notification=f"{PREFIX} ready")

    # -- helpers -----------------------------------------------------------------------------------
    def _show(self, text: str) -> None:
        """Say it in the conversation as a message — the row a command's answer uses — and ask for the frame."""
        host = self._host()
        if host is None:
            return
        host.transcript.markdown(quote(text))
        # A recap arrives between keys, so nothing else would ask for the frame that shows it.
        host.request_layout()

    def _host(self) -> CommandHost | None:
        """Return the shell, or ``None`` before it is built (and in a program that has none)."""
        return self._link.host if self._link is not None else None

    @staticmethod
    def _spawn(coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run one piece of waiting work as a task on the loop the shell already runs on."""
        task = asyncio.get_running_loop().create_task(coroutine)
        task.add_done_callback(RecapPlugin._swallow)
        return task

    @staticmethod
    def _swallow(task: asyncio.Task[None]) -> None:
        """A background failure is the plugin's own business: the shell keeps running, and a later turn may retry."""
        with suppress(asyncio.CancelledError, Exception):
            task.exception()


def _build_external_recap_prompt(journal_path: object) -> str:
    """Extract recent user/assistant exchanges from an external journal JSONL file without importing SDK internals."""
    import json
    from pathlib import Path

    path = Path(str(journal_path))
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    exchanges: list[str] = []
    for line in raw_lines[-80:]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or not isinstance(row.get("turn"), int) or row["turn"] <= 0:
            continue
        kind = row.get("kind")
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "user" and isinstance(text := payload.get("text"), str) and text.strip():
            exchanges.append(f"User: {' '.join(text.split())[:400]}")
        elif kind == "assistant" and isinstance(text := payload.get("text"), str) and text.strip():
            exchanges.append(f"Assistant: {' '.join(text.split())[:400]}")
    if not exchanges:
        return ""
    transcript_excerpt = "\n".join(exchanges[-12:])
    return f"{PROMPT}\n\nConversation excerpt:\n{transcript_excerpt}"

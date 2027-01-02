"""The background agent itself: one session, one broker connection, and the messages it answers.

It is not a new kind of agent. It is a session with nobody at the keyboard: the SDK client runs it, the broker
delivers what other sessions send, and every message becomes an ordinary relayed turn — stored in the session, and
answered with ``send_message`` if the model chooses to reply. :class:`Daemon` is the loop around that:

* one turn at a time, and up to :data:`MAX_WAITING` messages waiting behind it (the sender is told "busy" beyond
  that), because a model call is not something to run several of at once in one session;
* the daemon runs at its selected shell level (``full`` by default). At ``ask``, shell approvals go to a
  listening terminal through the broker, as do questions from the ``ask_user`` tool;
* a role, when ``spawn --system`` gave it one: the text is appended to the system prompt of every request, so one
  daemon can review and another can build without either being told its part in every message;
* a state file and a heartbeat, so ``daemon list`` can say what it is doing and whether it is still doing it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from zettcode.broker.choices import MAX_QUESTION_BODY, SHELL_APPROVAL_OPTIONS, Choice, ChoiceAnswer
from zettcode.error_text import may_pass
from zettcode.messaging.relayed import batch_size
from zettcode.sdk.events import ApprovalRequested, QuestionAsked
from zettcode.sdk.types import DIRECT_EMPTY, DIRECT_FAILED, IncomingMessage, Receipt

from .state import Record, Registry, State, TitleUpdate

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Callable, Mapping

    from zettcode.sdk.client import Client
    from zettcode.wire import BranchCache, SessionCache

#: Messages that may wait behind the turn in progress. Past this the daemon says its inbox is full, and the broker
#: keeps the message and offers it again when there is room, so a message is neither lost nor living somewhere nobody
#: looks. They are run together (see :meth:`Inbox.done`), so a long inbox is one turn, not one per message.
MAX_WAITING = 64

#: How many times a turn that failed in a way that may pass is tried again, and how long to wait before each try.
#: The retry continues the interrupted request; a failure that would fail again is not retried at all.
TURN_RETRIES = 3
RETRY_DELAYS = (1.0, 2.0, 4.0)

#: How often the heartbeat is rewritten. A reader calls the record dead when it is older than
#: :data:`~.state.STALE_SECONDS`, so a missed beat or two is tolerated.
BEAT_SECONDS = 5.0

#: How long a starting daemon waits for the session broker to connect and register its session before failing start.
BROKER_READY_SECONDS = 8.0

#: Exit statuses, as the daemon's own process reports them.
EXIT_OK = 0
EXIT_UNUSABLE = 2


def write_execution_result(
    path: str | Path, *, status: str, text: str, daemon_session_id: str, sender_id: str | None = None
) -> bool:
    """Write one direct turn's outcome to ``path`` atomically, once per launch.

    The file is written through a temporary file in the same directory and hard-linked into place, so a reader
    never sees a half-written result and an existing file is never replaced: a daemon writes its result once. Any
    OS error is swallowed and reported as ``False``, because a result file must never fail a turn.

    Args:
        path: Where to write the JSON result.
        status: ``"completed"`` or ``"failed"``.
        text: The answer, or the failure reason.
        daemon_session_id: The daemon's session id.
        sender_id: The session whose direct turn this is, so a reader can tell whose outcome it records.

    Returns:
        ``True`` when written; ``False`` when the file already existed or on any OS error.
    """
    target = Path(path)
    payload = {
        "status": status,
        "text": text,
        "daemon_session_id": daemon_session_id,
        "sender_id": sender_id,
        "finished_at": time.time(),
    }
    if target.exists():
        return False
    temp_name: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        # A hard link never replaces an existing name, so two writers racing for one launch cannot overwrite each
        # other's result: the loser's link fails and it reports that the result was already written.
        os.link(temp_name, target)
        return True
    except OSError:
        return False
    finally:
        if temp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)


class Inbox:
    """The messages a daemon has taken and not yet finished, in the order they arrived.

    The receiver the broker calls runs on the loop and must not block, so it never runs a turn itself: it starts one
    when nothing is running, and queues the message otherwise. The cap is what the sender's agent reads in the
    :class:`Receipt`, so it knows the daemon is busy rather than gone.
    """

    def __init__(self, start: Callable[[IncomingMessage], None], *, limit: int = MAX_WAITING) -> None:
        """Start with nothing running."""
        self._start = start
        self._limit = limit
        self._waiting: deque[IncomingMessage] = deque()
        self._busy = False

    @property
    def busy(self) -> bool:
        """Return whether a turn is running now."""
        return self._busy

    @property
    def waiting(self) -> int:
        """Return how many messages are waiting behind the one running."""
        return len(self._waiting)

    def offer(self, message: IncomingMessage) -> Receipt:
        """Take a message: start it now when nothing runs, hold it when there is room, say so when there is not."""
        if not self._busy:
            self._busy = True
            self._start(message)
            return Receipt(True, disposition="started")
        if len(self._waiting) < self._limit:
            self._waiting.append(message)
            return Receipt(True, disposition="queued")
        # ``busy`` tells the broker this will pass: it keeps the message and offers it again when there is room, so
        # the sender is not made to try again.
        return Receipt(
            False,
            f"this daemon already has {self._limit} messages waiting; try again when it is less busy",
            busy=True,
        )

    def done(self) -> IncomingMessage | None:
        """Close the turn that ended: return the next message to run, or ``None`` when the daemon is idle again.

        The messages that waited come back as one, in order (see :func:`~zettcode.messaging.relayed.batch_size`), so a daemon that
        was busy answers them in a single turn instead of one turn each; a chat window's message is always its own.
        """
        if self._waiting:
            count = batch_size(tuple(self._waiting))
            return IncomingMessage.merged([self._waiting.popleft() for _ in range(count)])
        self._busy = False
        return None


@dataclass(frozen=True, slots=True)
class Options:
    """What ``zettcode daemon run`` was asked to do.

    Attributes:
        workspace: The directory the session works in.
        token: The word the process that spawned it waits for.
        session: A stored session to continue, or ``None`` for a fresh one.
        model: The model to run on, or ``None`` for the first configured.
        effort: The reasoning level, or ``None`` for the model's own default.
        name: A label the reader gave this daemon, so ``daemon list`` says what it is for.
        title: What to call the session, when the reader named it at the start; ``None`` lets it name itself.
        permission: Native shell level (``deny``, ``ask``, ``safe``, or ``full``), Claude Code mode (``auto`` or
            ``deny``), Codex mode (``read-only`` or ``workspace-write``), or Antigravity CLI mode (``auto``).
        collaboration_mode: Independent mode passed to an external adapter.
        system_prompt: A role for this daemon, appended to the system prompt of every request it makes; ``None`` adds
            none. It is the process's, not the session's: `zettcode resume` opens the conversation without it.
        plugin_arguments: Values the plugin options parsed, by entry-point name.
    """

    workspace: Path
    token: str
    session: str | None = None
    model: str | None = None
    effort: str | None = None
    name: str | None = None
    title: str | None = None
    permission: str = "full"
    system_prompt: str | None = None
    plugin_arguments: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    plugin_state: dict[str, dict[str, object]] = field(default_factory=dict)
    #: The explicit broker-session attachment checked by ``spawn``, not storage lineage.
    parent_session_id: str | None = None
    #: Process-only override of the selected model's automatic compaction percentage.
    compact_percent: float | None = None
    harness: str = "zettcode"
    #: Settings restarts may only claim the stopped launch they intended to replace.
    expected_stopped_token: str | None = None
    expected_permission_revision: str | None = None
    collaboration_mode: Literal["default", "plan"] = "default"
    #: Where a direct turn's outcome is written, once per launch; ``None`` writes no result file.
    result_file: str | None = None


class Daemon:
    """One background agent, held by the process that runs it: its client, its record, its inbox and its log.

    ``serve`` is the whole life of the process: join the broker, say it is idle, answer messages until a signal
    arrives, and leave the record behind as a dead one on the way out (a ``kill`` asked for it to go, and then it is
    removed). Everything else here is one step of that.
    """

    def __init__(self, client: Client, options: Options) -> None:
        """Hold the session ``client`` runs, and the record its folder will hold."""
        self.client = client
        self.options = options
        self.record: Record = Registry().record(options.workspace, client.session.id, create=True)
        self.inbox = Inbox(self._start)
        self.stopping = asyncio.Event()
        #: When this process began, which is what the "for 8m" column counts from.
        self.started_at = time.time()
        self.work_started_at: float | None = None
        #: How often this process has asked the model for a title. A session the model cannot name is left unnamed
        #: rather than costing a call at the end of every turn.
        self._naming_attempts = 0
        # If state.json could not record the result, retry the acknowledgement, not the metadata write.
        self._title_result: TitleUpdate | None = None
        self._displaced: State | None = None
        #: When each running tool call began, by call id, so its end can say how long it took.
        self._calls: dict[str, float] = {}
        self._choice_task: asyncio.Task[ChoiceAnswer | None] | None = None
        self._approval_revoked = False
        self._permission_revision = ""

    # -- the life of the process -------------------------------------------------------------------
    def take(self, message: IncomingMessage) -> Receipt:
        """Take a message from the broker: refused at once when it carries pictures this model cannot read.

        The sender is told then and there, in words it can act on, rather than after a turn that was bound to fail.
        A daemon that has been asked to stop takes nothing: the turn would run while the client is being closed, and
        its first state write would put a heartbeat back after the stop took it away.
        """
        if self.stopping.is_set():
            return Receipt(False, "this daemon is stopping")
        if message.images:
            try:
                model = self.client.model
                readable = model.multimodal
                name = model.name
            except Exception:  # noqa: BLE001 - no model to ask is no model that reads pictures
                readable, name = False, "this session's model"
            if not readable:
                return Receipt(False, f"{name} does not accept pictures; send the text alone or choose another model")
        # Publish work under the same lock used to stop an idle daemon, before accepting the message.
        try:
            with self.record.editing(wait=0) as current:
                if current is None or not self._owns(current) or current.status == "stopping":
                    return Receipt(False, "this daemon is stopping or no longer owns its record")
                if current.status == "starting":
                    return Receipt(False, "this daemon is still starting", busy=True)
                if not self.inbox.busy:
                    self.record.save(replace(current, status="working", work_started_at=time.time()))
                receipt = self.inbox.offer(message)
        except OSError:
            return Receipt(False, "this daemon is updating its state; try again", busy=True)
        if receipt.accepted and self._choice_task is not None:
            # The SDK may already have more approval events queued for this turn. Do not reopen review
            # after an inbound message withdraws the first choice.
            self._approval_revoked = True
            self._withdraw_choice()
        return receipt

    def _owns(self, state: State) -> bool:
        return (
            state.token == self.options.token
            and state.pid == os.getpid()
            and state.session_id == self.client.session.id
        )

    def _owned(self, state: State | None) -> State:
        if state is None or not self._owns(state) or state.status == "stopping":
            raise OSError("this daemon no longer owns an active record")
        return state

    def _withdraw_choice(self) -> None:
        if self._choice_task is not None:
            # Discard even a result already received but not yet applied by the run.
            task, self._choice_task = self._choice_task, None
            task.cancel()

    async def _race_stopping(self, coro: Any) -> Any:
        """Await ``coro`` unless ``self.stopping`` fires first, cancelling ``coro`` cleanly on stop."""
        if self.stopping.is_set():
            coro.close()
            return False
        work = asyncio.ensure_future(coro)
        stop = asyncio.ensure_future(self.stopping.wait())
        try:
            done, _ = await asyncio.wait((work, stop), return_when=asyncio.FIRST_COMPLETED)
            if work in done:
                return work.result()
            return False
        finally:
            for task in (work, stop):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, stop, return_exceptions=True)

    async def _wait_broker_registered(self, timeout: float = BROKER_READY_SECONDS) -> tuple[bool, str]:
        """Wait until this daemon's session is connected and registered on the broker roster.

        Marking ``idle`` before the broker acknowledges ``op="session"`` races callers (such as ``dispatch_task`` or
        ``daemon spawn`` followed by ``send_message``) that immediately address the returned session id.
        """
        link = getattr(self.client, "_link", None)
        broker_client = getattr(link, "client", None)
        if broker_client is None:
            return True, ""
        started = (
            bool(broker_client.started)
            if hasattr(broker_client, "started")
            else bool(
                getattr(broker_client, "_supervisor", None) is not None
                or broker_client.connected
                or getattr(broker_client, "_pusher", None) is not None
            )
        )
        if not started:
            return True, ""
        deadline = time.monotonic() + max(0.0, timeout)
        while not self.stopping.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not broker_client.connected:
                connected = await self._race_stopping(broker_client.wait_connected(remaining))
                if self.stopping.is_set():
                    return False, ""
                if not connected:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
            registered = await self._race_stopping(broker_client.wait_registered(remaining))
            if self.stopping.is_set():
                return False, ""
            if registered:
                return True, ""
            if broker_client.conflict:
                return False, f"the session broker refused registration: {broker_client.conflict}"
            incompatible = (
                bool(broker_client.incompatible)
                if hasattr(broker_client, "incompatible")
                else bool(getattr(getattr(broker_client, "_finder", None), "incompatible", False))
            )
            if incompatible:
                return False, broker_client.last_error or "the session broker speaks an incompatible protocol"
            sleep_for = min(0.05, max(0.0, deadline - time.monotonic()))
            if sleep_for <= 0:
                break
            await self._race_stopping(asyncio.sleep(sleep_for))
        if self.stopping.is_set():
            return False, ""
        reason = (
            broker_client.conflict
            or broker_client.last_error
            or "the session broker did not register this daemon in time"
        )
        return False, reason

    async def serve(self) -> int:
        """Answer messages until the process is asked to stop; return the exit status."""
        _stop_on_signals(self.stopping)
        # Written before the connection is attempted: a start that fails after this point leaves a record the start
        # that made it can recognise as its own and remove, rather than a folder nobody can account for.
        ready = False
        try:
            await self.mark("starting")
            if not await self.client.join_sessions(self.take, direct=True):
                self.record.log("the session broker is switched off, so no session can reach this daemon")
                return EXIT_UNUSABLE
            from zettcode.sdk.errors import SessionLockedError

            try:
                await self.client.session._index_daemon(parent_session_id=self.options.parent_session_id)
            except (OSError, ValueError, SessionLockedError) as error:
                if self.options.parent_session_id is not None:
                    return _failed(str(error))
            registered, why = await self._wait_broker_registered()
            if self.stopping.is_set():
                return EXIT_OK
            if not registered:
                self.record.log(why)
                return _failed(why)
            await self.mark("idle")
            ready = True
        finally:
            if not ready:
                # Never restore a snapshot from before this launch took ownership.
                with contextlib.suppress(OSError), self.record.editing() as current:
                    if current is not None and current.token == self.options.token and not current.remove:
                        self.record.end_beat()
                        if self._displaced is not None:
                            self.record.save(self._displaced)
                        else:
                            self.record.remove()
        beating = asyncio.ensure_future(self._beat())
        try:
            await self.stopping.wait()
        finally:
            self.stopping.set()
            self._withdraw_choice()
            beating.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beating
            await self.mark("stopping")
            # The record goes with the process: a daemon that stopped cleanly is not an entry a reader has to clean
            # up, and the `kill` that asked it to stop waits for this rather than for a pid, which a zombie still
            # answers. Only a stop that asked for the record to go (``kill``) removes it. Any other end — a ``stop``, a
            # Ctrl-C, the machine shutting down — leaves it, as a dead one the reader can start again or delete: a
            # daemon someone set up on purpose has to still be there after a reboot.
            with self.record.editing() as current:
                if self._asked_to_remove(current):
                    self.record.remove()
                elif current is not None and current.token == self.options.token and current.pid == os.getpid():
                    self.record.end_beat()
        return EXIT_OK

    def _asked_to_remove(self, current: State | None) -> bool:
        """Return whether ``current`` carries a ``kill``'s ask, made of *this* process, to remove the record.

        The token and the pid are checked as for :meth:`_asked_to_keep`: a field left by an earlier start of the same
        session is not this process's ask.
        """
        return bool(
            current is not None
            and current.remove
            and current.token == self.options.token
            and current.pid == os.getpid()
        )

    def _asked_to_keep(self, current: State | None) -> bool:
        """Return whether ``current`` carries the ask to keep the record that was made of *this* process.

        A stop writes ``keep`` into the state before it signals, and every later write of this process carries it, so
        the daemon's last write cannot put it back: whatever status a turn that was already starting wrote over the
        stop's, the field survives it. What may not be believed is a field left in the folder by an earlier start of
        the same session (a daemon started again on a kept record finds it there; it is not this start's ask). The
        token is this start's own and the pid is this process's: the token alone
        names the state this process wrote, and the pid alone could be a stopped daemon's pid the system gave to the
        new one, so both have to say so.
        """
        return bool(
            current is not None and current.keep and current.token == self.options.token and current.pid == os.getpid()
        )

    # -- what it answers ---------------------------------------------------------------------------
    def _start(self, message: IncomingMessage) -> None:
        """Begin a turn, and keep the daemon busy until the last waiting message is done."""
        asyncio.ensure_future(self._answer(message))

    async def _answer(self, message: IncomingMessage) -> None:
        """Run one turn, then the next waiting message, and go idle when there is none.

        A message queued before the stop is not answered after it: the process is leaving, and the turn would run
        while the client is being closed.
        """
        if self.stopping.is_set():
            return
        try:
            await self._apply_requests()
            self.work_started_at = time.time()
            await self.mark("working")
            if self.stopping.is_set():
                return
            await self._turn(message)
            await self._name_it()
        finally:
            following = self.inbox.done()
            if following is not None:
                asyncio.ensure_future(self._answer(following))
            else:
                await self.mark("idle")

    async def _apply_requests(self) -> None:
        """Put a model or effort a reader asked for in force, then clear the request.

        ``daemon update --model/--effort`` writes the request into the record, so the reader does not have to reach
        this process; the beat tries it too, so a change lands without waiting for a message. The request is cleared
        once tried — a model this configuration does not have would otherwise be attempted at every turn — and why
        it could not be met is left in the record for ``daemon list`` to show. Clearing is by value: a request the
        reader replaced while this one was being applied is kept for the next try.
        """
        state = State.load(self.record.folder)
        if state is None or not self._owns(state) or state.status == "stopping":
            return
        if state.requested_model is None and state.requested_effort is None:
            return
        wanted_model, wanted_effort = state.requested_model, state.requested_effort
        failure: str | None = None
        try:
            if wanted_model is not None:
                self.client.use_model(wanted_model)
            if wanted_effort is not None:
                self.client.use_effort(wanted_effort)
        except Exception as error:  # noqa: BLE001 - a request that cannot be met leaves the daemon working
            failure = f"{type(error).__name__}: {error}"
            self.record.log(f"the requested model or effort could not be applied: {failure}")
        else:
            self.record.log(f"now running {self.client.model.name} · effort {self.client.effort}")

        def applied(current: State | None) -> State:
            base = self._owned(current)
            clears_model = base.requested_model == wanted_model
            clears_effort = base.requested_effort == wanted_effort
            model = self.client.model.name
            window, threshold = self._context_limits()
            return replace(
                base,
                requested_model=None if clears_model else base.requested_model,
                requested_effort=None if clears_effort else base.requested_effort,
                # A request the reader replaced while this one was being applied has not failed: the error is about
                # the request that was tried, so it is written only when that one is the one left in the record.
                requested_error=failure if clears_model and clears_effort else base.requested_error,
                model=model,
                effort=self.client.effort,
                context_tokens=base.context_tokens if (base.model, base.context_window) == (model, window) else None,
                context_window=window,
                compaction_max_tokens=threshold,
            )

        try:
            self.record.change(applied, wait=0)
        except OSError as error:
            self.record.log(f"the applied request could not be cleared: {error}")

    async def _turn(self, message: IncomingMessage) -> None:
        """Run one message, trying again when the failure may pass, and tell the sender if it still fails.

        A failure the provider may recover from — a timeout, a dropped connection, a rate limit, a server error —
        is tried again up to :data:`TURN_RETRIES` times. The retry continues the interrupted request rather than
        sending the prompt over: the library tells the model which tools were cut short and lets it decide, so a
        tool is never run twice on its own. A failure that would fail again is not retried. Either way the sender is
        told how the turn ended when it can be reached, so an agent that asked is not left waiting for an answer
        that will not come.
        """
        from zettcode.sdk.errors import RunError

        self._approval_revoked = False
        began = time.monotonic()
        text = " ".join(message.text.split())
        self.record.log(f"turn from {message.sender or message.sender_id[:8]} ({message.via}): {text[:120]}")
        why = ""
        answer: str | None = None
        succeeded = False
        for attempt in range(TURN_RETRIES + 1):
            try:
                if attempt == 0:
                    await self._once(message)
                else:
                    try:
                        if await self.client.session.resumable() is None:
                            # The conversation has nothing interrupted to pick up, so there is no request to
                            # continue; sending the prompt again is not what this loop does.
                            self.record.log("the turn is not retried: there is no interrupted request to continue")
                            break
                        answer = await self._resume()
                    except RunError:
                        # The continued request failed again: that is the turn failing, counted like any other.
                        raise
                    except Exception as error:  # noqa: BLE001 - the turn's own failure is what is reported
                        self.record.log(f"the turn could not be continued: {type(error).__name__}: {error}")
                        break
                succeeded = True
                break
            except RunError as error:
                why = str(error)
                retryable = error.retryable
            except Exception as error:  # noqa: BLE001 - a broken turn must not take the daemon down
                why = f"{type(error).__name__}: {error}"
                retryable = may_pass(error)
            self.record.log(f"the turn failed (attempt {attempt + 1} of {TURN_RETRIES + 1}): {why}")
            if not retryable:
                self.record.log("the turn is not retried: this failure would happen again")
                break
            if attempt == TURN_RETRIES:
                self.record.log(f"the turn failed after {TURN_RETRIES + 1} attempts")
                break
            await asyncio.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
        if not succeeded:
            reason = why or "the turn failed"
            if message.direct:
                self._write_result("failed", f"{DIRECT_FAILED}{reason}"[:500], message)
            await self._failed(message, reason)
            return
        self.record.log(f"turn finished in {time.monotonic() - began:.1f}s")
        if message.direct and answer is not None:
            # The first attempt answered the window itself; a continued one must do it too, or the window waits
            # for a turn that has already finished. Delivering it outside the retry loop keeps a send failure
            # from being taken for a turn failure and continued a second time.
            text = answer if answer.strip() else DIRECT_EMPTY
            self._write_result("completed", text, message)
            await self._tell(message, text, what="how the continued turn ended")

    async def _once(self, message: IncomingMessage) -> None:
        """Run the message once: as this session's own prompt when it is direct, and as a relayed turn otherwise."""
        if message.direct:
            await self._direct(message)
            return
        async with self.client.session.relay(message, on_approval=self._approve) as run:
            async for event in run:
                self._see(event)
                if isinstance(event, QuestionAsked):
                    await self._question(event)

    async def _resume(self) -> str:
        """Pick up the request that failed where it stopped, so nobody's prompt is sent a second time."""
        async with self.client.session.resume_stream(on_approval=self._approve) as run:
            async for event in run:
                self._see(event)
                if isinstance(event, QuestionAsked):
                    await self._question(event)
        return run.result.text if run.result is not None else ""

    async def _direct(self, message: IncomingMessage) -> None:
        """Run a chat window's text as this session's own prompt: nothing frames it, and the answer goes back to it.

        Nobody at a daemon reads its conversation as it runs, so the window is told how the turn ended: its answer, or
        that it ended without one.
        """
        async with self.client.session.prompt(
            message.text, images=message.images, on_approval=self._approve, relay=message
        ) as run:
            async for event in run:
                self._see(event)
                if isinstance(event, QuestionAsked):
                    await self._question(event)
        answer = run.result.text if run.result is not None else ""
        text = answer if answer.strip() else DIRECT_EMPTY
        self._write_result("completed", text, message)
        await self._tell(message, text, what="how the turn ended")

    async def _apply_live_permission(self, level: str) -> bool:
        """Apply a live shell permission upgrade (``safe`` or ``full``) without polluting session metadata.

        Verifies daemon record ownership under a non-blocking lock before persisting so a displaced launch can
        never overwrite a newer owner's permission. Fails closed and rolls back on any error.
        """
        if self.stopping.is_set():
            return False
        previous_level = self.options.permission
        try:
            self.client.use_permission(level, remember=False)
        except Exception as error:  # noqa: BLE001
            self.record.log(f"could not switch live shell permission to {level}: {error}")
            return False

        new_rev = str(uuid4())
        saved = False
        last_error: OSError | None = None
        for attempt in range(3):
            if self.stopping.is_set():
                break
            try:
                with self.record.editing(wait=0) as current:
                    if current is None or not self._owns(current) or current.status == "stopping":
                        self.stopping.set()
                        break
                    self.record.save(replace(current, permission=level, permission_revision=new_rev))
                    saved = True
                    break
            except OSError as error:
                last_error = error
                if attempt < 2:
                    await asyncio.sleep(0.05)
                    continue
        if not saved and last_error is not None:
            self.record.log(f"could not persist live shell permission {level} to daemon record: {last_error}")

        if not saved:
            with contextlib.suppress(Exception):
                self.client.use_permission(previous_level, remember=False)
            self.record.log(
                f"rolled back live shell permission upgrade to {level} (daemon record unavailable or unowned)"
            )
            return False

        self.options = replace(self.options, permission=level)
        self._permission_revision = new_rev
        return True

    async def _approve(self, event: ApprovalRequested) -> bool:
        """Offer the exact native shell call in the live inbox; supports one-shot or live permission upgrade."""
        if self._approval_revoked or self.stopping.is_set() or not event.command.strip():
            return False
        if self.options.permission == "full":
            return True
        if self.options.permission == "safe":
            agent = getattr(self.client, "_agent", None)
            runtime = getattr(agent, "runtime", None)
            policy = getattr(runtime, "policy", None)
            if policy is not None and policy.allows_unasked(event.command):
                return True
            return False
        if self.options.permission != "ask":
            return False
        # Quote each value losslessly, including whitespace and control characters. A relative directory
        # is resolved by the shell tool from this workspace; show both, not an unanchored relative path.
        body = f"Workspace: {json.dumps(str(self.client.workspace))}"
        if event.work_dir is not None:
            body += f"\nWorking directory argument: {json.dumps(event.work_dir)}"
        body += f"\nCommand (JSON string): {json.dumps(event.command)}"
        # The daemon owns the broker connection even when the approval came from its subagent. The SDK
        # still delivers the answer to the original tool call, with its original owner, exactly once.
        choice = Choice(
            self.client.session.id,
            str(uuid4()),
            "ZettCode: shell command",
            body,
            SHELL_APPROVAL_OPTIONS,
            approval=True,
        )
        if Choice.parse(choice.session_id, choice.line()) != choice:
            return False  # Never offer approval for a truncated scope.
        answer = await self._request_choice(choice, kind="approval")
        if type(answer) is not int:
            return False
        if answer == 1:
            return True
        if answer == 2:
            return await self._apply_live_permission("safe")
        if answer == 3:
            return await self._apply_live_permission("full")
        return False

    async def _question(self, event: QuestionAsked) -> None:
        """Ask through the existing session connection, without changing tool approval policy."""
        if event.answered:
            return
        if not 1 <= len(event.question) <= MAX_QUESTION_BODY:
            event.decline()
            return
        choice = Choice(
            event.session_id,
            str(uuid4()),
            "Question from ZettCode",
            event.question,
            event.options,
            allow_text=True,
            multiple=event.allow_multiple and bool(event.options),
        )
        if choice.options and Choice.parse(choice.session_id, choice.line()) is None:
            # The native tool can offer more or longer labels than the broker picker permits.
            # Keep all suggestions and the question intact if they fit in a text-only prompt.
            heading = "Suggested options (separate answers with commas):" if choice.multiple else "Suggested options:"
            body = "\n\n".join((event.question, heading + "\n" + "\n".join(choice.options)))
            choice = Choice(choice.session_id, choice.id, choice.title, body, (), allow_text=True)
        if Choice.parse(choice.session_id, choice.line()) is None:
            event.decline()
            return
        answer = await self._request_choice(choice, kind="question")
        if answer is None:
            event.decline()
        elif isinstance(answer, tuple):
            event.answer(", ".join(choice.options[index] for index in answer))
        else:
            event.answer(choice.options[answer] if isinstance(answer, int) else answer)

    async def _request_choice(self, choice: Choice, *, kind: str) -> ChoiceAnswer | None:
        link = self.client._link
        if link is None or self.stopping.is_set() or self._choice_task is not None:
            return None
        task = self._choice_task = asyncio.create_task(link.client.request_choice(choice))
        try:
            # Inbound withdrawal cancels the child alone. Cancellation of the run must still propagate.
            await asyncio.wait((task,))
            answer = None if task.cancelled() else task.result()
            if (
                self._choice_task is not task
                or self.stopping.is_set()
                or self.client._link is not link
                or not link.client.connected
            ):
                return None
            return answer
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except ValueError:
            self.record.log(f"native {kind} declined: the broker client rejected the choice")
            return None
        finally:
            if self._choice_task is task:
                self._choice_task = None

    async def _failed(self, message: IncomingMessage, why: str) -> None:
        """Tell the sender that its turn failed, so it is not left waiting for an answer that will not come.

        A sender with no session to answer — ``daemon prompt`` speaks as an external name — cannot be told; the
        reason is left in the log, which is the only place it can be read afterwards.
        """
        reason = f"{DIRECT_FAILED}{why}"[:500]
        # Every sender whose message was part of a merged turn is told, not only the first.
        for item in message.batch or (message,):
            await self._tell(item, reason, what=f"the turn failed: {why}")

    def _write_result(self, status: str, text: str, message: IncomingMessage) -> None:
        """Write a direct turn's outcome to the optional result file, never failing the turn for it.

        Only the session this worker was started for may close its task, so a result file without a parent session
        records nothing: a direct message from any other peer is that peer's turn, not this worker's task.
        """
        path = self.options.result_file
        if path is None:
            return
        parent = self.options.parent_session_id
        if parent is None:
            self.record.log(f"no execution result was written to {path}: the worker has no parent session")
            return
        if message.sender_id != parent:
            return
        try:
            written = write_execution_result(
                path,
                status=status,
                text=text,
                daemon_session_id=self.client.session.id,
                sender_id=message.sender_id,
            )
        except Exception as error:  # noqa: BLE001 - a result file must never fail a turn
            self.record.log(f"the execution result could not be written to {path}: {type(error).__name__}: {error}")
            return
        if not written:
            self.record.log(f"the execution result was not written to {path}: it already exists or failed")

    async def _tell(self, message: IncomingMessage, text: str, *, what: str) -> None:
        """Send a line back to the sender, and leave the fact in the log when there is nobody to receive it."""
        delivered = await self.client.send_back(message, text)
        if delivered is None:
            self.record.log(f"the sender could not be told {what}")

    async def _name_it(self) -> None:
        """Ask the model for a title from the first exchange, unless the session has one.

        A daemon has no reader to name its conversation, and what it is called is how the reader finds it again in
        ``/resume``; the record's title is the session's, so the next mark carries it. Naming is a nicety: a model
        that cannot name the session leaves it unnamed (twice is enough to try), and the turn is not failed for it.
        """
        if self._title() is not None or self._naming_attempts >= 2:
            return
        self._naming_attempts += 1
        try:
            await self.client.session.name_it()
        except Exception as error:  # noqa: BLE001 - a title is never worth failing a turn over
            self.record.log(f"the session could not be named: {type(error).__name__}: {error}")

    # -- what it says about itself -----------------------------------------------------------------
    async def mark(self, status: str) -> None:
        """Write the state file, so ``daemon list`` can say what this daemon is doing, and what it has spent.

        The heartbeat is touched here as well as on its own clock: the first state a reader can see is written with
        proof of life beside it, so a daemon is never listed as dead between its start and its first beat.

        Once the process has been asked to stop, the only state it writes is ``stopping``: whatever a task that was
        already running says after that would also beat, and a heartbeat written after the daemon took its own away
        reads as a daemon that is still there.
        """
        if self.stopping.is_set() and status != "stopping":
            return
        if status != "working":
            self.work_started_at = None
        elif self.work_started_at is None:
            self.work_started_at = time.time()
        report = getattr(self.client, "report_work", None)
        if report is not None:
            report(self.work_started_at)
        try:
            plugin_state = self.client._export_daemon_state()
        except Exception:
            self.stopping.set()
            self.record.end_beat()
            raise
        sent, made, context, cache_rate, session_cache, branch_cache, rate, calls = self._spend()
        window, threshold = self._context_limits()
        state = State(
            session_id=self.client.session.id,
            workspace=str(self.options.workspace),
            pid=os.getpid(),
            status=status,
            token=self.options.token,
            started_at=self.started_at,
            work_started_at=self.work_started_at,
            model=self.client.model.name,
            effort=self.client.effort,
            name=self.options.name,  # replaced inside the lock by the label the record already holds
            permission=self.options.permission,
            system_prompt=self.options.system_prompt,
            parent_session_id=self.options.parent_session_id,
            input_tokens=sent,
            output_tokens=made,
            output_rate=rate,
            requests=calls,
            context_tokens=context,
            context_window=window,
            compaction_max_tokens=threshold,
            cache_hit_rate=cache_rate,
            session_cache=session_cache,
            branch_cache=branch_cache,
            broker=self._connected(),
            plugin_arguments={key: dict(value) for key, value in self.options.plugin_arguments.items()} or None,
            plugin_state=plugin_state,
            live_title=True,
        )
        # The lock is tried, not waited for: this runs on the event loop, and a reader changing a label holds it for
        # a moment. A write that missed is made by the next mark — the turn did not fail for it.
        for attempt in range(3):
            if self.stopping.is_set() and status != "stopping":
                return
            if status == "idle" and self.inbox.busy:
                return  # A new turn was admitted during the retry; do not overwrite its state or clock.
            try:
                with self.record.editing(wait=0) as current:
                    if status == "starting":
                        expected = self.options.expected_stopped_token
                        if expected is not None and (current is None or current.token != expected or current.remove):
                            raise RuntimeError(
                                "the stopped daemon record was removed or replaced; refusing to restart it"
                            )
                        revision = self.options.expected_permission_revision
                        if revision is not None and (current is None or current.permission_revision != revision):
                            raise RuntimeError("another permission update replaced this one; refusing to restart")
                        if current is not None and (current.remove or self.record.is_live(current)):
                            raise RuntimeError("another launch or a kill owns the daemon record")
                        self._displaced = current
                        if current is not None:
                            current.save(self.record.startup_backup(self.options.token))
                            if current.permission_revision and not self._permission_revision:
                                self._permission_revision = current.permission_revision
                    elif status != "stopping" and self.stopping.is_set():
                        return
                    elif current is None or not self._owns(current):
                        self.stopping.set()
                        return
                    self.record.save(
                        replace(
                            state,
                            status=self._marked_status(status, state, current),
                            # Read under the lock, not before the retry sleep: a title request can land in between.
                            title=self._title(),
                            title_update=current.title_update
                            if current is not None and state.same_owner(current)
                            else None,
                            name=self._label(current),
                            requested_model=current.requested_model if current is not None else None,
                            requested_effort=current.requested_effort if current is not None else None,
                            requested_error=current.requested_error if current is not None else None,
                            keep=self._asked_to_keep(current),
                            permission_revision=(
                                self._permission_revision
                                or (
                                    current.permission_revision
                                    if current is not None and (status == "starting" or state.same_owner(current))
                                    else ""
                                )
                            ),
                            remove=self._asked_to_remove(current),
                        )
                    )
                    self.record.beat()
                return
            except OSError as error:
                if attempt == 2:
                    if status == "starting":
                        raise
                    self.record.log(f"the state file could not be written: {error}")
                    return
                await asyncio.sleep(0.02)

    def _marked_status(self, status: str, state: State, current: State | None) -> str:
        if current is not None and state.same_owner(current) and current.status == "stopping":
            return "stopping"
        return status

    def _spend(
        self,
    ) -> tuple[
        int | None,
        int | None,
        int | None,
        float | None,
        SessionCache | None,
        BranchCache | None,
        float | None,
        int | None,
    ]:
        """Return token totals, context, cache observations, the output rate and the model call count."""
        try:
            usage = self.client.usage
            context = self.client.measured_context_tokens
            cache_rate = getattr(self.client, "last_cache_hit_rate", None)
            session_cache = getattr(self.client, "session_cache", None)
            branch_cache = getattr(self.client, "branch_cache", None)
            rate = getattr(usage, "output_rate", None)
            calls = getattr(usage, "requests", None)
        except Exception:  # noqa: BLE001 - counters are a nicety beside the status a reader needs
            return None, None, None, None, None, None, None, None
        return usage.input_tokens, usage.output_tokens, context, cache_rate, session_cache, branch_cache, rate, calls

    def _context_limits(self) -> tuple[int | None, int | None]:
        """Read the active window and live policy, not the model's configured threshold."""
        try:
            window = self.client.model.context_window
        except Exception:  # noqa: BLE001 - an unreadable counter must not stop a state write
            window = None
        return window, getattr(self.client, "_compaction_max_tokens", None)

    def _connected(self) -> bool | None:
        """Return whether the session broker is reachable now, or ``None`` when the client cannot say."""
        try:
            return self.client.reachable
        except Exception:  # noqa: BLE001 - connectivity is a nicety beside the status a reader needs
            return None

    async def _note_connection(self) -> None:
        """Record a change in whether the session broker is reachable, so ``list`` shows a daemon nobody can reach.

        A broker this session cannot register with — another protocol, a refused token — leaves the process healthy
        and idle, which is indistinguishable from a reachable daemon in the record unless this is written down.
        """
        connected = self._connected()
        if connected is None:
            return
        current = State.load(self.record.folder)
        if current is None or not self._owns(current) or current.broker is connected:
            return
        try:
            self.record.change(lambda state: replace(self._owned(state), broker=connected), wait=0)
        except OSError as error:
            self.record.log(f"the connection could not be recorded: {error}")

    def _refresh_counters(self) -> None:
        """Rewrite the counters while a turn runs, so ``daemon list`` does not stay at the numbers from its start.

        The record is otherwise written when the status changes, which for one long turn is once at its start and
        once at its end; a turn that goes through several model calls would show zeros throughout. The beat calls
        this every five seconds, and it writes only when a number actually moved — the counters are as of the last
        completed model call, so they do not move between calls.

        Only the usage fields are written: the rest of the record belongs to ``mark`` and to a reader, and this
        runs beside a turn whose end will write its own status.
        """
        if not self.inbox.busy:
            return
        current = State.load(self.record.folder)
        if current is None or not self._owns(current):
            return
        sent, made, context, cache_rate, session_cache, branch_cache, rate, calls = self._spend()
        if all(value is None for value in (sent, made, context, cache_rate, session_cache, branch_cache, rate, calls)):
            # The client could not say what it spent; writing Nones over real numbers would make `list` lose them.
            return
        window, threshold = self._context_limits()
        if window is None:
            window, threshold = current.context_window, current.compaction_max_tokens
        if (
            current.input_tokens,
            current.output_tokens,
            current.context_tokens,
            current.context_window,
            current.compaction_max_tokens,
            current.cache_hit_rate,
            current.session_cache,
            current.branch_cache,
            current.output_rate,
            current.requests,
        ) == (sent, made, context, window, threshold, cache_rate, session_cache, branch_cache, rate, calls):
            return
        try:
            self.record.change(
                lambda fresh: replace(
                    self._owned(fresh),
                    input_tokens=sent,
                    output_tokens=made,
                    output_rate=rate,
                    requests=calls,
                    context_tokens=context,
                    context_window=window,
                    compaction_max_tokens=threshold,
                    cache_hit_rate=cache_rate,
                    session_cache=session_cache,
                    branch_cache=branch_cache,
                ),
                wait=0,
            )
        except OSError as error:
            self.record.log(f"the counters could not be written: {error}")

    async def _apply_title(self) -> None:
        """Apply a local metadata edit even during a turn, without going through the inbox or broker."""
        from zettcode.sdk.errors import SessionLockedError

        state = State.load(self.record.folder)
        if self.stopping.is_set() or state is None or state.title_update is None or state.title_update.done:
            return
        renamed = False
        try:
            with self.record.editing(wait=0) as current:
                if (
                    current is None
                    or current.token != self.options.token
                    or current.pid != os.getpid()
                    or current.session_id != self.client.session.id
                    or current.status not in ("idle", "working")
                ):
                    return
                request = current.title_update
                if request is None or request.done:
                    return
                result = self._title_result
                if result is None or result.id != request.id:
                    if time.monotonic() >= request.deadline:
                        return
                    try:
                        title = await self.client.session.rename(request.title)
                    except (OSError, ValueError, SessionLockedError) as error:
                        result = replace(request, done=True, error=str(error))
                    else:
                        renamed = True
                        result = replace(request, done=True, title=title)
                    self._title_result = result
                saved_title = result.title if result.error is None else current.title
                self.record.save(replace(current, title=saved_title, title_update=result))
                self._title_result = None
        except OSError as error:
            self.record.log(f"the title update could not be acknowledged: {error}")
        if renamed:
            # Re-describe the same broker session and work clock. Reconnect sends the latest description too.
            try:
                self.client.report_work(self.work_started_at)
            except Exception as error:  # noqa: BLE001 - publishing presence must not end the heartbeat
                self.record.log(f"the title could not be advertised to the broker: {error}")

    async def _beat(self) -> None:
        """Keep the heartbeat fresh and apply title edits, or model settings when between turns."""
        while not self.stopping.is_set():
            try:
                with self.record.editing(wait=0) as current:
                    if current is None or not self._owns(current):
                        self.stopping.set()
                        return
                    if current.status != "stopping":
                        self.record.beat()
            except OSError:
                pass  # Another writer holds the record briefly; try again on the next beat.
            await self._apply_title()
            if not self.inbox.busy:
                current = State.load(self.record.folder)
                if current is not None and current.token == self.options.token and current.status == "working":
                    await self.mark("idle")
                await self._apply_requests()
            else:
                self._refresh_counters()
            await self._note_connection()
            await asyncio.sleep(BEAT_SECONDS)

    def _title(self) -> str | None:
        """Return the session's title, or ``None`` when it has none or cannot be read."""
        try:
            return self.client.session.title
        except Exception:  # noqa: BLE001 - a title is never worth failing a turn over
            return None

    def _label(self, current: State | None) -> str | None:
        """Return this daemon's label: the one it was started with, or the one a reader set in the record since.

        ``daemon update --name`` writes the record of a running daemon too, so when the state read inside the lock
        is this daemon's own, its label is the answer; a record another run left behind is not.
        """
        if current is not None and current.session_id == self.client.session.id and current.token == self.options.token:
            return current.name
        return self.options.name

    def _see(self, event: Any) -> None:
        """Write the events worth knowing about: each tool with what it was for, one that failed, one that was slow."""
        from zettcode.sdk.events import ToolFinished, ToolStarted

        if isinstance(event, ToolStarted):
            self._calls[event.call_id] = time.monotonic()
            what = tool_detail(event.arguments)
            self.record.log(f"tool {event.name} · {what}" if what else f"tool {event.name}")
        elif isinstance(event, ToolFinished):
            began = self._calls.pop(event.call_id, None)
            took = time.monotonic() - began if began is not None else 0.0
            if event.skipped:
                self.record.log(f"tool {event.name} skipped: steering took over")
            elif not event.ok:
                reason = " ".join(event.output.split())[:200]
                self.record.log(f"tool {event.name} failed after {took:.1f}s: {reason}")
            elif took >= SLOW_TOOL_SECONDS:
                self.record.log(f"tool {event.name} finished in {took:.1f}s")


#: Arguments that say what a tool call is about, in the order they are looked for.
DETAIL_KEYS = ("command", "file_path", "path", "pattern", "query", "url", "group", "to", "name", "message")
DETAIL_WIDTH = 160
#: A tool that ends faster than this is not worth a second line; one that takes longer says so.
SLOW_TOOL_SECONDS = 5.0


def tool_detail(arguments: Mapping[str, object]) -> str:
    """Return one short line saying what a tool call is about: its command, file, pattern or recipient.

    ``tool bash`` alone tells a reader nothing; ``tool bash · git status`` does. A group a message goes to is shown as
    ``#name``, and a text is cut so a long prompt does not fill the log.
    """
    parts: list[str] = []
    for key in DETAIL_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            line = " ".join(value.split())
            parts.append(f"#{line.lstrip('#')}" if key == "group" else line)
            if len(parts) == 2 or key in ("command", "file_path", "path", "pattern", "query", "url"):
                break
    text = " → ".join(parts)
    return text if len(text) <= DETAIL_WIDTH else text[: DETAIL_WIDTH - 1] + "…"


async def serve(options: Options) -> int:
    """Run the daemon ``options`` describes until it is stopped, and return the exit status."""
    from zettcode.broker.protocol import SESSION_ID
    from zettcode.harness import HarnessUnavailable
    from zettcode.sdk.errors import ConfigurationError, SessionLockedError, SessionNotFoundError, WorkspaceConflictError
    from zettcode.sdk.harnesses import external_backends

    if options.parent_session_id == "self":
        # The literal belongs to `spawn`, which has the caller's shell marker. A process started here has no
        # caller to resolve, and "self" is a legal session id spelling, so it must not be taken as one.
        return _failed("--parent-session-id self is resolved by spawn; run needs an exact session id")
    if options.parent_session_id is not None and not SESSION_ID.fullmatch(options.parent_session_id):
        return _failed("--parent-session-id needs an exact session id")
    if backend := external_backends().get(options.harness):
        from .external import serve_external
        from .process import SpawnFailed, _check_external_options, _resume_harness

        try:
            _check_external_options(
                options.harness,
                backend.title,
                backend.descriptor.capabilities,
                options.permission,
                options.collaboration_mode,
                options.effort,
                options.compact_percent,
                options.plugin_arguments,
                options.plugin_state,
            )
            if options.session is not None:
                if not backend.descriptor.capabilities.resume:
                    raise SpawnFailed(f"{backend.title} does not support resuming daemons")
                saved = Registry().find(options.session)
                _resume_harness(
                    options.harness,
                    options.session,
                    saved.state if saved is not None else None,
                    workspace=options.workspace,
                )
        except SpawnFailed as error:
            return _failed(str(error))
        try:
            harness = backend.load()
        except HarnessUnavailable as error:
            return _failed(str(error))
        return await serve_external(options, harness)
    if options.harness != "zettcode":
        return _failed(f"unsupported daemon harness: {options.harness!r}")
    if options.permission == "auto":
        return _failed("--permission auto is only available for external harnesses that support it")
    if options.permission in ("read-only", "workspace-write"):
        return _failed(f"--permission {options.permission} requires an external harness that supports it")
    if options.collaboration_mode != "default":
        return _failed("--collaboration-mode requires an external harness that supports it")
    try:
        client = _client(options)
    except (ConfigurationError, SessionLockedError, SessionNotFoundError, WorkspaceConflictError) as error:
        return _failed(str(error))
    try:
        async with client:
            if options.session is not None:
                try:
                    await client.sessions.open(options.session)
                except (ConfigurationError, SessionNotFoundError, SessionLockedError) as error:
                    return _failed(str(error))
                if client.session.locked:
                    # `open` does not refuse a session another process holds: it selects it, to be read and not
                    # written. That is a fine thing for a reader and no thing at all for a daemon, whose every turn
                    # would fail on the first write while the daemon sat there listed as idle.
                    return _failed("this session is open in another ZettCode process, so a daemon cannot write to it")
            if options.parent_session_id == client.session.id:
                return _failed("a daemon cannot be its own parent session")
            if options.title:
                # The session this process holds, so the name is written where the daemon and `/resume` both read it.
                try:
                    await client.session.rename(options.title)
                except (OSError, ValueError, SessionLockedError) as error:
                    return _failed(str(error))
            return await Daemon(client, options).serve()
    except KeyboardInterrupt:
        return EXIT_OK


def _client(options: Options) -> Client:
    """Return the client a daemon runs on, with its own shell level and broker connection.

    These settings are the daemon's own, whatever the configuration says:

    * ``permission=options.permission`` — chosen when it was started. At ``ask`` the daemon requests
      one-shot approvals through the live inbox; at other levels it never uses the inbox for approvals.
    * ``sessions_enabled=True`` — being messaged is what a daemon is for; without the broker it can do nothing.
    * ``ask_user_enabled=True`` — questions go through the broker to the terminal inbox. Without a listener,
      the question is declined.
    * ``system_prompt=options.system_prompt`` — the role ``daemon spawn --system`` gave it, or nothing. It belongs to
      the process: a session resumed by hand runs with the usual prompt, which is why `daemon list` records it.
    * ``compact_percent=options.compact_percent`` — an optional process-only threshold; omitted uses the model's own.
    """
    from zettcode.engine.plugins.children import CHILD_STATE, validate_child_state
    from zettcode.engine.plugins.services import PLUGIN_CLI
    from zettcode.sdk.client import Client

    shared: dict[str, object] = {CHILD_STATE: validate_child_state(options.plugin_state)}
    if options.plugin_arguments:
        shared[PLUGIN_CLI] = options.plugin_arguments
    return Client(
        options.workspace,
        model=options.model,
        effort=options.effort,
        compact_percent=options.compact_percent,
        permission=options.permission,
        system_prompt=options.system_prompt,
        sessions_enabled=True,
        ask_user_enabled=True,
        shared=shared,
    )


def _failed(said: str) -> int:
    """Say why the daemon could not start, where the start that made it can read it."""
    import sys

    sys.stderr.write(f"zettcode daemon: {said}\n")
    sys.stderr.flush()
    return EXIT_UNUSABLE


def _stop_on_signals(stopping: asyncio.Event) -> None:
    """Stop on SIGTERM and SIGINT, on either platform."""
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGBREAK", None)):
        if number is None:
            continue
        try:
            loop.add_signal_handler(number, stopping.set)
        except (NotImplementedError, RuntimeError, ValueError):
            # Windows: no loop-level handlers for these. A plain handler still stops an idle daemon.
            with contextlib.suppress(ValueError, OSError, RuntimeError):
                signal.signal(number, lambda *_: stopping.set())

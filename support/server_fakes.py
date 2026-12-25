"""A stand-in for the SDK's client: the API is tested without a model, a provider, or a directory.

The doubles answer with the SDK's own value types (:class:`~zettcode.sdk.types.Usage`,
:class:`~zettcode.sdk.events.TextDelta`, ...), so what the server serializes in a test is what it serializes in
production. What they replace is the model call and the store: a run replays a prepared list of events, and the
session registry is a list in memory. A run also applies the approval handler to each request, as the SDK's run does
before it yields the event.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from zettcode.sdk.errors import SessionNotFoundError
from zettcode.sdk.events import AnyEvent, TextDelta
from zettcode.sdk.types import (
    Compaction,
    ContextReport,
    ContextShare,
    DayTotals,
    GlobalUsage,
    IncomingMessage,
    MentionInfo,
    Message,
    ModelCheck,
    ModelInfo,
    ModelTotals,
    RunResult,
    SessionInfo,
    SessionStatsInfo,
    SessionTotals,
    Totals,
    Usage,
    WorkspaceTotals,
    WorkspaceUsage,
)

WHEN = datetime(2026, 10, 18, 12, 0, tzinfo=timezone.utc)


class FakeRun:
    """One run: replays events, may raise, and can be closed from outside as a cancel would."""

    def __init__(
        self,
        events: Sequence[AnyEvent] = (),
        *,
        result: RunResult | None = None,
        error: BaseException | None = None,
        hold: asyncio.Event | None = None,
    ) -> None:
        self.events = list(events)
        self._result = result
        self.error = error
        self.hold = hold
        self.closed = False
        self.result: RunResult | None = None
        #: Set by the client when the run starts: the rule the request answered approvals with.
        self.on_approval: object | None = None

    def __aiter__(self) -> AsyncIterator[AnyEvent]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[AnyEvent]:
        for event in self.events:
            if self.closed:
                return
            await self._apply(event)
            yield event
        if self.hold is not None:
            await self.hold.wait()
        if self.error is not None:
            raise self.error
        if self.closed:
            return
        self.result = self._result or RunResult(text="done", session_id="session-1")

    async def _apply(self, event: AnyEvent) -> None:
        """Answer what the SDK's run answers before yielding: an approval, by the request's rule."""
        from zettcode.sdk.events import ApprovalRequested, QuestionAsked, _Reply

        if isinstance(event, (ApprovalRequested, QuestionAsked)) and not event.answered:
            # A real reply slot, so an endpoint can answer through the SDK's own methods.
            object.__setattr__(event, "_reply", _Reply(lambda outcome: None))
        if not isinstance(event, ApprovalRequested) or self.on_approval is None:
            return
        if not event.answered:
            object.__setattr__(event, "_reply", _Reply(lambda outcome: None))
        outcome = self.on_approval(event)  # type: ignore[operator]
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if outcome is not None and not event.answered:
            event.approve() if outcome else event.deny()

    async def aclose(self) -> None:
        self.closed = True
        if self.hold is not None:
            self.hold.set()


class FakeSession:
    """One conversation, with the parts of the SDK's session the endpoints touch."""

    def __init__(
        self,
        name: str = "session-1",
        title: str | None = "A conversation",
        *,
        mode: str = "general",
        bot_id: str | None = None,
    ) -> None:
        self.id = name
        self._title = title
        self.mode = mode
        self.bot_id = bot_id
        self.locked = False
        self.messages: list[Message] = [Message(role="user", text="hello")]
        self.compaction: Compaction | None = None
        self.report: ContextReport | None = ContextReport(
            window=200_000, used=1_000, measured_by="estimate", shares=(ContextShare("System", 500, 2),)
        )
        self.usage = Usage(input_tokens=10, output_tokens=2, requests=1)
        self.asked_side: list[str] = []
        #: The `(origin, watched)` each of those was asked with, exactly as the endpoint passed them: both HTTP
        #: side-question paths pass neither, which is the reader's origin and so a reopen may restore it.
        self.asked_side_with: list[tuple[str, bool | None]] = []
        self.asked_side_cache: list[str | None] = []
        self.steered: list[str] = []
        self.steering = True
        self.resume_info: object | None = None
        self.resume_options: dict[str, object] = {}
        self.named = 0

    @property
    def title(self) -> str | None:
        return self._title

    async def rename(self, title: str) -> str:
        self._title = title
        return title

    def set_mode(self, mode: str, *, bot_id: str | None = None, remember: bool = True) -> str:
        del remember
        self.mode = mode
        self.bot_id = bot_id
        return mode

    async def name_it(self, *, question: str | None = None) -> str | None:
        del question
        self.named += 1
        self._title = "Named by the model"
        return self._title

    async def export(self, path: object = None) -> Path:
        target = Path(str(path)) if path is not None else Path("zettcode-export.html")
        target.write_text("<html>the conversation</html>", encoding="utf-8")
        return target

    async def ask(
        self,
        question: str,
        *,
        timeout: float | None = None,
        cache: str | None = None,
        origin: str = "reader",
        watched: bool | None = None,
    ) -> str:
        self.asked_side.append(question)
        self.asked_side_with.append((origin, watched))
        self.asked_side_cache.append(cache)
        return f"about {question}"

    #: What the next streamed side question does; a test sets it to hold the answer open.
    side_hold: asyncio.Event | None = None

    def ask_stream(
        self,
        question: str,
        *,
        timeout: float | None = None,
        cache: str | None = None,
        origin: str = "reader",
        watched: bool | None = None,
    ) -> FakeRun:
        self.asked_side.append(question)
        self.asked_side_with.append((origin, watched))
        self.asked_side_cache.append(cache)
        return FakeRun(
            [TextDelta(self.id, "about "), TextDelta(self.id, question)],
            result=RunResult(text=f"about {question}", session_id=self.id),
            hold=self.side_hold,
        )

    def steer(self, message: str, *, images: object = (), mentions: bool = False) -> str | None:
        self.steered.append(message)
        self.steer_options = {"images": tuple(images), "mentions": mentions}  # type: ignore[call-overload]
        return message if self.steering else None

    def _steer_message(self, message: object) -> str | None:
        """Take a finished message, as the shell does with one another session sent; record the text it carries."""
        text = getattr(message, "text", "")
        self.steered.append(text)
        return text if self.steering else None

    def _steer_incoming(self, message: IncomingMessage) -> str | None:
        """Take a message another session sent, as the server does: record the framed text the model would read."""
        from zettcode.sdk.relay import relayed_of

        return self._steer_message(relayed_of(message).message())

    async def resumable(self) -> object | None:
        return self.resume_info

    def resume_stream(self, **options: object) -> FakeRun:
        self.resume_options = options
        return FakeRun([TextDelta("session-1", "resumed")], result=RunResult(text="resumed", session_id="session-1"))

    async def fork(self) -> FakeSession:
        return FakeSession("session-fork", self._title, mode=self.mode, bot_id=self.bot_id)

    async def compact(self) -> Compaction | None:
        return self.compaction

    async def context(self) -> ContextReport | None:
        return self.report

    async def history(self, *, full: bool = False) -> list[Message]:
        if full:
            return [*self.messages, Message(role="summary", text="an older summary")]
        return list(self.messages)


class FakeSessions:
    """The registry: a list in memory, with the SDK's four operations."""

    def __init__(self, client: FakeClient) -> None:
        self.client = client
        self.stored = [
            SessionInfo("session-1", "A conversation", WHEN, WHEN),
            SessionInfo("session-2", "Another one", WHEN, WHEN),
        ]
        #: Sessions another process has open, as the lock probe reports them.
        self.locked_elsewhere: set[str] = set()
        #: The ids probed with ``open_elsewhere`` and opened with ``open``, in order.
        self.elsewhere_checks: list[str] = []
        self.open_calls: list[str] = []

    async def list(self, *, limit: int = 20) -> list[SessionInfo]:
        return self.stored[:limit]

    def open_elsewhere(self, session_id: str, *, workspace: object = None) -> bool:
        """Return whether another process holds ``session_id``'s lock, recording the probe."""
        del workspace
        self.elsewhere_checks.append(session_id)
        return session_id in self.locked_elsewhere

    def new(self, *, mode: str = "general", bot_id: str | None = None) -> FakeSession:
        self.client.session = FakeSession("session-new", None, mode=mode, bot_id=bot_id)
        self.stored.insert(0, SessionInfo("session-new", None, WHEN, WHEN, mode=mode, bot_id=bot_id))
        return self.client.session

    async def open(self, session_id: str) -> FakeSession:
        self.open_calls.append(session_id)
        found = next((item for item in self.stored if item.id == session_id), None)
        if found is None:
            raise SessionNotFoundError(f"No session {session_id!r} in this workspace")
        self.client.session = FakeSession(
            session_id, found.title or "A conversation", mode=found.mode, bot_id=found.bot_id
        )
        return self.client.session


class FakeHarnesses:
    """The library of named harnesses, in memory: one installed entry and a download that can be previewed."""

    def __init__(self) -> None:
        from zettcode.sdk.types import HarnessEntry, HarnessPreview, HarnessRepository

        self.repository = HarnessRepository(
            "todos", "1.0.0", "Find TODOs.", ("list_todos",), ("__init__.py", "MANIFEST"), "", 2
        )
        first = HarnessEntry("todos", "acme/todos", "a" * 40, "ok", True, (self.repository,))
        self.preview = HarnessPreview(
            "add",
            "fresh",
            "acme/fresh",
            "b" * 40,
            "c" * 64,
            "1.0.0",
            "d",
            ("t",),
            (),
            ("__init__.py",),
            10,
            (),
            False,
            "Read it.",
            {"key": "/etc/hosts"},
        )
        self.items = [first]
        #: When set, a keep call refuses with these words, as the real library does; the fake checks nothing itself.
        self.refuse = ""
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    async def entries(self) -> list[Any]:
        """The cheap list, as the real library gives it: no file names and no state, only the count."""
        import dataclasses as _dc

        return [
            _dc.replace(item, state="", repositories=tuple(_dc.replace(repo, files=()) for repo in item.repositories))
            for item in self.items
        ]

    async def entry(self, name: str) -> Any:
        for item in self.items:
            if item.name == name:
                return item
        raise ValueError(f"There is no harness called `{name}` in the library (todos).")

    async def preview_add(self, source: str, *, name: str | None = None) -> Any:
        self.calls.append(("preview_add", (source, name)))
        return self.preview

    async def add(self, source: str, *, commit: str, digest: str, name: str | None = None) -> Any:
        self.calls.append(("add", (source, commit, digest, name)))
        if self.refuse:
            raise ValueError(self.refuse)
        from zettcode.sdk.types import HarnessEntry

        kept = HarnessEntry(name or "fresh", source, commit, "ok", False, ())
        self.items.append(kept)
        return kept

    async def preview_update(self, name: str, *, force: bool = False) -> Any:
        import dataclasses as _dc

        self.calls.append(("preview_update", (name, force)))
        return _dc.replace(self.preview, action="update", name=name, changes=("version: 1.0.0 -> 2.0.0",))

    async def update(
        self, name: str, *, commit: str, digest: str, force: bool = False, guard: Callable[[], None] | None = None
    ) -> Any:
        self.calls.append(("update", (name, commit, digest, force)))
        if guard is not None:
            guard()
        if self.refuse:
            raise ValueError(self.refuse)
        return self.items[0]

    async def fork(self, name: str, new: str) -> Any:
        from zettcode.sdk.types import HarnessEntry

        self.calls.append(("fork", (name, new)))
        copy = HarnessEntry(new, f"fork of {name}", "", "ok", False, ())
        self.items.append(copy)
        return copy

    async def remove(self, name: str, *, guard: Callable[[], None] | None = None) -> None:
        self.calls.append(("remove", (name,)))
        if guard is not None:
            guard()
        self.items = [item for item in self.items if item.name != name]


class FakeClient:
    """The client the endpoints talk to: models, settings, usage, sessions and one prepared run per prompt."""

    def __init__(self, *, runs: Sequence[FakeRun] = (), token: str = "") -> None:
        self.workspace = None
        self.models = (
            ModelInfo("gpt-5", "gpt-5", 400_000, True, ("low", "medium", "high"), active=True),
            ModelInfo("fast", "gpt-5-mini", 200_000, False, ("low", "medium")),
        )
        self.model = self.models[0]
        self.effort = "medium"
        self.efforts = ("low", "medium", "high")
        self.permission = "deny"
        self.permissions = ("deny", "ask", "safe", "full")
        self.harness = False
        self.usage = Usage(input_tokens=100, output_tokens=20, requests=2)
        self.session = FakeSession()
        self.sessions = FakeSessions(self)
        self.harnesses = FakeHarnesses()
        self.bot_roles: tuple[Any, ...] = ()
        self.runs = list(runs)
        self.asked: list[str] = []
        self.relayed: list[Any] = []
        self.sent: list[tuple[str, str, str]] = []
        #: The ``direct`` flag each entry of :attr:`sent` was delivered with, in the same order.
        self.sent_direct: list[bool] = []
        self.approvals: list[Any] = []
        self.prompt_options: list[dict[str, object]] = []
        self.self_choice: bool | None = None
        self.effective_self_compaction = False
        self.checks: list[ModelCheck] = [
            ModelCheck("gpt-5", "gpt-5", True, 0.4, "ok", 5, 1),
            ModelCheck("fast", "gpt-5-mini", False, 2.0, "401 Unauthorized"),
        ]
        self.doctor_timeout: float | None = None
        self.unwritten: str | None = None
        self.closed = False
        self.switched: list[tuple[str, bool]] = []
        self.added: list[dict[str, object]] = []
        self.updated: list[tuple[str | int, dict[str, object]]] = []
        self.removed: list[str | int] = []

    @property
    def plugins(self) -> object:
        from zettcode.engine.plugins.commands import (
            PlainCommand,
            PlainCommandContext,
            TextCommandResult,
            TurnCommandResult,
        )
        from zettcode.sdk.client import PluginReport
        from zettcode.sdk.types import PluginEntry

        def notes(context: PlainCommandContext) -> TextCommandResult:
            return TextCommandResult(markdown=f"# Notes\n\n{context.argument}".rstrip())

        def hello(context: PlainCommandContext) -> TextCommandResult:
            return TextCommandResult(message="hello", notification="said hello")

        def brief(context: PlainCommandContext) -> TurnCommandResult:
            return TurnCommandResult(prompt="the brief", shown="/brief", cache="read")

        return PluginReport(
            ("shell", "usage"),
            ("broken: no such module",),
            plain_commands=(
                PlainCommand("/notes", "read the notes", notes, when_busy="now"),
                PlainCommand("/hello", "say hello", hello),
                PlainCommand("/brief", "start a report", brief, when_busy="queue"),
            ),
            entries=(
                PluginEntry("shell", "shell", required=True),
                PluginEntry("usage", "usage", required=True),
                PluginEntry("acme", "zettcode-acme"),
                PluginEntry("quiet", "zettcode-quiet", enabled=False),
                PluginEntry("broken", "broken", failure="no such module"),
            ),
        )

    def set_plugin_enabled(self, name: str, enabled: bool) -> object:
        from zettcode.sdk.types import PluginEntry

        if name in ("shell", "usage"):
            raise ValueError(f"{name} is one the program cannot run without, so it cannot be switched off")
        if name not in ("zettcode-acme", "zettcode-quiet"):
            raise ValueError(f"No plugin is called {name!r}")
        self.switched.append((name, enabled))
        return PluginEntry(name, name, enabled=enabled)

    def use_model(self, name: str) -> ModelInfo:
        for model in self.models:
            if model.name == name:
                self.model = ModelInfo(
                    model.name, model.model, model.context_window, model.multimodal, model.efforts, active=True
                )
                return self.model
        raise ValueError(f"No model called {name!r}")

    def use_effort(self, name: str) -> str:
        if name not in self.efforts:
            raise ValueError(f"Unknown effort {name!r}")
        self.effort = name
        return name

    def use_permission(self, name: str, *, remember: bool = True) -> str:
        del remember
        name = "full" if name == "auto" else name  # the SDK takes the old name of `full` and answers with the new
        if name not in self.permissions:
            raise ValueError(f"Unknown permission {name!r}")
        self.permission = name
        return name

    def use_harness(self, on: bool) -> bool:
        self.harness = bool(on)
        return self.harness

    def use_compact_percent(self, percent: float) -> tuple[ModelInfo, str | None]:
        if not 0 < percent <= 100:
            raise ValueError("The compression share must be more than 0 and at most 100.")
        self.model = ModelInfo(
            self.model.name,
            self.model.model,
            self.model.context_window,
            self.model.multimodal,
            self.model.efforts,
            active=True,
            compact_percent=percent,
        )
        self.models = tuple(self.model if item.name == self.model.name else item for item in self.models)
        return self.model, self.unwritten

    def add_model(self, entry: Mapping[str, object]) -> ModelInfo:
        """Add an entry the way the SDK does: to the file and to this client, without moving the model in use."""
        self.added.append(dict(entry))
        name = str(entry.get("display_model") or entry["model"])
        model = ModelInfo(name, str(entry["model"]), 100_000, False, ("low", "medium"))
        self.models = (*self.models, model)
        return model

    def update_model(self, which: str | int, changes: Mapping[str, object]) -> ModelInfo:
        """Change one entry; the keys a test changes are the ones the fake keeps."""
        self.updated.append((which, dict(changes)))
        index = self._model_index(which)
        before = self.models[index]
        after = ModelInfo(
            str(changes.get("display_model", before.name)),
            before.model,
            int(changes.get("context_window", before.context_window)),  # type: ignore[arg-type]
            before.multimodal,
            before.efforts,
            active=before.active,
        )
        self.models = (*self.models[:index], after, *self.models[index + 1 :])
        if before.active:
            self.model = after
        return after

    def remove_model(self, which: str | int) -> ModelInfo:
        """Remove one entry and return the one a run would use afterwards, which only moves if it was the one removed."""
        self.removed.append(which)
        index = self._model_index(which)
        gone = self.models[index]
        self.models = tuple(model for place, model in enumerate(self.models) if place != index)
        if gone.active or gone.name == self.model.name:
            self.model = self.models[min(index, len(self.models) - 1)]
        return self.model

    def _model_index(self, which: str | int) -> int:
        if isinstance(which, int):
            return which
        return next(place for place, model in enumerate(self.models) if model.name == which)

    def prompt(self, text: str, **options: object) -> FakeRun:
        self.asked.append(text)
        self.approvals.append(options.get("on_approval"))
        self.prompt_options.append(dict(options))
        run = self.runs.pop(0) if self.runs else FakeRun([TextDelta("session-1", "hi")])
        run.on_approval = options.get("on_approval")
        return run

    async def send(
        self, to: str, text: str, *, direct: bool = False, mode: str = "steer", images: Sequence[Any] = ()
    ) -> Any:
        from zettcode.sdk.errors import SendError
        from zettcode.sdk.types import Delivered

        del images
        self.sent.append((to, text, mode))
        self.sent_direct.append(direct)
        if to == "nobody":
            raise SendError("not_found", "no session is called @nobody")
        return Delivered(to, "started", direct=direct)

    def relay(self, message: object, **options: object) -> FakeRun:
        self.relayed.append(message)
        run = self.runs.pop(0) if self.runs else FakeRun([TextDelta("session-1", "hi")])
        run.on_approval = options.get("on_approval")
        return run

    async def aclose(self) -> None:
        self.closed = True

    # -- what a terminal shows around the conversation -----------------------
    def mentions(self, query: str = "", *, limit: int = 50) -> tuple[MentionInfo, ...]:
        found = (
            MentionInfo("@src/cli.py", "file", "src/cli.py", "4.2 KB"),
            MentionInfo("@code-review", "skill", "code-review", "Review a change"),
        )
        return tuple(item for item in found if query.lower() in item.name.lower())[:limit]

    async def usage_ledger(self) -> WorkspaceUsage:
        tokens = Totals(
            requests=3,
            input_tokens=1800,
            output_tokens=180,
            cache_read_tokens=700,
            cache_write_tokens=90,
            duration_ns=3_000_000_000,
            reasoning_duration_ns=400_000_000,
            timed_output_tokens=150,
            timed_duration_ns=2_000_000_000,
            ttft_ns_sum=1_000_000_000,
            ttft_count=3,
        )
        day = DayTotals(
            date(2026, 10, 18),
            tokens,
            models=(ModelTotals("gpt-5", tokens),),
            workspaces=(("/tmp/fake-workspace", tokens),),
            hours=((12, 1980),),
        )
        return WorkspaceUsage(
            sessions=(
                SessionTotals(
                    "session-1",
                    "A conversation",
                    WHEN,
                    WHEN,
                    tokens,
                    ("gpt-5",),
                    entries=4,
                    workspace="/tmp/fake-workspace",
                    days=(day,),
                ),
            ),
            models=(ModelTotals("gpt-5", tokens),),
            days=(day,),
            total=tokens,
        )

    async def global_usage(self) -> GlobalUsage:
        usage = await self.usage_ledger()
        workspace = WorkspaceTotals(
            workspace="/tmp/fake-workspace",
            sessions=len(usage.sessions),
            started=WHEN,
            updated=WHEN,
            tokens=usage.total,
            models=("gpt-5",),
            model_totals=usage.models,
            days=usage.days,
        )
        return GlobalUsage(
            workspaces=(workspace,),
            sessions=usage.sessions,
            models=usage.models,
            days=usage.days,
            total=usage.total,
        )

    async def session_stats(self, session_ids: Sequence[str] | None = None) -> tuple[SessionStatsInfo, ...]:
        ids = list(session_ids) if session_ids is not None else [self.session.id]
        known = SessionStatsInfo(
            "session-1", entries=4, requests=2, input_tokens=1300, output_tokens=130, cache_read_tokens=600
        )
        return tuple(known if session_id == "session-1" else SessionStatsInfo(session_id) for session_id in ids)

    @property
    def self_compaction_choice(self) -> bool | None:
        return self.self_choice

    @property
    def self_compaction(self) -> bool:
        return self.effective_self_compaction if self.self_choice is None else self.self_choice

    def use_self_compaction(self, choice: bool | None) -> bool:
        self.self_choice = choice
        return self.self_compaction

    async def check_models(self, *, timeout: float = 30.0) -> tuple[ModelCheck, ...]:
        self.doctor_timeout = timeout
        return tuple(self.checks)

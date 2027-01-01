"""Session switching, restoration, and the background title.

Switching sessions replaces the visible history, restores the store's title,
and asks the agent to name a new session once, off the composer's critical path.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.app.errors import COMMAND_ERRORS
from zettcode.collector import collector_paused
from zettcode.daemon.external_usage import ExternalUsage
from zettcode.plugin_api.entries import Entry, ToolEntry
from zettcode.plugin_api.state import Activity
from zettcode.presenters.presenters import block_for
from zettcode.sdk.errors import SessionBusyError, SessionNotFoundError
from zettcode.sdk.external_session import ForegroundSession
from zettcode.sdk.types import StoredSession, Usage
from zettcode.tui import ELLIPSIS, SEPARATOR, Theme

from ..agent.conversation.external_replay import replay_external
from ..agent.conversation.replay import Replayed, replay
from ..agent.conversation.transcript import Transcript
from .foreground import saved_choice
from .shell import ShellState
from .widgets import LOCK_CAPTIONS, UPDATING_CAPTIONS, WELCOME

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.external_history import HistoryEvent
    from zettcode.sdk.types import ModelInfo


#: Seconds between the tries to take the lock of a session another process has open: long enough to cost
#: nothing, short enough that the session is the reader's within a moment of the other process letting go.
LOCK_POLL_SECONDS = 2.0
FOREGROUND_REPLAY_LIMIT = 200


@dataclass(frozen=True, slots=True)
class LoadedSession:
    """A stored session and the rows the terminal built from it, ready to install.

    Attributes:
        stored: What the engine read: the parsed file, its totals, title and model.
        replayed: The rows the terminal replayed it into, already measured.
    """

    stored: StoredSession
    replayed: Replayed


@dataclass(frozen=True, slots=True)
class ForegroundHistory:
    """A replayed journal prefix and the cursor strictly before it."""

    events: tuple[HistoryEvent, ...]
    older: int | None
    rows: list[Entry]
    anchors: dict[int | str, Entry]
    tasks: tuple[tuple[str, str], ...] = ()


class SessionMixin(ShellState):
    """Switch the active session and keep its title current."""

    #: The task that keeps trying to take the lock of a session another process has open.
    _lock_watch: asyncio.Task[None] | None
    #: Whether the reader has been told the session is read-only here, so that is said once.
    _lock_said: str | None

    # -- the lock on the session -------------------------------------------------------------------
    def _sync_lock(self) -> None:
        """Make the composer, the messaging and the watcher agree with who holds the active session's lock.

        A session another process has open is shown and not written to: the composer shows a lock and takes
        only commands, the session does not register with the broker (so nobody sends it a message it would
        turn into a write), and a task tries again every few seconds. Called wherever the active session may
        have changed: starting, resuming, forking, ``/new``.

        An upgrade in progress locks it too, and for a reason of its own: the code that would answer is being
        replaced. This is the one place that decides, so the watcher below and the upgrade's own end cannot
        disagree about it.
        """
        updating = self._updating
        held = self._foreground_choice is None and self.client.session.locked
        self.composer.lock_captions = UPDATING_CAPTIONS if updating else LOCK_CAPTIONS
        self.composer.locked = held or updating
        # The notice and the watcher are about a session another process holds: an upgrade locks the window for a
        # different reason, and saying "open in another process" then would be false.
        if not held:
            self._lock_said = None
            self._stop_lock_watch()
        else:
            if self._lock_said != self.client.session.id:
                self._lock_said = self.client.session.id
                self.transcript.notice(
                    "This session is open in another ZettCode process, so it is read-only here. "
                    "It unlocks by itself when that one lets go; /new starts a new session, "
                    "/fork carries this conversation into one."
                )
            self._start_lock_watch()
        self._sync_messaging()
        self.app.invalidate()

    def _start_lock_watch(self) -> None:
        """Begin trying to take the lock again, when there is a loop to try on."""
        if self._lock_watch is not None and not self._lock_watch.done():
            return
        try:
            self._lock_watch = asyncio.get_running_loop().create_task(self._watch_lock())
        except RuntimeError:
            self._lock_watch = None  # the command line builds the shell with no loop; starting it again starts this

    def _stop_lock_watch(self) -> None:
        """Stop trying: the session is ours, or another one is open."""
        watch, self._lock_watch = self._lock_watch, None
        if watch is not None and watch is not asyncio.current_task():
            watch.cancel()

    async def _watch_lock(self) -> None:
        """Try to take the lock until it is had, then load the session again: it moved while it was not ours."""
        session_id = self.client.session.id
        while self.client.session.locked and self.client.session.id == session_id:
            await asyncio.sleep(LOCK_POLL_SECONDS)
            if self._busy or self._updating or self.client.session.id != session_id:
                # Nothing is claimed while the window is taken: `_lock_taken` would refuse to reload it, and the
                # conversation read before the other process wrote to it would be the one left on screen. The next
                # poll claims it once there is nothing running.
                continue
            if self.client.session.retake():
                await self._lock_taken(session_id)
                return

    def _retry_lock(self) -> None:
        """Enter on a locked composer: try for the lock now, and say how it went."""
        if self._busy or self._updating:
            return
        if not self._visible_is_primary():
            self._retry_secondary_lock()
            return
        session_id = self.client.session.id
        if self.client.session.retake():
            self._task = asyncio.create_task(self._lock_taken(session_id))
        else:
            self.flash("still open in another ZettCode process", level="error")

    async def _lock_taken(self, session_id: str) -> None:
        """The other process let go: read the session again, so what it wrote is what is on screen, and say so.

        The conversation shown was read when the lock was not ours, and the process that had it has been
        writing to it since; typing into that would continue a conversation that is no longer there.
        """
        if self._busy or self._updating:
            return
        await self._switch_session(session_id)
        if self.client.session.id == session_id and not self.client.session.locked:
            self.transcript.notice("The other process has let go of this session; it is yours now.")
            self.app.invalidate()

    @property
    def session_title(self) -> str | None:
        """Return the active session's title (foreground external or native)."""
        if self._foreground_choice is not None:
            return self._session_title or self._foreground_draft_title
        return self.client.session.title

    def session_usage_snapshot(self) -> tuple[str | None, str, str, Usage | None]:
        """Return ``(session_id, title, model_name, live_usage)`` for the primary session."""
        if (choice := self._foreground_choice) is not None:
            fg_session = self._foreground_session
            fg_usage = self._foreground_usage
            live_usage = Usage(
                input_tokens=fg_usage.sent or 0,
                output_tokens=fg_usage.made or 0,
                cache_read_tokens=(fg_usage.cache.read_tokens if fg_usage.cache is not None else 0),
                seconds=fg_usage.seconds or 0.0,
                requests=fg_usage.requests or 0,
                cache_reported=fg_usage.cache is not None,
            )
            return (
                fg_session.id if fg_session is not None else None,
                self.session_title or choice.title,
                self._foreground_model or choice.model,
                live_usage,
            )
        active_model = self.client.model
        return (
            self.client.session.id,
            self.client.session.title or "",
            active_model.name if active_model is not None else "",
            self._usage,
        )

    def external_context_snapshot(self) -> tuple[str, str, Path, Path | None, ExternalUsage] | None:
        """Return ``(harness_title, model_label, workspace, journal_path, usage)`` for a foreground external session."""
        choice = self._foreground_choice
        if choice is None:
            return None
        fg = self._foreground_session
        model_label = self._foreground_model or choice.model
        journal_path = fg.journal_path if fg is not None else None
        return (choice.title, model_label, self.client.workspace, journal_path, self._foreground_usage)

    async def rename_session(self, title: str) -> str:
        """Name the active session and show it in the status line.

        Args:
            title: Name the user typed; the store rejects a blank or over-long
                one, which the command turns into a notice.

        Returns:
            The stored title, so the command can confirm it.
        """
        if self._foreground_choice is not None:
            from zettcode.presenters.text import terminal_safe
            from zettcode.sdk.external_session import rename_foreground_session

            cleaned = terminal_safe(title.strip())[:64]
            if not cleaned:
                raise ValueError("Session title must not be empty")
            if self._foreground_session is not None:
                cancel_ext_title = getattr(self._foreground_harness, "cancel_external_title_task", None)
                if callable(cancel_ext_title):
                    cancel_ext_title(self._foreground_session.id)
                if self._turn_running:
                    self._pending_external_renames[self._foreground_session.id] = (
                        self._foreground_session.workspace,
                        self._primary_session_key or "",
                        cleaned,
                    )
                else:
                    await asyncio.to_thread(
                        rename_foreground_session,
                        self._foreground_session.workspace,
                        self._foreground_session.id,
                        cleaned,
                    )
            else:
                self._foreground_draft_title = cleaned
            if self._visible_is_primary():
                self._session_title = cleaned
            if self._workbench is not None and self._primary_session_key is not None:
                primary = self._workbench.sessions.get(self._primary_session_key)
                if primary is not None:
                    primary.title = cleaned
            self._sync_messaging()
            self._invalidate_workbench()
            self.app.invalidate()
            return cleaned
        # No wait for the run slot: a title of the current conversation is a store write, which the SDK allows beside
        # a run (`Session.rename` checks only when the name would switch conversations).
        renamed = await self.client.session.rename(title)
        if self._visible_is_primary():
            self._session_title = renamed
        self._sync_messaging()
        self.app.invalidate()
        return renamed

    def select_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        """Switch to the session picked in the panel, and close the panel.

        Resuming reads and rebuilds a whole session, which on a long one is a
        noticeable part of a second; it runs behind the interface rather than in
        front of it, as a command does, so the panel closes at once and the status
        line says what is happening while the rows are made.
        """
        if self._busy or self._updating:
            return  # a request or an earlier resume is already in flight
        # Close the panel first: the toast is its own screen, and closing it
        # instead of the panel would leave the picker on top.
        self.close_page()
        self._task = asyncio.create_task(self._switch_session(session_id, allow_foreground=allow_foreground))

    async def _switch_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        """Resume a session as a task, holding the busy flag the way a command does."""
        self._activity = Activity.RUNNING
        self._note = f"resume {ELLIPSIS}"
        self._set_busy(True)
        self.app.invalidate()
        try:
            await self.resume_session(session_id, allow_foreground=allow_foreground)
        except COMMAND_ERRORS + (OSError,) as error:
            self.transcript.error(str(error))
        else:
            self.notify(f"using session {session_id[:8]}", level="success")
        finally:
            self._set_busy(False)
            self._activity = Activity.READY
            self._note = None
            self.app.invalidate()
            self._start_next_command()

    def _existing_secondary_session(self, session_id: str):
        """Return an open secondary entry holding ``session_id``, so a primary resume can route to it."""
        workbench = self._workbench
        if workbench is None:
            return None
        return next(
            (
                item
                for item in workbench.sessions.values()
                if not item.is_primary_local and item.session_id == session_id
            ),
            None,
        )

    async def resume_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        """Restore a session without holding the event loop for the work.

        The reading, the parsing, and the building of rows — and the first
        measuring of those rows at the width the view has now — happen on a worker
        thread; what is left for the loop is the assignment that makes the result
        the visible conversation. While it runs the interface keeps drawing and
        taking keys, which a resume that parsed the file in the handler did not.
        """
        if self._foreground_choice is not None and not allow_foreground:
            raise ValueError(f"Use /resume or /new to leave the {self._foreground_choice.title} conversation.")
        if (existing := self._existing_secondary_session(session_id)) is not None:
            if existing.status == "unloaded":
                await self._workbench_activate(existing.key)
            else:
                self._switch_active_view(existing)
            return
        if allow_foreground:
            try:
                session, history, status = await asyncio.to_thread(self._load_foreground, session_id)
            except SessionNotFoundError:
                pass  # not an interactive external ID; the native store can still resolve it
            else:
                if self.client.busy:
                    raise SessionBusyError("A run is already in progress on this client")
                await self._stop_primary_side_answer()
                self._install_foreground(session, history, status)
                return
        stored = await asyncio.to_thread(self._load_session, session_id)
        await self._stop_primary_side_answer()
        self._install_session(stored)

    _foreground_history: ForegroundHistory | None = None
    _foreground_history_task: asyncio.Task[None] | None = None

    def _load_foreground(
        self, session_id: str
    ) -> tuple[ForegroundSession, ForegroundHistory, tuple[ExternalUsage, str | None, str | None]]:
        try:
            session = ForegroundSession.read(self.client.workspace, session_id)
        except SessionNotFoundError:
            session = ForegroundSession.adopt_daemon(self.client.workspace, session_id)
        return session, self._read_foreground_page(session), session.saved_status()

    def _read_foreground_page(
        self, session: ForegroundSession, history: ForegroundHistory | None = None
    ) -> ForegroundHistory:
        page = session.history(before=history.older if history else None, limit=FOREGROUND_REPLAY_LIMIT)
        events = page.events + history.events if history is not None else page.events
        live = self._primary_transcript
        # A loaded page stays visible; the normal display cap still applies to the live suffix.
        rows = Transcript(
            renderers=live.renderers,
            presenters=live.presenters,
            max_entries=len(events) + 1,
            workspace=self.client.workspace,
        )
        if page.older is not None:
            rows.notice("Scroll up at the top to load older events.")
        anchors: dict[int | str, Entry] = {}
        latest_tasks: tuple[tuple[str, str], ...] = ()

        def capture_plan(items: tuple[tuple[str, str], ...]) -> None:
            nonlocal latest_tasks
            latest_tasks = items

        replay_external(
            rows,
            events,
            harness=session.harness,
            has_older=page.older is not None,
            anchors=anchors,
            on_plan=capture_plan,
        )
        return ForegroundHistory(events, page.older, rows.entries, anchors, latest_tasks)

    def _load_older_foreground(self) -> None:
        if not self._visible_is_primary():
            self._load_older_secondary_external()
            return
        session, history = self._foreground_session, self._foreground_history
        if session is not None and history is not None and history.older is not None:
            if self._foreground_history_task is None:
                self._foreground_history_task = asyncio.create_task(self._prepend_foreground(session, history))

    def _cancel_foreground_history(self) -> asyncio.Task[None] | None:
        task, self._foreground_history_task = self._foreground_history_task, None
        if task is not None:
            task.cancel()
        return task

    def _leave_foreground(self) -> None:
        self._cancel_foreground_history()
        self._foreground_history = None
        self._foreground_session = None
        self._foreground_draft_title = None
        self._foreground_retry_text = None
        self._foreground_usage = ExternalUsage(complete=True)
        self._foreground_tasks = ()
        self._foreground_model = self._foreground_effort = None
        self._foreground_effort_levels = ()
        self._staged_foreground_switch = None
        self._foreground_choice = None
        self._foreground_workspace_write = False
        self._foreground_collaboration = "default"
        if self._visible_is_primary():
            self._session_title = self.client.session.title

    def _reset_foreground_draft(self) -> None:
        """Leave any foreground conversation and make the primary an unbound draft session."""
        self._leave_foreground()
        self._harness_draft = True
        self._sync_messaging()
        self.composer._hits = None
        self._refresh_completions()
        self._start_model_discovery(retry=True)

    async def _prepend_foreground(self, session: ForegroundSession, previous: ForegroundHistory) -> None:
        try:
            history = await asyncio.to_thread(self._read_foreground_page, session, previous)
            if self._foreground_history is not previous or not self._visible_is_primary():
                return
            view = self.view
            source, width = view.transcript_source, view.line_width
            top = view.top
            old = source.entry_at(top, width)
            start = source.entry_start(old, width) if old is not None else None
            # A placeholder tool result can move to its real call on the older page.
            expanded = {row.call_id for row in previous.rows if isinstance(row, ToolEntry) and row.expanded}
            for row in history.rows:
                if isinstance(row, ToolEntry) and row.call_id in expanded:
                    row.expanded = True
            target = old
            if old is not None and any(old is row for row in previous.rows):
                target = next(
                    (
                        history.anchors[key]
                        for key, row in previous.anchors.items()
                        if row is old and key in history.anchors
                    ),
                    None,
                )
                if target is None:
                    # The older-page hint (or a now-merged row) is not a useful anchor.
                    target = next((history.anchors[key] for key in previous.anchors if key in history.anchors), None)
            follow_tail = view.follow_tail and top > 0
            view.clear_selection()
            self._primary_transcript.replace_history(history.rows)
            self._foreground_history = history
            if not follow_tail:
                new_start = source.entry_start(target, width) if target is not None else None
                view.scroll_to(0 if new_start is None else new_start + max(0, top - (start or 0)))
            self.app.request_layout()
        except COMMAND_ERRORS + (OSError,) as error:
            if self._foreground_history is previous and self._visible_is_primary():
                self.flash(str(error), level="error")
        finally:
            if self._foreground_history_task is asyncio.current_task():
                self._foreground_history_task = None

    def restore_foreground(self, session: ForegroundSession) -> None:
        """Restore a CLI-resolved binding without scheduling work or loading its adapter."""
        self._install_foreground(session, self._read_foreground_page(session), session.saved_status())

    def _sync_hidden_primary_state(self, *, title: str | None, usage: Usage) -> None:
        """Update the primary workbench entry when its session changed while a secondary is on screen."""
        primary = self._primary_session_state()
        if primary is None:
            return
        primary.title = title or primary.title
        primary.usage = usage
        primary.scroll_top = 0
        primary.follow_tail = True
        primary.side_answer = None
        primary.locked = self.client.session.locked

    def _return_hidden_primary_follow_ups(self) -> None:
        """Give the hidden primary's held follow-ups back to its draft, without touching the visible secondary."""
        primary = self._primary_session_state()
        if primary is None or not primary.follow_ups:
            return
        texts = [item.text for item in primary.follow_ups]
        primary.follow_ups.clear()
        primary.follow_up_selected = None
        primary.editing_slot = None
        restored = "\n\n".join(texts)
        primary.draft = f"{primary.draft}\n\n{restored}" if primary.draft.strip() else restored
        noun = "held follow-up" if len(texts) == 1 else "held follow-ups"
        self._primary_transcript.notice(f"{len(texts)} {noun} {'is' if len(texts) == 1 else 'are'} back in the draft")

    def _install_foreground(
        self,
        session: ForegroundSession,
        history: ForegroundHistory,
        status: tuple[ExternalUsage, str | None, str | None],
    ) -> None:
        from zettcode.sdk.external_effort import adapt_effort_options, canonical_effort_name
        from zettcode.sdk.harness_cache import cached_model_efforts

        choice = saved_choice(session.harness, session.model)
        self._clear_primary_side_answer()
        self._cancel_foreground_history()
        if self._foreground_catalog is None:
            self._foreground_catalog = self._foreground_harness.static_choices()
        self._foreground_session = session
        self._foreground_draft_title = None
        self._foreground_retry_text = None
        raw_usage, raw_model, raw_effort = status
        self._foreground_usage = raw_usage
        self._foreground_model = raw_model
        self._foreground_effort = canonical_effort_name(raw_effort) if raw_effort else None
        cached_eff = cached_model_efforts(session.harness, session.model, self.client.workspace)
        self._foreground_effort_levels = adapt_effort_options(cached_eff).levels if cached_eff is not None else ()
        self._staged_foreground_switch = None
        self._foreground_tasks = history.tasks
        self._foreground_history = history
        self._foreground_choice = choice
        self._foreground_workspace_write = session.workspace_write
        self._foreground_collaboration = session.collaboration_mode
        self._harness_draft = False
        primary_visible = self._visible_is_primary()
        transcript = self._primary_transcript
        transcript.clear()
        transcript.replace_history(history.rows)
        if not transcript.entries:
            transcript.notice(f"{choice.title} session {session.id[:8]} has no recorded turns.")
        title = session.saved_title() or choice.title
        usage = Usage()
        if primary_visible:
            self._session_title = title
            self._usage = usage
            self.composer._hits = None
            self._refresh_completions()
            self.view.follow_tail = True
            self.view.clear_selection()
            self._sync_lock()
            self._refresh_tasks()
            self._return_follow_ups_to_draft()
            self._sync_primary_workbench(title=title, usage=usage)
        else:
            self._sync_primary_workbench(title=title, usage=usage)
            self._sync_hidden_primary_state(title=title, usage=usage)
            self._return_hidden_primary_follow_ups()
            self._refresh_tasks()
        self.app.request_layout()

    @property
    def draft(self) -> str:
        """Return composer text for a plugin operation."""
        if not self._visible_is_primary() and (primary := self._primary_session_state()) is not None:
            return primary.draft
        return self.composer.text

    def set_draft(self, text: str) -> None:
        """Replace the draft without sending a request."""
        if not self._visible_is_primary() and (primary := self._primary_session_state()) is not None:
            # A secondary is on screen: the primary's own draft is what the operation meant, and the visible
            # composer belongs to the other conversation.
            primary.draft = text
            return
        self.composer.set_text(text)

    def run_operation(self, label: str, operation: Callable[[], Awaitable[None] | None]) -> None:
        """Take the shell's slot before scheduling a panel operation; refuse it without closing the panel."""
        if self._updating:
            self.notify("Updating ZettCode. Try again when the update finishes.")
            return
        if self._busy or self.client.busy:
            self.notify(f"Cannot {label} while busy. Try again when the current work ends.")
            return
        self._activity = Activity.RUNNING
        self._note = f"{label} {ELLIPSIS}"
        self._set_busy(True)
        self.close_page()
        self._task = asyncio.create_task(self._run_operation(operation))
        # Cancelling a task before its first step never enters its coroutine's finally block.
        self._task.add_done_callback(self._operation_done)
        self.app.invalidate()

    def _operation_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled() and self._task is task and self._busy:
            self._finish_operation(completed=False)

    async def _run_operation(self, operation: Callable[[], Awaitable[None] | None]) -> None:
        completed = False
        try:
            work = operation()
            if work is not None:
                await work
            completed = True
        except COMMAND_ERRORS + (OSError,) as error:
            self.transcript.error(self._refused_line(error))
        finally:
            self._finish_operation(completed=completed)

    def _finish_operation(self, *, completed: bool) -> None:
        self._set_busy(False)
        self._activity = Activity.READY
        self._note = None
        self.app.invalidate()
        # A panel operation runs no turn and must not silently send waiting prompts.
        if completed and self._follow_ups:
            self._follow_ups_held = True
        if completed or self._pending:
            self._start_next_command()

    async def fork_session(self) -> str:
        """Carry this conversation into a new session, behind the interface.

        Writing the copy is file work over everything the conversation carries, so it
        runs on a worker like a resume does, under the same busy flag: the reader keeps
        their keys, another command is refused, and the status line says what is
        happening while the fork is written. The new session is then installed the way
        a resumed one is, so being in a fork is like being in anything else.
        """
        # The session being left, named before it is left: the notice says where the
        # reader came from, which is only knowable here.
        if not self._busy:
            # As for a rename: wait for a run the shell did not start, never for one of its own.
            await self._wait_for_client()
        previous_id, previous_title = self.client.session.id, self.client.session.title
        self._activity = Activity.RUNNING
        self._note = f"fork {ELLIPSIS}"
        self._set_busy(True)
        self.app.invalidate()
        try:
            await self._stop_primary_side_answer()
            forked = await self.client.session.fork()
            loaded = await asyncio.to_thread(self._load_session, forked.id)
        finally:
            self._set_busy(False)
            self._activity = Activity.READY
            self._note = None
            self.app.invalidate()
        self._install_session(loaded)
        # After the install, never before: installing replaces every entry with the
        # fork's own rows, so a line written first would be wiped by the very thing it
        # is there to describe.
        stored = loaded.stored
        self._primary_transcript.notice(
            fork_notice(stored.id, stored.title, previous_id, previous_title, self.client.workspace)
        )
        return stored.id

    def restore_session(self, session_id: str, *, window: Callable[[], tuple[int, Theme]] | None = None) -> None:
        """Replace the visible history with the chosen persisted branch.

        The same two steps :meth:`resume_session` takes, run where the caller is:
        the command line calls this on its own worker thread, before the interface
        has a loop to hold up.

        Args:
            session_id: The session to restore.
            window: Where the rows will be drawn — the width and the palette — when
                this view is not laid out yet, which is the case on the command
                line: the real tree is built behind a frame painted by another
                app, so ``self.view`` has no size to measure at. It is a function,
                called once the file has been read, because the terminal's size and
                the palette it asked for are settled by then and may not have been
                when the call was made.
        """
        self._install_session(self._load_session(session_id, window=window))

    def _load_session(self, session_id: str, *, window: Callable[[], tuple[int, Theme]] | None = None) -> LoadedSession:
        """Read a session and prepare its rows, changing nothing the shell shows.

        Safe to run on a worker thread: the rows live in a transcript of their own
        until they are installed, so nothing here is visible to the loop. The
        blocks are measured now, at the width and palette they will be drawn in, so
        the loop's first look at them is a cache hit; a window that has since
        changed size simply misses and measures again, as it would have.

        A view that is not laid out reports a width of one column, and measuring
        every row at one column is the most expensive thing the transcript can be
        asked and is no use to anyone: it is what this did before it was told where
        the rows would go, and the first frame then measured them all again.
        """
        with collector_paused():
            stored = self.client.sessions.read_blocking(session_id)
            transcript = self._primary_transcript
            replayed = replay(
                stored.records,
                renderers=transcript.renderers,
                presenters=transcript.presenters,
                frame=transcript.frame,
                max_entries=transcript.max_entries,
                workspace=self.client.workspace,
            )
            rows = replayed.transcript
            width, theme = window() if window is not None else (self.view.line_width, self.view.theme)
            for entry in rows.entries:
                block_for(entry, width, theme, rows.frame, presenters=rows.presenters).count(width)
        return LoadedSession(stored, replayed)

    def _install_session(self, loaded: LoadedSession) -> None:
        """Make a loaded session the visible one, or update the hidden primary if a secondary is on screen."""
        if (existing := self._existing_secondary_session(loaded.stored.id)) is not None:
            if existing.status == "unloaded":
                self._request_activate(existing.key)
            else:
                self._switch_active_view(existing)
            return
        previous = self.model
        previous_effort = self.client.effort
        self.client.sessions.install(loaded.stored)
        primary_visible = self._visible_is_primary()
        transcript = self._primary_transcript
        self._clear_primary_side_answer()
        transcript.replace(loaded.replayed.transcript.entries)
        if self._foreground_choice is not None:
            self._leave_foreground()
            if primary_visible:
                self.composer._hits = None
        self._harness_draft = False
        if not transcript.entries:
            transcript.welcome(WELCOME)
        self._announce_restored_model(previous, loaded.stored)
        self._announce_restored_effort(previous_effort)
        title = loaded.stored.title
        usage = self.client.usage
        if primary_visible:
            self._refresh_completions()
            self.view.follow_tail = True
            self.view.clear_selection()
            self._session_title = title
            self._sync_lock()
            self._usage = usage
            self._refresh_tasks()
            # The held follow-ups continued the conversation being left; they are handed back
            # as text, after the new transcript is up so the line that says so is in it.
            self._return_follow_ups_to_draft()
            self._sync_primary_workbench(title=title, usage=usage)
        else:
            self._sync_primary_workbench(title=title, usage=usage)
            self._sync_hidden_primary_state(title=title, usage=usage)
            self._return_hidden_primary_follow_ups()
            self._refresh_tasks()
        self.app.request_layout()

    def _announce_restored_model(self, previous: ModelInfo | None, stored: StoredSession) -> None:
        """Say so when resuming a session moved the model, or could not.

        The model is part of what the reader picks up when they come back to a session, and a
        header that quietly shows another name is not a thing to notice. Silence is for when
        nothing changed: the session never recorded a model, or it is the one already in use.
        A machine with no model configured says nothing here at all: there is no model the session
        could have moved to, and the line that explains the setup is the one the shell starts with.
        """
        current = self.model
        if current is None:
            return
        if previous is None or current != previous:
            self._primary_transcript.announce(f"Model set to {current.name}, the one this session last used.")
        elif stored.model and sum(stored.model in (m.name, m.model) for m in self.client.models) != 1:
            self._primary_transcript.notice(
                f"This session last used {stored.model}, which is not in your configuration; staying on {current.name}."
            )

    def _announce_restored_effort(self, previous: str) -> None:
        """Say so when resuming a session moved the reasoning level.

        The level travels with the model, so a session that reasoned at ``high`` comes back at ``high`` even when
        this shell was at the default; the header shows the new level, and a figure that changed by itself is a
        thing to name. Silence is for when nothing changed: the session never recorded a level, or it is the one
        already in force.
        """
        current = self.client.effort
        if current and current != previous:
            self._primary_transcript.announce(f"Reasoning set to {current}, the level this session last used.")

    def _remeasure_context_later(self) -> None:
        """Measure the context again, for a figure that cannot be true.

        Only a billed size at or past the window is replaced this way: a request
        cannot be larger than the window it is measured against, so the
        measurement of the request this process assembled is the better answer.
        A *restored* session is deliberately not measured here: its stored usage
        is the provider's count of a real request, while a list rebuilt from the
        store still holds messages the live request no longer carries — counting
        those measured 1.65 M tokens against a provider's 326 k, which is how the
        share came to sit at a hundred.

        Nothing happens where no loop can carry it, since the command line builds
        the application on a worker thread that has none; this figure is only ever
        replaced while the interface is up.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._measure_task is not None and not self._measure_task.done():
            self._measure_task.cancel()
        self._measure_task = loop.create_task(self._remeasure_context())

    async def _remeasure_context(self) -> None:
        """Seed the status line's context figure with the measured request."""
        report = await self.client.session.context()
        if report is None:
            return
        self._usage = replace(self._usage, context_tokens=report.used)
        self.app.request_layout()

    def _remember_session_title(self) -> None:
        """Cache the active session's title, which the status line paints per frame."""
        self._session_title = self.client.session.title
        self._sync_messaging()

    def _title_session_later(self, session_id: str, *, question: str | None = None) -> None:
        """Ask the agent to name a session once, off the composer's critical path."""
        if question:
            self._title_questions[session_id] = question
        existing = self._title_tasks.get(session_id)
        if existing is not None and not existing.done():
            return
        attempts = self._title_attempts.get(session_id, 0)
        if attempts >= 2:
            return
        self._title_attempts[session_id] = attempts + 1
        task = asyncio.create_task(
            self._name_session(session_id, question=question or self._title_questions.get(session_id))
        )
        self._title_tasks[session_id] = task
        self._title_task = task

        def _forget(finished: asyncio.Task[None], sid: str = session_id) -> None:
            self._forget_title_task(sid, finished)

        task.add_done_callback(_forget)

    def _forget_title_task(self, session_id: str, task: asyncio.Task[None]) -> None:
        """Drop a finished naming request from the per-session map."""
        if self._title_tasks.get(session_id) is task:
            del self._title_tasks[session_id]

    async def _name_session(self, session_id: str, *, question: str | None = None) -> None:
        """Store the title the agent summarizes and show it in the status line."""
        if session_id != self.client.session.id:
            return  # the reader moved on; naming it from here would switch back to it
        try:
            title = await self.client.session.name_it(question=question)
        except Exception:
            title = None  # naming a session is a nicety; never report its failure
        if title is None:
            if self._title_tasks.get(session_id) is asyncio.current_task():
                del self._title_tasks[session_id]
            # If the turn already settled while the first attempt was running, retry once now.
            if not self._turn_running and self.client.session.id == session_id and self.client.session.title is None:
                self._title_session_later(session_id)
            return
        self._title_attempts.pop(session_id, None)
        self._title_questions.pop(session_id, None)
        if session_id == self.client.session.id:
            if self._visible_is_primary():
                self._session_title = title
                self.app.invalidate()
            if self._workbench is not None and self._primary_session_key is not None:
                if (primary := self._workbench.sessions.get(self._primary_session_key)) is not None:
                    primary.title = title
                    self._invalidate_workbench()
            self._sync_messaging()

    async def _stop_title_task(self) -> None:
        """Stop any title requests that are still in flight when the app exits."""
        tasks = [task for task in self._title_tasks.values() if not task.done()]
        if self._title_task is not None and not self._title_task.done() and self._title_task not in tasks:
            tasks.append(self._title_task)
        self._title_tasks.clear()
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def fork_notice(
    session_id: str,
    title: str | None,
    previous_id: str,
    previous_title: str | None,
    workspace: Path,
) -> str:
    """Return what a fork leaves in the conversation: which two sessions, and how to reach either.

    A fork is the one command that moves the reader without their asking to go
    anywhere, so it says where they are *and* where they were: the session they left
    is where the work that led here lives, and it is one `/resume` away. The command
    line is named too, because it is the form that still works from another directory
    later — the store is keyed by workspace, so an id on its own means nothing in
    another checkout, and its line carries a placeholder rather than one of the two
    ids, since either fits.

    One command to a line: the transcript wraps at its column budget, and a hard wrap
    in the middle of `--resume` reads as a typo. Each line opens with the part that
    matters, so a path too long for the window wraps where it costs least.
    """
    here = f'"{title}" {SEPARATOR} ' if title else ""
    there = f' {SEPARATOR} "{previous_title}"' if previous_title else ""
    return (
        f"Forked into a new session: {here}{session_id}\n"
        f"resume this session: /resume {session_id}\n"
        f"back to the previous session: /resume {previous_id}{there}\n"
        f"from a shell: zettcode --resume <session id> --workspace {workspace}"
    )

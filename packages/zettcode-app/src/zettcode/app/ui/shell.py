"""The state the shell's parts share.

:class:`~zettcode.app.ui.app.ZettCodeApp` is assembled from mixins so the class
itself stays the wiring and the turn loop; each mixin owns one concern — the
two rows, the keys, the sessions, the notices — and every one of them reads
the same attributes. This module is that shared surface: annotations plus the
signatures a part may call on another, never behaviour, so a mixin type-checks
on its own and the runtime class stays the only implementation.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal

#: The animation token the effort gauge registers: one token, held while the gauge
#: or its show runs and released when it is over, so the frame loop can sleep unless
#: another animation still holds it.
EFFORT_TOKEN = "effort"

#: How long a flash stays in the row above the composer: long enough to read a
#: count of characters, short enough that the next thing typed is not typed into
#: something the reader is still reading.
FLASH_SECONDS = 1.5

#: What the conversation says when a request ends having produced nothing: the model was asked and sent back an
#: empty reply, which the stream reports as a request that completed.
EMPTY_REPLY = "The model sent back an empty reply. Try again, or check the model and address with /config."

#: What a machine with no ``[[models]]`` entry says for itself. The shell starts anyway — a reader can look through
#: sessions, change the theme and set a model up — so the line that opens the conversation names the one command
#: that turns it into a working agent, rather than a start that exits with a message about a file.
NO_MODEL_START = "no model is configured yet \u2014 /config adds one; nothing else here waits for it"

#: What that machine says when a plugin offers models but none has been chosen: ``/config`` edits only the file, so
#: the picker is the command that makes it work.
NO_MODEL_CHOSEN_START = "no model is chosen yet \u2014 /model picks one; nothing else here waits for it"

#: What a prompt typed on such a machine is answered with. It is not an error in the program but in the setup, so
#: the sentence says how to finish the setup, and the draft is kept so nothing has to be typed again.
NO_MODEL_ASKED = "no model is configured yet \u2014 /config adds one, then ask again; your words are still in the box"

#: What a prompt is answered with when the models exist but none is chosen.
NO_MODEL_CHOSEN_ASKED = (
    "no model is chosen yet \u2014 /model picks one, then ask again; your words are still in the box"
)

#: What ``/btw`` says instead, and the difference is the box: a command is submitted and the composer cleared
#: before its handler runs, so the prompt's "your words are still in the box" would be false there.
NO_MODEL_QUESTION = "no model is configured yet \u2014 /config adds one; /btw asks it once there is one"

#: What ``/btw`` says when the models exist but none is chosen.
NO_MODEL_CHOSEN_QUESTION = "no model is chosen yet \u2014 /model picks one; /btw asks it once there is one"

#: What a pasted image is told when nothing could take it, by the two states above.
NO_MODEL_IMAGE = "no model is configured yet \u2014 /config adds one, then the image can go with it"
NO_MODEL_CHOSEN_IMAGE = "no model is chosen yet \u2014 /model picks one, then the image can go with it"

#: Screen name used for a page a command presented; the shell checks it to know
#: that Ctrl-C and Ctrl-D belong to the page rather than the composer.
PAGE_SCREEN = "page"

#: Screen name of a question panel. It has its own name because the questions
#: stack: the model may ask several in one response, and each has to be answered
#: before the run continues, so the shell needs to tell them from other pages.
ASK_SCREEN = "ask"

#: A paint-only notification layer that may cover a panel without taking its input.
TOAST_SCREEN = "toast"

#: Rows the approval panel takes from the bottom of the screen: the question,
#: up to three lines of command, and the numbered choices.
APPROVAL_ROWS = 16

#: Rows the "a newer release is out" panel takes: the title, the line saying which index it installs from, the
#: three rows, and the hint under them.
UPDATE_ROWS = 9

#: Steering messages one run accepts; the shell caps what a reader can queue
#: for a single request, and the count resets when a new run starts.
MAX_STEERING = 8

#: Follow-up messages that may wait at once. They are held by the shell and each takes a row
#: above the composer, so the list is bounded the way the steering one is.
MAX_FOLLOW_UPS = 8

if TYPE_CHECKING:  # pragma: no cover - annotations only, so the imports stay lazy
    import asyncio
    from collections.abc import Sequence

    from zettcode.daemon.external_usage import ExternalUsage
    from zettcode.mentions import MentionRegistry
    from zettcode.messaging.relayed import Relayed
    from zettcode.plugin_api.commands import Command
    from zettcode.plugin_api.pets import Pet
    from zettcode.plugin_api.state import Activity, UiRow
    from zettcode.prompt import PromptPart
    from zettcode.sdk.client import Client
    from zettcode.sdk.events import QuestionAsked
    from zettcode.sdk.external_session import ForegroundSession
    from zettcode.sdk.types import ModelInfo, Usage
    from zettcode.tui import CompletionPopup, StatusBar, Theme, TuiApp
    from zettcode.update import UpdateState

    from ..agent.agent import SessionLink, TerminalAgent
    from ..agent.conversation.effort_gauge import EffortFrame
    from ..agent.conversation.projection import TranscriptProjector
    from ..agent.conversation.shimmer import ShimmerFrame
    from ..agent.conversation.transcript import Transcript
    from .followups import FollowUp
    from .foreground import ForegroundChoice
    from .gc_policy import CollectorPolicy
    from .widgets import Composer, FollowUpQueue, PetView, SteeringQueue, TranscriptView, ZettCodeRoot


class ShellState:
    """What one part of the shell may read from the others.

    The attributes are set by :meth:`ZettCodeApp.__init__` and the methods are
    implemented by one of the mixins; a mixin inherits this class only to be
    type-checked against the surface it shares with the rest. The one method
    implemented here is the wait every part of the shell makes before it asks the
    client for a run.
    """

    #: The application agent: the only channel to the conversation. The shell sets it once; a mixin reads it.
    @property
    def agent(self) -> TerminalAgent:
        raise NotImplementedError("the shell sets its agent; a mixin only reads it")

    #: The SDK client over that agent: what the shell asks of the agent goes through it as it moves off the agent.
    @property
    def client(self) -> Client:
        raise NotImplementedError("the shell sets its client; a mixin only reads it")

    #: The mounted widget tree and the host services it offers.
    app: TuiApp

    #: The conversation model every view reads.
    @property
    def transcript(self) -> Transcript:
        raise NotImplementedError("the shell sets its transcript; a mixin only reads it")

    #: The scrollable transcript, and the composer with its completion menu.
    view: TranscriptView
    composer: Composer
    completions: CompletionPopup
    #: Messages queued to steer the running turn, and the ones held to follow it.
    steering: SteeringQueue
    follow_ups: FollowUpQueue
    #: The two rows the plugin segments fill.
    header: StatusBar
    status: StatusBar
    #: The event projector that fills the transcript, and the root widget.
    projector: TranscriptProjector
    root: ZettCodeRoot
    #: The line to the other sessions, or ``None`` when sessions are switched off.
    messenger: SessionLink | None
    #: The merged slash commands and the ``@`` resource registry.
    commands: tuple[Command, ...]
    mentions: MentionRegistry

    async def _wait_for_client(self) -> None:
        """Wait for a run the shell did not start to give the client back.

        A plugin that asks the model for itself — a recap, a notification — takes the client's one run slot and the
        shell's busy flag knows nothing about it. A turn, a side question, a continue or a fork that started in that
        window was refused with "a run is already in progress on this client", which a reader saw most often when
        another session's message arrived while a recap was being written. The reader asked for the work either way, so
        it waits for the slot; the ask it waits for is one model call, and Ctrl-C stops the wait with everything else.

        Two things it is not for. A rename: `Session.rename` checks the slot only when the name would switch
        conversations, so a title beside a run needs nothing from here. And a request of the shell's own: a command
        taken while one runs would hang.
        """
        while self.client.busy:
            await asyncio.sleep(0.05)

    def _interrupt_side_question(self) -> bool:
        raise NotImplementedError

    def _interrupt_background_commands(self) -> bool:
        raise NotImplementedError

    def _has_side_answer(self) -> bool:
        raise NotImplementedError

    def _clear_side_answer(self) -> asyncio.Task[None] | None:
        raise NotImplementedError

    async def _stop_side_answer(self) -> None:
        raise NotImplementedError

    #: The palette in force before the ``/theme`` menu started showing others, or ``None`` when nothing is previewed.
    _theme_before: Theme | None
    #: The pet in front of the one the ``/pet`` menu is previewing, or ``None`` when nothing is previewed.
    _pet_before: Pet | None
    #: The pet over the conversation.
    pet: PetView
    #: The command whose menu is showing its words as it is walked (see ``Command.preview``).
    _previewing: Command | None
    #: The plugin rows, in paint order.
    _plugin_rows: tuple[UiRow, ...]
    #: What the status line shows: the shell's state and a one-off note.
    _activity: Activity
    _note: str | None
    #: The active session's title, if the store has one.
    _session_title: str | None
    #: Cumulative token counters for the active session.
    _usage: Usage
    #: An empty conversation can still choose its harness. An external choice never changes the native client.
    _harness_draft: bool
    _foreground_choice: ForegroundChoice | None
    _foreground_session: ForegroundSession | None
    _foreground_retry_text: str | None
    _foreground_usage: ExternalUsage
    _foreground_tasks: tuple[tuple[str, str], ...]
    _foreground_model: str | None
    _foreground_effort: str | None
    _foreground_workspace_write: bool
    _foreground_collaboration: Literal["default", "plan"]
    _foreground_stop: asyncio.Event | None
    #: Cached total of pending personal inbox notes and authenticated live requests.
    _operator_pending: int
    #: Whether a turn or a command is in flight.
    _busy: bool
    #: When the garbage collector may run: while work is in flight, and not while the reader types.
    collector: CollectorPolicy
    #: Steering messages queued for this run, and how many were queued in all.
    _steering: list[str]
    #: What each queued steering message was made of, in step with :attr:`_steering`: the text the
    #: agent will report it by when it adopts it, and the item to recover if it goes unread.
    _steering_meta: list[tuple[str, FollowUp]]
    _steering_sent: int
    #: The follow-ups waiting in send order, the highlighted one, and the slot a message
    #: taken out for editing will return to.
    _follow_ups: list[FollowUp]
    _follow_up_selected: int | None
    _editing_slot: int | None
    #: Whether the list is held: a request was stopped or failed with follow-ups waiting, and
    #: no reply has completed since.
    _follow_ups_held: bool
    #: Whether the work in flight is a turn, which can be steered, rather than a command.
    _turn_running: bool
    #: Whether a command handed over work that is still being awaited (`CommandResult.run`).
    _command_working: bool
    #: The in-flight request that names a session, if any.
    _title_task: asyncio.Task[None] | None
    #: The in-flight re-measure of a context figure, if any.
    _measure_task: asyncio.Task[None] | None
    #: The in-flight release check or upgrade, if any.
    _update_task: asyncio.Task[None] | None
    #: Whether an upgrade is installing now: the composer takes nothing until it is done, since the code it would
    #: run is being replaced under it.
    _updating: bool
    #: A short-lived message for the row above the composer: its text and the
    #: moment it stops being true.
    _flash: tuple[str, float, str] | None
    #: The effort switch being animated: the level it came from, the level it is
    #: reaching, and the moment it started.
    _effort_animation: tuple[str, str, float] | None
    #: The question the model is waiting on, while its panel is up.
    _asks: list[QuestionAsked]
    #: The turn or command currently in flight, if any.
    _task: asyncio.Task[None] | None

    def close_page(self) -> None:
        """Close the page a command presented."""

    @property
    def model(self) -> ModelInfo | None:
        """Return the model the next request would use, or ``None`` on a machine with none configured yet.

        The shell paints with ``None`` — the header says ``no model``, the counters have no window to measure
        against — and only a request insists on one. :attr:`client.model` is that insisting reader.
        """
        return self.client.active_model

    def change_model(self, name: ModelInfo | str) -> ModelInfo:
        """Switch models and announce the change in the transcript."""
        raise NotImplementedError

    def _warm_runtime(self) -> None:
        """Start the runtime's provider and imports behind the frame, once there is a model to build one from."""
        raise NotImplementedError

    async def resume_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        """Restore a stored session behind the interface rather than in front of it."""

    def _set_busy(self, busy: bool) -> None:
        """Track in-flight work and keep the frame loop alive while it runs."""

    _pending: list[str]

    def _start_next_command(self) -> None:
        """Run the command that was typed while the finished request was busy."""

    @staticmethod
    def _refused_line(error: Exception) -> str:
        """Translate a refused operation into the shell's reader-facing wording."""
        raise NotImplementedError

    def _return_follow_ups_to_draft(self) -> None:
        """Hand the held follow-ups back as text, because their conversation is over."""

    @property
    def _follow_up_selecting(self) -> bool:
        """Return whether a follow-up is highlighted."""
        return False

    def _status_shortcuts(self) -> tuple[str, ...]:
        """The shortcuts available in the current view, in rotation order."""
        raise NotImplementedError

    def _select_follow_up(self, step: int) -> None:
        """Move the follow-up highlight."""

    def _deselect_follow_up(self) -> None:
        """Take the follow-up highlight off."""

    def _move_follow_up(self, step: int) -> None:
        """Swap the highlighted follow-up with its neighbour."""

    def _edit_follow_up(self) -> bool:
        """Take the highlighted follow-up out and into the composer."""
        return False

    def _delete_follow_up(self) -> None:
        """Remove the highlighted follow-up from the list."""

    def _steer_follow_up(self) -> bool:
        """Send the highlighted follow-up to the running request as steering."""
        raise NotImplementedError

    def _queue_steering(
        self, value: str, key: str | None = None, parts: Sequence[PromptPart] = (), *, command: bool = False
    ) -> None:
        """Show one message waiting for the agent to adopt it."""

    async def _run_command(self, value: str) -> None:
        """Run a slash command taken from the follow-up list."""
        raise NotImplementedError

    def _steer_command(self, value: str) -> bool:
        """Expand a prompt command and hand it to the running turn."""
        raise NotImplementedError

    def _clear_steering(self) -> None:
        """Drop the steering list."""

    def _refuse_busy(self) -> None:
        """Tell the reader a draft cannot be taken while a request runs."""

    def _refresh_completions(self, *, keep_selection: bool = False) -> None:
        """Mirror the composer's slash-command candidates into the menu."""

    def _dismiss_completions(self) -> None:
        """Close the composer's menu and end any preview."""

    async def _run_prompt(
        self,
        prompt: str,
        parts: Sequence[PromptPart] = (),
        *,
        instructions: str | None = None,
        relayed: Relayed | None = None,
        advance: bool = True,
    ) -> None:
        """Stream one agent turn."""

    def _sync_messaging(self) -> None:
        """Tell the other sessions what this one is now."""

    def _sync_lock(self) -> None:
        """Make the composer and the messaging agree with who holds the active session's lock."""

    def _start_next_relayed(self) -> bool:
        """Start the oldest message another session sent, if one waits and nothing runs."""
        return False

    def _steer_blocked(self) -> str | None:
        """Return why the work in flight cannot be steered, or ``None`` when it can."""
        return None

    def _settle_relayed_steering(self) -> None:
        """Hand messages a finished request never adopted to the inbox, so they still get a turn."""

    async def run_continue(self) -> None:
        """Pick up the interrupted request where it stopped."""

    def submit(self, value: str, *, command: bool | None = None) -> bool | None:
        """Start a turn, steer the running one, or run a slash command (``command``: whether the draft is one)."""

    async def prompt(self, text: str, *, shown: str | None = None, cache: str | None = None) -> bool:
        """Run ``text`` as one turn, as if the reader had typed it; whether one was started and has ended."""
        return False

    def stop_working_command(self) -> bool:
        """Stop a command that handed over work, as Escape does; whether one was working."""
        return False

    def flash(self, message: str, *, seconds: float = FLASH_SECONDS, level: str = "info") -> None:
        """Say something in the row above the composer, for a few seconds."""

    def change_permission(self, name: str, *, remember: bool = True) -> str:
        """Set how much of the shell may run unasked, and announce the change."""
        return name

    def start_effort_animation(self, previous: str, current: str) -> None:
        """Animate the effort slot of the header for a few seconds."""

    def _effort_gauge(self) -> EffortFrame | ShimmerFrame | None:
        """Return the effort gauge for this paint, or None when the switch is over."""

    def settle_effort_animation(self) -> None:
        """Repaint while an effort switch animates, and release its token at the end."""

    def notify(self, message: str, *, level: str = "info") -> None:
        """Show a one-line toast."""

    def _remeasure_context_later(self) -> None:
        """Measure the context again, when a figure needs replacing."""

    def _cancel_ask(self, question: QuestionAsked) -> None:
        """Decline one question the model is waiting on, and close its panel."""

    def start_update_check(self) -> asyncio.Task[None] | None:
        """Ask the index about newer releases in the background."""

    def offer_update(self) -> UpdateState | None:
        """Show the panel a stored newer version asks for, if there is one."""

    def _refresh_tasks(self) -> None:
        """Mirror the agent's plan into the panel above the composer."""

"""Cache-stable Bot system prompts and conversation-attached task snapshots.

The Bot's system prompt must stay byte-identical across turns while its task ledger changes, so the provider's
prompt cache can extend from one turn to the next. The mutable task state travels in the append-only conversation
on the new user message instead, marked with the snapshot digest so unchanged state is never attached twice.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from test_bots_plugin import _make_coordinator
from zett_agent.messages import (
    AssistantMessage,
    ImageBytesSource,
    ImageContent,
    SystemMessage,
    TextContent,
    UserMessage,
)

from zettcode.bots.extension import BOT_TASKS_ATTRIBUTE, BotOrchestratorExtension
from zettcode.engine.dialogue.side import SIDE, question
from zettcode.messaging.relayed import Relayed
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTask
from zettcode.sdk.bots import BotRecord
from zettcode.session_mode import BOT_ID_KEY, MODE_BOT, MODE_GENERAL, SESSION_MODE_KEY


class _FakeRunContext:
    """The slice of ``AgentRunContext`` the Bot extension's hooks touch."""

    def __init__(
        self,
        metadata: dict[str, Any],
        *,
        parent_session_id: str | None = None,
        messages: Sequence[Any] | None = None,
        input_message: UserMessage | None = None,
    ) -> None:
        self.metadata = metadata
        self.config = SimpleNamespace(parent_session_id=parent_session_id)
        self.state = SimpleNamespace(messages=list(messages or ()))
        self.input_message = input_message
        self.tools: dict[str, Any] = {}

    def add_message(self, message: Any, *, index: int | None = None) -> None:
        if index is None:
            self.state.messages.append(message)
        else:
            self.state.messages.insert(index, message)

    def register_tool(self, tool_obj: Any) -> None:
        self.tools[tool_obj.name] = tool_obj


def _bot_setup(tmp_path: Path) -> tuple[BotCoordinator, BotRecord, dict[str, str]]:
    coordinator, _stopped = _make_coordinator(tmp_path)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    bot = coordinator.create_bot(
        "Planner",
        workspace,
        bot_id="planner",
        role="orchestrator",
        max_concurrency=2,
        custom_prompt="Always write unit tests.",
    )
    return coordinator, bot, {SESSION_MODE_KEY: MODE_BOT, BOT_ID_KEY: bot.bot_id}


def _add_task(
    coordinator: BotCoordinator,
    task_id: str = "t-00000001",
    *,
    title: str = "Fix bug",
    note: str = "",
    status: str | None = None,
) -> BotTask:
    task = coordinator.tasks.create_task(
        "planner",
        title,
        f"Prompt for {title}",
        task_id=task_id,
        branch=f"bot/planner/{task_id}",
        model="gpt-5",
        effort="high",
    )
    if status is not None or note:
        task = coordinator.tasks.update_task("planner", task_id, status=status, note=note or None)
    return task


async def test_bot_system_prompt_is_byte_identical_as_tasks_change(tmp_path: Path):
    coordinator, bot, metadata = _bot_setup(tmp_path)
    extension = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)

    before = _FakeRunContext(metadata)
    await extension.on_state(before)  # type: ignore[arg-type]
    before_prompt = [message.content for message in before.state.messages if isinstance(message, SystemMessage)]
    assert len(before_prompt) == 1

    task = _add_task(coordinator, note="Branch pushed; awaiting review", status="completed")
    after = _FakeRunContext(metadata)
    await extension.on_state(after)  # type: ignore[arg-type]
    after_prompt = [message.content for message in after.state.messages if isinstance(message, SystemMessage)]
    assert after_prompt == before_prompt, "the system prompt must not change when the task ledger changes"

    prompt = before_prompt[0]
    assert "Planner" in prompt
    assert bot.bot_id in prompt
    assert "orchestrator" in prompt
    assert "Always write unit tests." in prompt
    assert "Keep at most 2 worker daemons running at once — you enforce this; the program does not." in prompt
    assert "advisory" in prompt
    assert "## Current Worktree Tasks" not in prompt
    assert task.task_id not in prompt
    assert task.title not in prompt
    assert task.note not in prompt


async def test_on_message_attaches_task_snapshot_once_and_only_when_it_changes(tmp_path: Path):
    coordinator, _bot, metadata = _bot_setup(tmp_path)
    extension = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    task = _add_task(coordinator, note="Branch pushed; awaiting review")

    messages = [SystemMessage(content="Base system"), SystemMessage(content="Static Bot prompt")]
    first = _FakeRunContext(metadata, messages=messages, input_message=UserMessage(content="Hello"))
    await extension.on_message(first)  # type: ignore[arg-type]
    attached = first.input_message
    assert isinstance(attached, UserMessage)
    assert attached.content.startswith("Hello\n\n## Current Worktree Tasks\n")
    assert "not typed by the user" in attached.content
    assert "Keep at most 2 worker daemons running at once" in attached.content
    assert f"`{task.task_id}` [running] Fix bug [gpt-5 · high] (bot/planner/{task.task_id})" in attached.content
    assert "Branch pushed; awaiting review" in attached.content
    assert attached.attributes["prompt"] == "Hello"
    digest = attached.attributes[BOT_TASKS_ATTRIBUTE]
    assert isinstance(digest, str) and len(digest) == 64
    assert (
        attached.attributes[BOT_TASKS_ATTRIBUTE]
        == hashlib.sha256(attached.content.split("\n\n", 1)[1].encode("utf-8")).hexdigest()
    )
    assert messages == [SystemMessage(content="Base system"), SystemMessage(content="Static Bot prompt")]

    # Simulate the runtime appending this turn and its answer; the next turn restores it.
    restored = [*first.state.messages, attached, AssistantMessage(content="On it")]
    unchanged = _FakeRunContext(metadata, messages=restored, input_message=UserMessage(content="Anything else?"))
    await extension.on_message(unchanged)  # type: ignore[arg-type]
    assert unchanged.input_message is not None
    assert unchanged.input_message.content == "Anything else?"
    assert unchanged.input_message.attributes == {}, "an unchanged snapshot is already in restored history"

    # A status/note change produces a new snapshot attached only to the new message.
    coordinator.tasks.update_task("planner", task.task_id, status="completed", note="Merged")
    changed = _FakeRunContext(metadata, messages=restored, input_message=UserMessage(content="Worker replied"))
    await extension.on_message(changed)  # type: ignore[arg-type]
    updated = changed.input_message
    assert isinstance(updated, UserMessage)
    assert updated.content.startswith("Worker replied\n\n## Current Worktree Tasks\n")
    assert f"`{task.task_id}` [completed]" in updated.content
    assert "Merged" in updated.content
    assert updated.attributes["prompt"] == "Worker replied"
    assert updated.attributes[BOT_TASKS_ATTRIBUTE] != digest
    assert restored[2] is attached and restored[2].content == attached.content
    assert restored[2].attributes[BOT_TASKS_ATTRIBUTE] == digest

    # Deleting the last task attaches a block saying the ledger is empty, then stays quiet while empty.
    coordinator.tasks.delete_task("planner", task.task_id)
    emptied_messages = [*restored, updated, AssistantMessage(content="Reviewed")]
    emptied = _FakeRunContext(metadata, messages=emptied_messages, input_message=UserMessage(content="Any tasks left?"))
    await extension.on_message(emptied)  # type: ignore[arg-type]
    assert emptied.input_message is not None
    assert "No tasks recorded yet." in emptied.input_message.content
    assert emptied.input_message.attributes["prompt"] == "Any tasks left?"
    empty_digest = emptied.input_message.attributes[BOT_TASKS_ATTRIBUTE]
    assert empty_digest != updated.attributes[BOT_TASKS_ATTRIBUTE]

    still_empty = _FakeRunContext(
        metadata,
        messages=[*emptied_messages, emptied.input_message, AssistantMessage(content="None")],
        input_message=UserMessage(content="Thanks"),
    )
    await extension.on_message(still_empty)  # type: ignore[arg-type]
    assert still_empty.input_message is not None
    assert still_empty.input_message.content == "Thanks"
    assert BOT_TASKS_ATTRIBUTE not in still_empty.input_message.attributes


async def test_on_message_attaches_nothing_when_a_fresh_bot_has_no_tasks(tmp_path: Path):
    coordinator, _bot, metadata = _bot_setup(tmp_path)
    extension = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)

    fresh = _FakeRunContext(metadata, input_message=UserMessage(content="Hi"))
    await extension.on_message(fresh)  # type: ignore[arg-type]
    assert fresh.input_message is not None
    assert fresh.input_message.content == "Hi"
    assert fresh.input_message.attributes == {}


async def test_on_message_preserves_ordered_text_and_image_parts(tmp_path: Path):
    coordinator, _bot, metadata = _bot_setup(tmp_path)
    extension = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    _add_task(coordinator)

    image = ImageContent(source=ImageBytesSource(data=b"\x89PNG\r\n\x1a\n" + b"0" * 8, media_type="image/png"))
    _add_task(coordinator, "t-00000002", title="Second task")
    message = UserMessage(content=[TextContent("Review this screenshot"), image])
    context = _FakeRunContext(metadata, input_message=message)
    await extension.on_message(context)  # type: ignore[arg-type]

    attached = context.input_message
    assert isinstance(attached, UserMessage)
    assert isinstance(attached.content, list)
    assert attached.content[:2] == [TextContent("Review this screenshot"), image]
    assert isinstance(attached.content[2], TextContent)
    assert attached.content[2].text.startswith("## Current Worktree Tasks\n")
    assert "`t-00000001` [running]" in attached.content[2].text
    assert "`t-00000002` [running]" in attached.content[2].text
    assert attached.attributes["prompt"] == "Review this screenshot"
    assert BOT_TASKS_ATTRIBUTE in attached.attributes
    assert message.content == [TextContent("Review this screenshot"), image], "the original message stays untouched"


async def test_on_message_preserves_relay_metadata_and_visible_text(tmp_path: Path):
    coordinator, _bot, metadata = _bot_setup(tmp_path)
    extension = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    _add_task(coordinator, status="completed", note="Verified")

    relayed = Relayed(sender_id="worker-session", sender="worker", text="Done: tests pass").message()
    context = _FakeRunContext(metadata, input_message=relayed)
    await extension.on_message(context)  # type: ignore[arg-type]

    attached = context.input_message
    assert isinstance(attached, UserMessage)
    assert isinstance(attached.content, str)
    assert attached.content.startswith(relayed.content)
    assert "## Current Worktree Tasks" in attached.content
    assert attached.attributes["prompt"] == "Done: tests pass"
    assert attached.attributes["relay"] == relayed.attributes["relay"]
    assert BOT_TASKS_ATTRIBUTE in attached.attributes
    assert relayed.attributes.get("prompt") == "Done: tests pass"
    assert BOT_TASKS_ATTRIBUTE not in relayed.attributes, "the sender's message object is not mutated"


async def test_on_message_keeps_side_question_marks_and_visible_text(tmp_path: Path):
    coordinator, _bot, metadata = _bot_setup(tmp_path)
    extension = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    _add_task(coordinator, note="In progress")

    side = question("What is the worker doing?")
    context = _FakeRunContext(metadata, input_message=side)
    await extension.on_message(context)  # type: ignore[arg-type]

    attached = context.input_message
    assert isinstance(attached, UserMessage)
    assert attached.attributes[SIDE] is True
    assert attached.attributes["prompt"] == "What is the worker doing?"
    assert attached.include_in_messages is False
    assert "## Current Worktree Tasks" in attached.content


async def test_on_message_is_gated_like_on_state(tmp_path: Path):
    coordinator, _bot, metadata = _bot_setup(tmp_path)
    extension = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    _add_task(coordinator)

    general = _FakeRunContext(
        {SESSION_MODE_KEY: MODE_GENERAL, BOT_ID_KEY: "planner"}, input_message=UserMessage(content="Hi")
    )
    await extension.on_message(general)  # type: ignore[arg-type]
    assert general.input_message is not None and general.input_message.content == "Hi"
    assert general.input_message.attributes == {}

    subagent = _FakeRunContext(metadata, parent_session_id="parent-1", input_message=UserMessage(content="Hi"))
    await extension.on_message(subagent)  # type: ignore[arg-type]
    assert subagent.input_message is not None and subagent.input_message.content == "Hi"
    assert subagent.input_message.attributes == {}

    no_input = _FakeRunContext(metadata)
    await extension.on_message(no_input)  # type: ignore[arg-type]
    assert no_input.input_message is None


async def test_conversation_prefix_is_preserved_when_task_state_changes(tmp_path: Path):
    coordinator, _bot, metadata = _bot_setup(tmp_path)
    extension = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    task = _add_task(coordinator)

    # Turn 1: one system prompt and a user turn with the running snapshot at its tail.
    turn1 = _FakeRunContext(metadata, messages=[SystemMessage(content="You are ZettCode.")])
    await extension.on_state(turn1)  # type: ignore[arg-type]
    turn1.input_message = UserMessage(content="Check on the task")
    await extension.on_message(turn1)  # type: ignore[arg-type]
    first_request = [*turn1.state.messages, turn1.input_message]
    first_system = [message.content for message in first_request if isinstance(message, SystemMessage)]
    assert len(first_system) == 2
    assert first_system[0] == "You are ZettCode."
    assert first_system[1].startswith("# Bot Mode (Orchestrator)")
    assert "`t-00000001` [running]" in first_request[-1].text

    # The worker returns and the Bot records the task outcome before the next request starts. The store rebuilds
    # instructions for each request and restores only the dialogue, so drop the previous turn's system messages here.
    dialogue = [message for message in first_request if not isinstance(message, SystemMessage)]
    restored = [
        SystemMessage(content="You are ZettCode."),
        *dialogue,
        AssistantMessage(content="Waiting on the worker."),
    ]
    coordinator.tasks.update_task("planner", task.task_id, status="completed", note="All green")

    # Turn 2: restored history plus the worker's return message.
    turn2 = _FakeRunContext(metadata, messages=restored)
    await extension.on_state(turn2)  # type: ignore[arg-type]
    turn2.input_message = UserMessage(
        content="[Another ZettCode session sent you this message]\n\nWorker report: done",
        attributes={"prompt": "Worker report: done"},
    )
    await extension.on_message(turn2)  # type: ignore[arg-type]
    second_request = [*turn2.state.messages, turn2.input_message]

    second_system = [message.content for message in second_request if isinstance(message, SystemMessage)]
    assert second_system == first_system
    assert [item.encode("utf-8") for item in second_system] == [item.encode("utf-8") for item in first_system]
    assert "`t-00000001`" not in "\n".join(second_system)
    assert second_request[: len(first_request)] == first_request, "tools + system + earlier messages stay identical"
    assert len(second_request) == len(first_request) + 2
    assert "`t-00000001` [completed]" in second_request[-1].text
    assert "All green" in second_request[-1].text
    assert "`t-00000001` [running]" in first_request[-1].text, "the earlier turn's snapshot is left untouched"
    assert second_request[-1].attributes["prompt"] == "Worker report: done"


async def test_bot_session_requests_keep_a_shared_prefix_across_a_worker_return(tmp_path: Path, monkeypatch):
    """A real SDK run: system prompt and the earlier turn are byte-identical; only the new tail carries new state."""
    import zettcode.sdk as zc
    from sdk_helpers import ScriptedModel, config_for, wire
    from zettcode.bots.runtime import reset_bot_coordinator, set_bot_coordinator

    model = wire(monkeypatch, ScriptedModel("Dispatch noted.", "Reviewed.", "Nothing else."))
    config = config_for(tmp_path)
    coordinator, _stopped = _make_coordinator(tmp_path)
    coordinator.create_bot(
        "Planner",
        config.workspace,
        bot_id="planner",
        role="orchestrator",
        max_concurrency=2,
        custom_prompt="Always write unit tests.",
    )
    set_bot_coordinator(coordinator)
    try:
        async with zc.Client(config=config) as client:
            client.session.set_mode(MODE_BOT, bot_id="planner")
            task = coordinator.tasks.create_task(
                "planner",
                "Fix bug",
                "Fix the crash",
                task_id="t-00000001",
                branch="bot/planner/t-00000001",
                model="scripted",
            )
            await client.session.run("Dispatch it")
            coordinator.tasks.update_task("planner", task.task_id, status="completed", note="Verified")
            await client.session.run("Worker replied")
            await client.session.run("Anything else?")
            history = await client.session.history()
    finally:
        reset_bot_coordinator()

    first, second, third = model.requests[0], model.requests[1], model.requests[2]
    first_system = [message.content for message in first.messages if isinstance(message, SystemMessage)]
    second_system = [message.content for message in second.messages if isinstance(message, SystemMessage)]
    third_system = [message.content for message in third.messages if isinstance(message, SystemMessage)]
    assert first_system == second_system == third_system
    assert "t-00000001" not in "\n".join(first_system)
    assert "Always write unit tests." in first_system[0]
    assert second.messages[: len(first.messages)] == first.messages, "the earlier request stays a byte-identical prefix"
    assert third.messages[: len(second.messages)] == second.messages, "the worker-return request stays a prefix too"

    assert "## Current Worktree Tasks" in first.messages[-1].text
    assert "`t-00000001` [running]" in first.messages[-1].text
    assert "## Current Worktree Tasks" in second.messages[-1].text
    assert "`t-00000001` [completed]" in second.messages[-1].text
    assert "Verified" in second.messages[-1].text
    # The restored history carries the completed snapshot digest, so the unchanged turn attaches nothing.
    assert third.messages[-1].text == "Anything else?"
    assert BOT_TASKS_ATTRIBUTE not in third.messages[-1].attributes

    shown = [message.text for message in history if message.role == "user"]
    assert shown == ["Dispatch it", "Worker replied", "Anything else?"], (
        "the reader sees the typed lines, not the attached snapshot"
    )

"""Claude's question control callback is not a file or permission approval callback."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from zettcode.harness import QuestionOption, QuestionRequest, UserQuestion
from zettcode.harness_claude._questions import QUESTION_TOOL, ClaudeQuestions

INPUT = {
    "questions": [
        {
            "header": "Colors",
            "question": "Which colors?",
            "multiSelect": True,
            "options": [{"label": "Blue", "description": "Cool"}, {"label": "Green"}],
        },
        {
            "header": "Name",
            "question": "What name?",
            "options": [{"label": "Sky"}, {"label": "Grass"}],
        },
    ]
}
CONTEXT = ToolPermissionContext(tool_use_id="toolu_questions")


async def test_callback_uses_original_questions_and_correlated_answers_only():
    present = AsyncMock(return_value=((1, 0), "A custom name, literally"))
    questions = ClaudeQuestions("host-session", present)
    questions.turn = object()
    args = deepcopy(INPUT)
    result = await questions.can_use_tool(QUESTION_TOOL, args, CONTEXT)
    assert result == PermissionResultAllow(
        updated_input={**INPUT, "answers": {"Which colors?": "Green, Blue", "What name?": "A custom name, literally"}}
    )
    assert args == INPUT
    present.assert_awaited_once_with(
        QuestionRequest(
            "host-session",
            "toolu_questions",
            (
                UserQuestion(
                    "Colors", "Which colors?", (QuestionOption("Blue", "Cool"), QuestionOption("Green")), True
                ),
                UserQuestion("Name", "What name?", (QuestionOption("Sky"), QuestionOption("Grass"))),
            ),
        )
    )
    assert isinstance(await questions.can_use_tool(QUESTION_TOOL, INPUT, CONTEXT), PermissionResultDeny)
    assert present.await_count == 1


@pytest.mark.parametrize(
    "name,args,context",
    [
        ("Bash", {}, CONTEXT),
        ("ExitPlanMode", {}, CONTEXT),
        (QUESTION_TOOL, INPUT, replace(CONTEXT, tool_use_id=None)),
        (QUESTION_TOOL, INPUT, replace(CONTEXT, tool_use_id="confirm_1")),
        (QUESTION_TOOL, {**INPUT, "metadata": {"source": "internal"}}, CONTEXT),
        (QUESTION_TOOL, {**INPUT, "answers": {}}, CONTEXT),
        (QUESTION_TOOL, INPUT, replace(CONTEXT, agent_id="child")),
        (QUESTION_TOOL, INPUT, replace(CONTEXT, decision_reason="approval required")),
        (QUESTION_TOOL, {"questions": [INPUT["questions"][0]] * 2}, CONTEXT),
        (QUESTION_TOOL, {"questions": [INPUT["questions"][0], {**INPUT["questions"][1], "kind": "number"}]}, CONTEXT),
        (
            QUESTION_TOOL,
            {"questions": [{**INPUT["questions"][0], "options": [{"label": "Blue", "preview": "!"}]}]},
            CONTEXT,
        ),
    ],
)
async def test_unsupported_callbacks_are_denied_without_showing_any_question(name, args, context):
    present = AsyncMock()
    questions = ClaudeQuestions("host-session", present)
    questions.turn = object()
    assert isinstance(await questions.can_use_tool(name, args, context), PermissionResultDeny)
    present.assert_not_awaited()


@pytest.mark.parametrize("answers", [None, ((0,),), ((0, 0), "name"), ((1,), (0, 1)), ((True,), "name"), ((0,), " ")])
async def test_invalid_or_partial_host_answers_are_denied(answers):
    questions = ClaudeQuestions("host-session", AsyncMock(return_value=answers))
    questions.turn = object()
    assert isinstance(await questions.can_use_tool(QUESTION_TOOL, INPUT, CONTEXT), PermissionResultDeny)


@pytest.mark.parametrize("vendor_withdrew", [True, False])
async def test_cancellation_withdraws_presenter_and_never_returns_an_answer(vendor_withdrew):
    ready = asyncio.Event()
    withdrawn = asyncio.Event()

    async def present(_request):
        ready.set()
        try:
            await asyncio.Future()
        finally:
            withdrawn.set()

    questions = ClaudeQuestions("host-session", present)
    assert isinstance(await questions.can_use_tool(QUESTION_TOOL, INPUT, CONTEXT), PermissionResultDeny)
    questions.turn = object()
    callback = asyncio.create_task(questions.can_use_tool(QUESTION_TOOL, INPUT, CONTEXT))
    await asyncio.wait_for(ready.wait(), 2)
    other = replace(CONTEXT, tool_use_id="parallel")
    assert isinstance(await questions.can_use_tool(QUESTION_TOOL, INPUT, other), PermissionResultDeny)
    if vendor_withdrew:
        callback.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(callback, 2)
    else:
        questions.end_turn()
        assert isinstance(await asyncio.wait_for(callback, 2), PermissionResultDeny)
    assert withdrawn.is_set() and questions.pending is None

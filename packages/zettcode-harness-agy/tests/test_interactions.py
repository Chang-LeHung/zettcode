import json

import pytest

from zettcode.harness_agy._interactions import approval, question


def permission_params():
    args = {"CommandLine": "printf '%s\\n' 'sample'", "WaitMsBeforeAsync": 5000, "toolSummary": "Print sample"}
    return {
        "sessionId": "agy-session",
        "toolCall": {
            "toolCallId": "agy-tool",
            "name": "run_command",
            "args": args,
            "rawInput": dict(reversed(tuple(args.items()))),
            "kind": "execute",
            "title": "Print sample",
            "status": "pending",
            "sessionUpdate": "tool_call_update",
        },
        "options": [
            {"kind": "allow_once", "optionId": "allow", "name": "Allow once"},
            {"kind": "reject_once", "optionId": "deny", "name": "Deny"},
        ],
    }


def form_params(*, other=True):
    properties = {
        "q1": {
            "type": "string",
            "title": "Accent",
            "description": "Select the palette accent.",
            "oneOf": [{"const": "1", "title": "Amber"}, {"const": "2", "title": "Indigo"}],
        },
    }
    if other:
        properties["q1_other"] = {"type": "string", "title": "Other accent", "description": "Name a color."}
    return {
        "sessionId": "agy-session",
        "toolCallId": "agy-tool",
        "mode": "form",
        "message": "Which palette should I use?",
        "requestedSchema": {"type": "object", "properties": properties},
    }


def test_approval_preserves_literal_reported_scope_and_vendor_identity():
    params = permission_params()
    params["options"].reverse()
    call = params["toolCall"]
    call["locations"] = [{"path": "/requested/target", "line": 42}]
    call["_meta"] = {"sandboxHint": "not proof of effective policy"}
    params["_meta"] = {"scope": {"note": "line\nwith\x1bcontrol and 😀"}}
    parsed = approval("host-id", "host-session", params)
    assert parsed is not None
    request, allow, deny = parsed
    assert (allow, deny) == ("allow", "deny")
    assert (request.request_id, request.session_id, request.action) == ("host-id", "host-session", "run_command")
    assert request.work_dir is None
    cwd, sandbox, scope = request.details.splitlines()
    assert cwd == "Effective cwd: not provided by AGY"
    assert sandbox == "Effective sandbox disposition: not provided by AGY"
    assert scope.isascii() and scope.isprintable()
    assert json.loads(scope.removeprefix("AGY permission request: ")) == params
    call["args"]["CommandLine"] = "changed"
    assert "changed" not in request.details


@pytest.mark.parametrize(
    "options",
    [
        [],
        [{"kind": "allow_once", "optionId": "allow"}],
        [{"kind": "allow_once", "optionId": "allow"}, {"kind": "allow_once", "optionId": "allow"}],
        [{"kind": "allow_always", "optionId": "allow"}, {"kind": "reject_once", "optionId": "deny"}],
        [{"kind": "allow_once", "optionId": "deny"}, {"kind": "reject_once", "optionId": "allow"}],
        [{"kind": "allow_once", "optionId": "allow"}, {"kind": "reject_once", "optionId": "other"}],
        [
            {"kind": "allow_once", "optionId": "allow", "scope": "persistent"},
            {"kind": "reject_once", "optionId": "deny"},
        ],
        [{"kind": [], "optionId": "allow"}, {"kind": "reject_once", "optionId": "deny"}],
    ],
)
def test_approval_rejects_any_other_option_set(options):
    params = permission_params()
    params["options"] = options
    assert approval("id", "session", params) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("name", "run\ncommand"),
        ("toolCallId", ""),
        ("args", None),
        ("rawInput", "{}"),
        ("rawInput", {"CommandLine": "not the displayed command"}),
        ("status", "completed"),
        ("sessionUpdate", "agent_message_chunk"),
        ("locations", "unknown"),
        ("unexpectedScope", "unknown"),
        ("_meta", {1: "non-JSON key"}),
        ("_meta", {"weight": float("nan")}),
    ],
)
def test_approval_rejects_unrecognized_or_conflicting_scope(key, value):
    params = permission_params()
    params["toolCall"][key] = value
    assert approval("id", "session", params) is None


def test_approval_does_not_coerce_json_types_when_comparing_inputs():
    params = permission_params()
    params["toolCall"]["args"]["flag"] = True
    params["toolCall"]["rawInput"]["flag"] = 1
    assert approval("id", "session", params) is None


def test_approval_refuses_the_first_character_over_display_budget():
    params = permission_params()
    params["toolCall"]["_meta"] = {"scope": "x"}
    parsed = approval("id", "session", params)
    assert parsed is not None
    params["toolCall"]["_meta"]["scope"] = "x" * (4097 - len(parsed[0].details))
    exact = approval("id", "session", params)
    assert exact is not None and len(exact[0].details) == 4096
    params["toolCall"]["_meta"]["scope"] += "x"
    assert approval("id", "session", params) is None


def test_form_keeps_vendor_keys_and_values_separate_from_display_labels():
    params = form_params()
    form = question("host-id", "host-session", params)
    assert form is not None
    assert (form.request.request_id, form.request.session_id) == ("host-id", "host-session")
    (item,) = form.request.questions
    assert item.title == "Accent"
    assert "Which palette should I use?" in item.text
    assert "Select the palette accent." in item.text
    assert "Other accent" in item.text and "Name a color." in item.text
    assert tuple(option.label for option in item.options) == ("Amber", "Indigo")
    assert not item.multi_select
    params["requestedSchema"]["properties"]["q1"]["oneOf"][0]["const"] = "changed"
    assert form.answer(((0,),)) == {"action": "accept", "content": {"q1": "1"}}
    assert form.answer((" Amber\n ",)) == {"action": "accept", "content": {"q1_other": " Amber\n "}}


def test_form_multi_select_and_all_or_nothing_batch():
    params = form_params()
    params["requestedSchema"]["properties"]["q2"] = {
        "type": "array",
        "title": "Styles",
        "items": {"type": "string", "enum": ["warm", "bright", "muted"]},
    }
    form = question("id", "session", params)
    assert form is not None and form.request.questions[1].multi_select
    assert form.answer(((1,), (2, 0))) == {"action": "accept", "content": {"q1": "2", "q2": ["muted", "warm"]}}
    assert form.answer(((1,),)) == {"action": "decline"}
    assert form.answer(((1,), (2, 2))) == {"action": "decline"}
    assert form.answer(((1,), "warm")) == {"action": "decline"}


@pytest.mark.parametrize("answers", [None, (), ["text"], ((True,),), ((-1,),), ((2,),), ((0, 1),), ((),), (0,)])
def test_form_declines_invalid_outer_or_index_answers(answers):
    form = question("id", "session", form_params())
    assert form is not None
    assert form.answer(answers) == {"action": "decline"}


@pytest.mark.parametrize("answer", ["", " \t\n", "text\x1b", "text\ud800", "a" * 4097])
def test_form_declines_invalid_literal_answers(answer):
    form = question("id", "session", form_params())
    assert form is not None
    assert form.answer((answer,)) == {"action": "decline"}


def test_form_literal_requires_an_advertised_companion_and_cannot_skip_a_required_selection():
    form = question("id", "session", form_params(other=False))
    assert form is not None
    assert not form.request.questions[0].allow_text
    assert form.answer(("Amber",)) == {"action": "decline"}
    params = form_params()
    params["requestedSchema"]["required"] = ["q1"]
    required = question("id", "session", params)
    assert required is not None
    assert required.answer(("Amber",)) == {"action": "decline"}
    assert required.answer(((0,),)) == {"action": "accept", "content": {"q1": "1"}}


@pytest.mark.parametrize(
    "update",
    [
        {"mode": "url", "url": "https://example.test/auth"},
        {"mode": None},
        {"url": "https://example.test/auth"},
        {"_meta": {"action": "auth"}},
        {"message": ""},
        {"requestedSchema": {"type": "object", "properties": {}}},
    ],
)
def test_form_rejects_non_native_requests(update):
    assert question("id", "session", {**form_params(), **update}) is None


@pytest.mark.parametrize(
    "row",
    [
        {"type": "string"},
        {"type": "number", "enum": [1, 2]},
        {"type": "string", "default": "1", "oneOf": [{"const": "1", "title": "Amber"}]},
        {"type": "string", "oneOf": []},
        {"type": "string", "oneOf": [{"const": None, "title": "Amber"}]},
        {"type": "string", "oneOf": [{"const": "amber\nopaque instruction", "title": "Amber"}]},
        {"type": "string", "oneOf": [{"const": "2", "title": "Amber"}]},
        {"type": "string", "oneOf": [{"const": "1", "title": "A"}, {"const": "1", "title": "B"}]},
        {"type": "string", "oneOf": [{"const": "1", "title": "A"}, {"const": "2", "title": "A"}]},
        {"type": "string", "oneOf": [{"const": "1", "title": "a" * 101}]},
        {"type": "string", "title": "a" * 121, "oneOf": [{"const": "1", "title": "A"}]},
        {"type": "string", "description": "a" * 4096, "oneOf": [{"const": "1", "title": "A"}]},
        {"type": "array", "items": {"type": "string", "enum": ["warm"] * 2}},
        {"type": "array", "items": {"type": "string", "enum": [str(i) for i in range(13)]}},
    ],
)
def test_form_declines_unsupported_or_unpresentable_fields(row):
    params = form_params()
    params["requestedSchema"]["properties"]["q1"] = row
    assert question("id", "session", params) is None


@pytest.mark.parametrize("key", ["q2_other", "q2"])
def test_form_does_not_ignore_an_unknown_field(key):
    params = form_params()
    params["requestedSchema"]["properties"][key] = {"type": "string", "title": "Unknown"}
    assert question("id", "session", params) is None

"""The transient subagent status carries only the parent call ID and its one-line summary."""

from zettcode.sdk.events import SubagentActivity
from zettcode.server.serialize import event_payload


def test_subagent_activity_carries_the_parent_call_id_and_summary():
    assert event_payload(SubagentActivity("s1", "call-1", "Reading a.py")) == {
        "type": "subagent_activity",
        "call_id": "call-1",
        "activity": "Reading a.py",
    }

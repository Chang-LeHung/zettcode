"""Recovery without starting a model, changing user history, or confusing storage origins."""

import json

from zett_agent.messages import AssistantMessage
from zett_agent.model import ModelUsage

from zettcode.engine.storage import SessionStore
from zettcode.sdk.branch_cache import BranchCacheReader
from zettcode.wire import BranchCache


async def test_recovery_is_exact_bounded_and_invalidated_by_changes(tmp_path, monkeypatch):
    from zettcode import paths
    from zettcode.sdk import branch_cache

    root = tmp_path / "store"
    local, other = tmp_path / "a-b" / "c", tmp_path / "a" / "b-c"
    store = SessionStore(root, local)
    await store.append("same", "r", AssistantMessage(content="reply"), usage=ModelUsage(input_tokens=100))
    sibling = SessionStore(root, other)
    await sibling.append(
        "same", "r", AssistantMessage(content="reply"), usage=ModelUsage(input_tokens=100, cache_read_tokens=75)
    )
    own_file = store.session_path("same")
    captured = own_file.read_bytes()
    monkeypatch.setattr(paths, "DEFAULT_STORE", root)
    monkeypatch.setattr(branch_cache, "MAX_READ_BYTES", len(captured) + 1)
    real = SessionStore.parse_branch_cache
    reads = []

    def parse(path, session_id, data):
        reads.append(path)
        return real(path, session_id, data)

    monkeypatch.setattr(SessionStore, "parse_branch_cache", staticmethod(parse))
    reader = BranchCacheReader()
    target = ((str(other), "same"), (str(local), "sam"), ("relative", "same"), (str(other), "../same"))
    assert reader.read(root, local, ("same",), target) == ({"same": BranchCache(0, 100, 1)}, {})
    assert reads == [own_file]
    assert reader.read(root, local, ("same",), target) == (
        {"same": BranchCache(0, 100, 1)},
        {(str(other), "same"): BranchCache(75, 100, 1)},
    )
    assert reads == [own_file, sibling.session_path("same")]
    reader.read(root, local, ("same",), target)
    assert len(reads) == 2
    assert own_file.read_bytes() == captured

    monkeypatch.setattr(branch_cache, "MAX_READ_BYTES", 1024 * 1024)
    header, answer = map(json.loads, captured.splitlines())
    del answer["usage"]["cache_reported"]
    own_file.write_text("\n".join(map(json.dumps, (header, answer))) + "\n", encoding="utf-8")
    assert reader.read(root, local, ("same",), ())[0] == {"same": BranchCache(0, 100, 1, False)}
    header["session_id"] = "wrong-origin"
    own_file.write_text("\n".join(map(json.dumps, (header, answer))) + "\n", encoding="utf-8")
    assert reader.read(root, local, ("same",), ())[0] == {}
    reader.read(root, local, ("same",), ())
    assert len(reads) == 4, "a malformed or mismatched file is also cached by stamp"

    monkeypatch.setattr(branch_cache, "MAX_FILE_BYTES", 1)
    assert BranchCacheReader().read(root, local, ("same",), target) == ({}, {})
    assert len(reads) == 4


async def test_recovery_rejects_a_workspace_replaced_after_owner_verification(tmp_path, monkeypatch):
    from zettcode.engine.storage import layout

    root, workspace = tmp_path / "store", tmp_path / "project"
    store = SessionStore(root, workspace)
    await store.append("same", "r", AssistantMessage(content="reply"), usage=ModelUsage(input_tokens=100))
    replacement = SessionStore(tmp_path / "elsewhere", workspace)
    await replacement.append(
        "same", "r", AssistantMessage(content="reply"), usage=ModelUsage(input_tokens=100, cache_read_tokens=75)
    )
    original = layout.find_owned_workspace_with_stamp

    def swap(root, workspace):
        result = original(root, workspace)
        folder, _ = result
        folder.rename(root / "displaced")
        replacement.workspace_dir.rename(folder)
        return result

    monkeypatch.setattr(layout, "find_owned_workspace_with_stamp", swap)
    assert BranchCacheReader().read(root, workspace, ("same",), ()) == ({}, {})

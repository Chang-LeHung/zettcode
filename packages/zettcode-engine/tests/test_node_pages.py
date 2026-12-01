"""Raw-node pagination is a backward file read, not a full tree sliced afterwards."""

import io
import json
from pathlib import Path

import pytest
from zett_agent.extensions.events import MessageTiming
from zett_agent.messages import ToolMessage, UserMessage

from zettcode.engine.storage import SessionStore, now
from zettcode.engine.storage.pages import CHUNK_BYTES, NodeCursor, _backwards
from zettcode.engine.storage.records import MessageLine


def record(index, *, tool=False):
    return (
        MessageLine(
            id=str(index),
            parent=str(index - 1) if index else None,
            session_id="s",
            request_id="r",
            message=(
                ToolMessage(content="x" * 100_000, tool_call_id="call", name="read", success=True)
                if tool
                else UserMessage(content=f"prompt {index}"),
            ),
            timing=MessageTiming.instant(),
            created_at=now(),
        )
        .model_dump_json()
        .encode()
        + b"\n"
    )


def test_large_log_reads_bounded_recent_bytes_and_no_full_tree(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "store", tmp_path)
    path = store.session_path("s")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(record(i) for i in range(10_000)))
    original = Path.open
    reads = []

    class Watched:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size=-1):
            assert 0 <= size <= CHUNK_BYTES
            data = self.handle.read(size)
            reads.append(len(data))
            return data

    def opened(self, *args, **kwargs):
        handle = original(self, *args, **kwargs)
        return Watched(handle) if self == path else handle

    def forbidden(*args, **kwargs):
        pytest.fail("pagination called full read")

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(store, "read", forbidden)
    recent = store.nodes_page("s", limit=10)
    assert [node.id for node in recent.nodes] == [str(i) for i in range(9990, 10_000)]
    assert sum(reads) <= CHUNK_BYTES
    assert all(not node.message.decoded for node in recent.nodes)
    earlier = store.nodes_page("s", cursor=recent.cursor, limit=10)
    assert [node.id for node in earlier.nodes] == [str(i) for i in range(9980, 9990)]
    assert sum(reads) <= 2 * CHUNK_BYTES
    assert recent.cursor.offset > earlier.cursor.offset
    assert not store._sessions and not store._readings


@pytest.mark.parametrize("ending", [b"", b"\n\n", b'{"kind":', b'{"kind":\n\n'])
def test_pages_skip_blank_header_head_compaction_and_torn_last_record(tmp_path, ending):
    store = SessionStore(tmp_path / "store", tmp_path)
    path = store.session_path("s")
    path.parent.mkdir(parents=True)
    path.write_bytes(
        b'\n{"kind":"session"}\n'
        + record(0)
        + b'\n{"kind":"compaction"}\n'
        + record(1)
        + b'{"kind":"head","head_id":"0"}\n'
        + record(2).rstrip(b"\n")
        + b"\n"
        + ending
    )
    cursor = None
    ids = []
    while True:
        page = store.nodes_page("s", cursor=cursor, limit=1)
        ids[:0] = [node.id for node in page.nodes]
        cursor = page.cursor
        if cursor is None:
            break
    assert ids == ["0", "1", "2"]


def test_pages_empty_no_header_complete_trailing_and_cursor_session_capture(tmp_path):
    store = SessionStore(tmp_path / "store", tmp_path)
    assert store.nodes_page("s").nodes == ()
    path = store.session_path("s")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\n\n")
    assert store.nodes_page("s").cursor is None
    path.write_bytes(record(0) + record(1).rstrip(b"\n"))
    page = store.nodes_page("s", limit=1)
    assert page.nodes[0].id == "1"
    with path.open("ab") as handle:
        handle.write(b"\n" + record(2))
    assert [node.id for node in store.nodes_page("s", cursor=page.cursor).nodes] == ["0"]
    with pytest.raises(ValueError, match="another session"):
        store.nodes_page("s", cursor=NodeCursor("other", 10))
    with pytest.raises(ValueError, match="shortened"):
        store.nodes_page("s", cursor=NodeCursor("s", path.stat().st_size + 1))


def test_reverse_lines_across_chunks_and_huge_payload_remains_undecoded(tmp_path):
    data = b"\n" + b"a" * (CHUNK_BYTES * 4 + 7) + b"\nlast"
    assert list(_backwards(io.BytesIO(data), len(data))) == [
        (len(data) - 4, b"last"),
        (1, b"a" * (CHUNK_BYTES * 4 + 7)),
    ]
    store = SessionStore(tmp_path / "store", tmp_path)
    path = store.session_path("s")
    path.parent.mkdir(parents=True)
    path.write_bytes(record(0) + record(1, tool=True))
    page = store.nodes_page("s", limit=1)
    assert page.nodes[0].id == "1" and not page.nodes[0].message.decoded
    assert json.loads(page.nodes[0].model_dump_json())["message"][0]["kind"] == 4


def test_corruption_before_last_record_is_reported(tmp_path):
    store = SessionStore(tmp_path / "store", tmp_path)
    path = store.session_path("s")
    path.parent.mkdir(parents=True)
    path.write_bytes(record(0) + b"invalid\n" + record(1))
    with pytest.raises(ValueError, match="byte"):
        store.nodes_page("s")

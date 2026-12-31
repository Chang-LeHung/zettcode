"""Tests for atomic session log appends, ENOSPC rollback, and torn-tail self-healing."""

from __future__ import annotations

import errno
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from zett_agent.messages import AssistantMessage, UserMessage

from zettcode.engine.storage import layout as layout_module
from zettcode.engine.storage import ledger as ledger_module
from zettcode.engine.storage import metadata as metadata_module
from zettcode.engine.storage import store as store_module
from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, SessionMetadata, read_session_metadata
from zettcode.engine.storage.records import MessageLine, now
from zettcode.engine.storage.store import SessionStore, _last_nonblank_line_span, _read_exact


class _PartialFailingFile:
    """Wrap a real binary file handle so writes inject a partial write followed by an exception."""

    def __init__(self, inner, *, fail_after_bytes: int, error: BaseException, short_zero: bool = False) -> None:
        self._inner = inner
        self._fail_after_bytes = fail_after_bytes
        self._error = error
        self._short_zero = short_zero
        self._written = 0

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._inner.__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def write(self, data):
        raw = bytes(data)
        remaining = self._fail_after_bytes - self._written
        if remaining > 0:
            chunk = raw[:remaining]
            written = self._inner.write(chunk)
            self._written += written or 0
            if len(chunk) < len(raw):
                return written
            return written
        if self._short_zero:
            return 0
        raise self._error


async def test_enospc_mid_append_rolls_back_partial_bytes_and_subsequent_appends_stay_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A disk-full error after partial bytes never leaves a torn line or corrupts subsequent retries."""
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="first"))
    second = await store.append("s1", "r1", AssistantMessage(content="second"))
    path = store.session_path("s1")
    before = path.read_bytes()

    real_open = Path.open
    fail = True

    def failing_open(self: Path, mode: str = "r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if fail and self == path and "a" in mode:
            return _PartialFailingFile(
                handle,
                fail_after_bytes=48,
                error=OSError(errno.ENOSPC, "No space left on device"),
            )
        return handle

    monkeypatch.setattr(Path, "open", failing_open)

    with pytest.raises(OSError) as exc_info:
        await store.append("s1", "r2", UserMessage(content="x" * 20_000))
    assert exc_info.value.errno == errno.ENOSPC

    # Exact rollback: zero torn bytes remain on disk.
    assert path.read_bytes() == before
    assert [line.id for line in SessionStore(tmp_path).read("s1").messages] == [first, second]

    # Once space returns, retries and further turns append cleanly without mid-file corruption.
    fail = False
    third = await store.append("s1", "r3", UserMessage(content="retry"))
    fourth = await store.append("s1", "r3", AssistantMessage(content="recovered"))

    fresh = SessionStore(tmp_path).read("s1")
    assert [line.id for line in fresh.messages] == [first, second, third, fourth]
    assert [line.message[0].content for line in fresh.branch()] == ["first", "second", "retry", "recovered"]


async def test_short_zero_write_and_keyboard_interrupt_roll_back_partial_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="stable"))
    path = store.session_path("s1")
    before = path.read_bytes()

    real_open = Path.open

    # 1) Short write returning 0 after partial bytes.
    def short_open(self: Path, mode: str = "r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if self == path and "a" in mode:
            return _PartialFailingFile(handle, fail_after_bytes=32, error=OSError("unused"), short_zero=True)
        return handle

    monkeypatch.setattr(Path, "open", short_open)
    with pytest.raises(OSError, match="Short write"):
        await store.append("s1", "r2", AssistantMessage(content="short"))
    assert path.read_bytes() == before

    # 2) BaseException (KeyboardInterrupt) after partial bytes.
    def interrupt_open(self: Path, mode: str = "r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if self == path and "a" in mode:
            return _PartialFailingFile(handle, fail_after_bytes=24, error=KeyboardInterrupt())
        return handle

    monkeypatch.setattr(Path, "open", interrupt_open)
    with pytest.raises(KeyboardInterrupt):
        await store.append("s1", "r3", AssistantMessage(content="interrupted"))
    assert path.read_bytes() == before
    assert [line.id for line in SessionStore(tmp_path).read("s1").messages] == [first]


async def test_enospc_on_durable_rewind_fsync_rolls_back_head_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="one"))
    second = await store.append("s1", "r1", AssistantMessage(content="two"))
    path = store.session_path("s1")
    before = path.read_bytes()

    real_open = Path.open
    conv_fds: set[int] = set()

    def track_open(self: Path, mode: str = "r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if self == path and "a" in mode:
            conv_fds.add(handle.fileno())
        return handle

    real_fsync = os.fsync

    def fail_fsync(fd: int) -> None:
        if fd in conv_fds:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_fsync(fd)

    monkeypatch.setattr(Path, "open", track_open)
    monkeypatch.setattr(os, "fsync", fail_fsync)

    with pytest.raises(OSError) as exc_info:
        store.rewind("s1", first)
    assert exc_info.value.errno == errno.ENOSPC

    assert path.read_bytes() == before
    assert SessionStore(tmp_path).read("s1").head_id == second


async def test_enospc_on_brand_new_session_leaves_no_corrupt_or_empty_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = SessionStore(tmp_path)
    path = store.session_path("fresh")
    real_open = Path.open
    fail = True

    def failing_open(self: Path, mode: str = "r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if fail and self == path and "a" in mode:
            return _PartialFailingFile(
                handle,
                fail_after_bytes=16,
                error=OSError(errno.ENOSPC, "No space left on device"),
            )
        return handle

    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(OSError) as exc_info:
        await store.append("fresh", "r1", UserMessage(content="hello"))
    assert exc_info.value.errno == errno.ENOSPC
    assert not path.exists()
    assert store.exists("fresh") is False

    fail = False
    first = await store.append("fresh", "r2", UserMessage(content="hello again"))
    fresh = SessionStore(tmp_path).read("fresh")
    assert fresh.header is not None
    assert [line.id for line in fresh.messages] == [first]


@pytest.mark.parametrize(
    "torn_tail",
    [
        b'{"kind": "message", "id": "half',
        '{"kind": "message", "id": "中'.encode()[:-1],
        b"{broken\n",
        b"{broken\n\n",
        b"{broken\n   ",
    ],
)
async def test_appending_after_a_preexisting_torn_tail_self_heals_instead_of_corrupting_middle_line(
    tmp_path: Path, torn_tail: bytes
):
    """A torn tail left by SIGKILL/power-loss/older ENOSPC is truncated before appending, not buried mid-file."""
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="one"))
    second = await store.append("s1", "r1", AssistantMessage(content="two"))
    path = store.session_path("s1")
    with path.open("ab") as handle:
        handle.write(torn_tail)

    # A new worker resumes, reads the session (tolerating the torn tail), and appends two more messages.
    resumed = SessionStore(tmp_path)
    assert [line.id for line in resumed.read("s1").messages] == [first, second]
    third = await resumed.append("s1", "r2", UserMessage(content="three"))
    fourth = await resumed.append("s1", "r2", AssistantMessage(content="four"))

    # Another fresh reader sees all four valid records with zero mid-file corruption.
    reloaded = SessionStore(tmp_path).read("s1")
    assert [line.id for line in reloaded.messages] == [first, second, third, fourth]
    assert [line.message[0].content for line in reloaded.branch()] == ["one", "two", "three", "four"]


@pytest.mark.parametrize("torn_header", [b'{"kind": "session", "ver', b"{broken\n"])
async def test_appending_after_a_torn_header_self_heals(tmp_path: Path, torn_header: bytes):
    store = SessionStore(tmp_path)
    path = store.session_path("s1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(torn_header)

    first = await store.append("s1", "r1", UserMessage(content="recovered"))
    second = await store.append("s1", "r1", AssistantMessage(content="ok"))

    reloaded = SessionStore(tmp_path).read("s1")
    assert reloaded.header is not None
    assert [line.id for line in reloaded.messages] == [first, second]


async def test_appending_after_complete_final_line_missing_newline_preserves_both_records(tmp_path: Path):
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="one"))
    second = await store.append("s1", "r1", AssistantMessage(content="two"))
    path = store.session_path("s1")
    path.write_bytes(path.read_bytes().rstrip(b"\n"))

    resumed = SessionStore(tmp_path)
    third = await resumed.append("s1", "r2", UserMessage(content="three"))
    fourth = await resumed.append("s1", "r2", AssistantMessage(content="four"))

    reloaded = SessionStore(tmp_path).read("s1")
    assert [line.id for line in reloaded.messages] == [first, second, third, fourth]


async def test_torn_tail_followed_by_blank_lines_and_spaces_is_tolerated_without_shifting_incremental_offset(
    tmp_path: Path,
):
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="one"))
    path = store.session_path("s1")
    good_size = path.stat().st_size
    with path.open("ab") as handle:
        handle.write(b"{broken\n   ")

    fresh = SessionStore(tmp_path)
    session = fresh.read("s1")
    assert [line.id for line in session.messages] == [first]
    assert fresh._readings["s1"].offset == good_size
    assert fresh._readings["s1"].torn_offset == good_size


async def test_genuine_mid_file_corruption_still_raises(tmp_path: Path):
    store = SessionStore(tmp_path)
    await store.append("s1", "r1", UserMessage(content="one"))
    await store.append("s1", "r1", AssistantMessage(content="two"))
    path = store.session_path("s1")
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(lines[0] + b"{corrupt\n" + lines[1] + lines[2])

    with pytest.raises(ValueError, match="Corrupt session file"):
        SessionStore(tmp_path).read("s1")


def test_claim_workspace_write_failure_leaves_no_truncated_owner_note_or_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    folder = tmp_path / "workspace"
    folder.mkdir()

    def fail_replace(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(layout_module.os, "replace", fail_replace)
    layout_module.claim_workspace(folder, tmp_path / "project")

    assert not (folder / layout_module.OWNER_FILE).exists()
    assert not list(folder.glob("*.tmp"))


def test_metadata_and_ledger_atomic_writes_clean_up_temp_files_on_base_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    meta_path = tmp_path / "s1" / SESSION_METADATA_FILE
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    first = SessionMetadata(session_id="s1", created_at=now, updated_at=now, title="old")
    assert metadata_module.write_session_metadata(meta_path, first) is True

    def interrupt_replace(src, dst):
        raise KeyboardInterrupt()

    monkeypatch.setattr(metadata_module.os, "replace", interrupt_replace)
    with pytest.raises(KeyboardInterrupt):
        metadata_module.write_session_metadata(meta_path, first.model_copy(update={"title": "new"}))
    assert read_session_metadata(meta_path, "s1") == first
    assert not list(meta_path.parent.glob("*.tmp"))

    ledger_path = tmp_path / "usage.json"
    monkeypatch.setattr(ledger_module.os, "replace", interrupt_replace)
    with pytest.raises(KeyboardInterrupt):
        ledger_module._write_json(ledger_path, {"version": 5})
    assert not ledger_path.exists()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize(
    "torn_tail",
    [
        b"{broken\n   ",
        b"{broken\n",
        b"{broken\n\n  \n",
        b'{"kind": "message", "id": "half',
    ],
)
async def test_torn_tail_self_heals_when_readings_cache_is_absent_or_forgotten(tmp_path: Path, torn_tail: bytes):
    """When ``_readings`` is cleared before ``_append_line``, ``_prepare_append`` still truncates torn lines."""
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="one"))
    second = await store.append("s1", "r1", AssistantMessage(content="two"))
    path = store.session_path("s1")
    with path.open("ab") as handle:
        handle.write(torn_tail)

    # Clear both caches right before _append_line so _prepare_append runs with known=None.
    store._forget("s1")
    assert "s1" not in store._readings
    assert "s1" not in store._sessions

    from zett_agent.extensions.events import MessageTiming

    third_line = MessageLine(
        id="m-third",
        parent=second,
        session_id="s1",
        request_id="r2",
        message=(UserMessage(content="three"),),
        timing=MessageTiming.instant(),
        created_at=now(),
    )
    store._append_line("s1", third_line)
    fourth = await store.append("s1", "r2", AssistantMessage(content="four"))

    reloaded = SessionStore(tmp_path).read("s1")
    assert [line.id for line in reloaded.messages] == [first, second, "m-third", fourth]
    assert [line.message[0].content for line in reloaded.branch()] == ["one", "two", "three", "four"]


async def test_prepare_append_or_ftruncate_failure_invalidates_cache_and_unlinks_new_zero_byte_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1) Failure inside ftruncate during _prepare_append invalidates _sessions and _readings.
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="one"))
    path = store.session_path("s1")
    with path.open("ab") as handle:
        handle.write(b"{broken\n")

    store.read("s1")
    assert "s1" in store._sessions
    assert "s1" in store._readings

    def fail_ftruncate(fd: int, length: int) -> None:
        raise OSError(errno.EIO, "ftruncate I/O failure")

    monkeypatch.setattr(os, "ftruncate", fail_ftruncate)
    with pytest.raises(OSError) as exc_info:
        await store.append("s1", "r2", AssistantMessage(content="two"))
    assert exc_info.value.errno == errno.EIO
    assert "s1" not in store._sessions
    assert "s1" not in store._readings
    assert [line.id for line in SessionStore(tmp_path).read("s1").messages] == [first]

    # 2) Failure inside _prepare_append on a brand-new session unlinks the newly created 0-byte file.
    fresh_path = store.session_path("brand-new")

    def fail_prepare(self, session_id: str, handle, fd: int, payload: bytes):
        if session_id == "brand-new":
            raise OSError(errno.EIO, "prepare failure")
        return 0, payload

    monkeypatch.setattr(SessionStore, "_prepare_append", fail_prepare)
    with pytest.raises(OSError) as exc_info_new:
        await store.append("brand-new", "r1", UserMessage(content="hello"))
    assert exc_info_new.value.errno == errno.EIO
    assert not fresh_path.exists()
    assert "brand-new" not in store._sessions
    assert "brand-new" not in store._readings


async def test_large_torn_tail_replaced_by_small_record_under_same_mtime_never_lets_stale_read_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Shrinking a 64 KB torn tail to append a ~200 B record within the same mtime_ns tick never restores stale read."""
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="initial"))
    path = store.session_path("s1")
    with path.open("ab") as handle:
        handle.write(b'{"kind": "message", "id": "' + (b"x" * 65_536))

    fixed_mtime_ns = 1_700_000_000_000_000_000
    monkeypatch.setattr(
        SessionStore,
        "_stamp",
        staticmethod(lambda target: (fixed_mtime_ns, target.stat().st_size)),
    )

    real_read_from = store._read_from
    interleaved_id: list[str] = []
    triggered = False

    def racing_read_from(target: Path, known):
        nonlocal triggered
        result = real_read_from(target, known)
        if not triggered:
            triggered = True
            from zett_agent.extensions.events import MessageTiming

            # Populate cache as if a prior read was present, then run _append_line which shrinks 64 KB -> ~200 B!
            store._sessions["s1"] = ((fixed_mtime_ns, target.stat().st_size), result[0])
            store._readings["s1"] = result[1]
            small_line = MessageLine(
                id="m-small",
                parent=first,
                session_id="s1",
                request_id="r2",
                message=(AssistantMessage(content="ok"),),
                timing=MessageTiming.instant(),
                created_at=now(),
            )
            store._append_line("s1", small_line)
            interleaved_id.append(small_line.id)
        return result

    monkeypatch.setattr(store, "_read_from", racing_read_from)

    returned = store.read("s1")
    assert interleaved_id == ["m-small"]
    assert [line.id for line in returned.messages] == [first, "m-small"]
    assert [line.id for line in store.read("s1").messages] == [first, "m-small"]


class _ShortReadingFile:
    """Wrap a binary handle so every ``read(n)`` returns at most ``max_chunk`` bytes per call."""

    def __init__(self, inner, *, max_chunk: int = 7) -> None:
        self._inner = inner
        self._max_chunk = max_chunk

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._inner.__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._inner.read()
        return self._inner.read(min(size, self._max_chunk))


async def test_short_raw_fileio_reads_are_reassembled_by_read_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    payload = b"0123456789abcdefghijklmnopqrstuvwxyz" * 50
    sample = tmp_path / "sample.bin"
    sample.write_bytes(payload)
    with sample.open("rb", buffering=0) as raw:
        wrapped = _ShortReadingFile(raw, max_chunk=5)
        assert _read_exact(wrapped, len(payload)) == payload
        wrapped.seek(0)
        assert _read_exact(wrapped, len(payload) + 100) == payload
        assert _read_exact(wrapped, 0) == b""

    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="alpha " * 40))
    second = await store.append("s1", "r1", AssistantMessage(content="beta " * 40))
    path = store.session_path("s1")
    with path.open("ab") as handle:
        handle.write(b"{broken-torn-line\n   ")

    real_open = Path.open

    def short_open(self: Path, mode: str = "r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if self == path and "b" in mode:
            return _ShortReadingFile(handle, max_chunk=7)
        return handle

    monkeypatch.setattr(Path, "open", short_open)

    store._forget("s1")
    assert [line.id for line in store.read("s1").messages] == [first, second]
    store._forget("s1")
    third = await store.append("s1", "r2", UserMessage(content="gamma " * 40))

    reloaded = SessionStore(tmp_path).read("s1")
    assert [line.id for line in reloaded.messages] == [first, second, third]


async def test_healthy_append_with_forgotten_cache_scans_only_last_tail_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = SessionStore(tmp_path)
    for idx in range(25):
        await store.append("s1", f"r{idx}", UserMessage(content=f"msg-{idx}-" + ("z" * 1500)))
    path = store.session_path("s1")
    total_size = path.stat().st_size
    assert total_size > 32 * 1024

    store._forget("s1")
    read_bytes_count = 0
    real_open = Path.open

    class _CountingHandle:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def read(self, size: int = -1) -> bytes:
            nonlocal read_bytes_count
            data = self._inner.read(size)
            read_bytes_count += len(data)
            return data

    def spy_open(self: Path, mode: str = "r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if self == path and "a" in mode:
            return _CountingHandle(handle)
        return handle

    monkeypatch.setattr(Path, "open", spy_open)

    from zett_agent.extensions.events import MessageTiming

    store._append_line(
        "s1",
        MessageLine(
            id="m-tail",
            parent=None,
            session_id="s1",
            request_id="r-tail",
            message=(UserMessage(content="tail"),),
            timing=MessageTiming.instant(),
            created_at=now(),
        ),
    )
    assert read_bytes_count <= 16 * 1024 + 64
    assert read_bytes_count < total_size // 2


async def test_consecutive_appends_hit_o1_clean_eof_fast_path_on_new_and_resumed_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Healthy consecutive appends on brand-new and resumed sessions never scan or re-parse previous records."""
    span_calls = 0
    real_span = store_module._last_nonblank_line_span

    def spy_span(handle, size: int):
        nonlocal span_calls
        span_calls += 1
        return real_span(handle, size)

    monkeypatch.setattr(store_module, "_last_nonblank_line_span", spy_span)

    # 1) Brand-new session: header + multiple consecutive messages hit _clean_eof without scanning.
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="one"))
    second = await store.append("s1", "r1", AssistantMessage(content="two"))
    third = await store.append("s1", "r2", UserMessage(content="three"))
    assert span_calls == 0
    assert "s1" in store._clean_eof

    # 2) Resumed session: clean read seeds _clean_eof, so subsequent appends also stay O(1).
    resumed = SessionStore(tmp_path)
    assert [line.id for line in resumed.read("s1").messages] == [first, second, third]
    assert "s1" in resumed._clean_eof
    fourth = await resumed.append("s1", "r2", AssistantMessage(content="four"))
    fifth = await resumed.append("s1", "r3", UserMessage(content="five"))
    assert span_calls == 0

    # 3) An external torn append invalidates the _clean_eof watermark even without an intervening read();
    #    _append_line falls back to _last_nonblank_line_span to self-heal, then subsequent appends return to O(1).
    from zett_agent.extensions.events import MessageTiming

    with resumed.session_path("s1").open("ab") as handle:
        handle.write(b'{"kind": "message", "id": "torn')
    sixth = "m-sixth"
    resumed._append_line(
        "s1",
        MessageLine(
            id=sixth,
            parent=fifth,
            session_id="s1",
            request_id="r3",
            message=(AssistantMessage(content="six"),),
            timing=MessageTiming.instant(),
            created_at=now(),
        ),
    )
    assert span_calls == 1
    seventh = await resumed.append("s1", "r4", UserMessage(content="seven"))
    assert span_calls == 1

    reloaded = SessionStore(tmp_path).read("s1")
    assert [line.id for line in reloaded.messages] == [first, second, third, fourth, fifth, sixth, seventh]

    # 4) _forget and delete_session both clear _clean_eof.
    resumed._forget("s1")
    assert "s1" not in resumed._clean_eof
    resumed.read("s1")
    assert "s1" in resumed._clean_eof
    assert resumed.delete_session("s1") is True
    assert "s1" not in resumed._clean_eof


async def test_last_nonblank_line_span_handles_large_multichunk_valid_and_torn_records(tmp_path: Path):
    """A >100 KiB single JSON record and a >100 KiB torn tail are located and healed accurately in O(N)."""
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="small"))
    big_content = "A" * 140_000
    second = await store.append("s1", "r1", AssistantMessage(content=big_content))
    path = store.session_path("s1")
    raw = path.read_bytes()
    assert len(raw) > 140_000

    # Verify exact span on the >140 KiB valid JSON record, including when trailing blank lines exist.
    lines = raw.split(b"\n")
    expected_line = lines[-2]
    expected_start = len(raw) - len(expected_line) - 1
    expected_end = len(raw) - 1
    with path.open("rb") as handle:
        span = _last_nonblank_line_span(handle, len(raw))
    assert span == (expected_start, expected_end, expected_line)

    padded = raw + b"\n   \n\t  "
    padded_file = tmp_path / "padded.jsonl"
    padded_file.write_bytes(padded)
    with padded_file.open("rb") as handle:
        assert _last_nonblank_line_span(handle, len(padded)) == (expected_start, expected_end, expected_line)

    # Verify a single >140 KiB line with no newline at all (start == 0).
    single_line = b'{"kind": "message", "id": "' + (b"B" * 140_000)
    single_file = tmp_path / "single.jsonl"
    single_file.write_bytes(single_line + b"   ")
    with single_file.open("rb") as handle:
        assert _last_nonblank_line_span(handle, len(single_line) + 3) == (0, len(single_line), single_line)

    # Append a >140 KiB torn tail, forget caches, and verify clean truncation + subsequent append.
    with path.open("ab") as handle:
        handle.write(b'{"kind": "message", "id": "' + (b"x" * 140_000) + b"\n  ")
    store._forget("s1")
    third = await store.append("s1", "r2", UserMessage(content="after-big-torn"))

    reloaded = SessionStore(tmp_path).read("s1")
    assert [line.id for line in reloaded.messages] == [first, second, third]
    assert reloaded.messages[1].message[0].content == big_content
    assert reloaded.messages[2].message[0].content == "after-big-torn"


async def test_known_torn_offset_after_valid_record_missing_newline_prepends_newline(tmp_path: Path):
    """When ``known.torn_offset > 0`` follows a valid line lacking ``\\n``, appending inserts ``\\n`` instead of gluing."""
    store = SessionStore(tmp_path)
    first = await store.append("s1", "r1", UserMessage(content="one"))
    second = await store.append("s1", "r1", AssistantMessage(content="two"))
    path = store.session_path("s1")

    # Strip the trailing newline from the valid final record and read it so _readings ends on b"}".
    without_nl = path.read_bytes().rstrip(b"\n")
    assert not without_nl.endswith(b"\n")
    path.write_bytes(without_nl)

    resumed = SessionStore(tmp_path)
    assert [line.id for line in resumed.read("s1").messages] == [first, second]
    assert resumed._readings["s1"].offset == len(without_nl)
    assert resumed._readings["s1"].torn_offset is None

    # Append a torn fragment directly after b"}" without a newline, then read again so known.torn_offset == len(without_nl).
    with path.open("ab") as handle:
        handle.write(b'{"kind": "message", "id": "partial')
    assert [line.id for line in resumed.read("s1").messages] == [first, second]
    assert resumed._readings["s1"].torn_offset == len(without_nl)

    # Appending must truncate the torn tail AND prepend b"\n" so the new record is never glued onto `second`.
    third = await resumed.append("s1", "r2", UserMessage(content="three"))
    fourth = await resumed.append("s1", "r2", AssistantMessage(content="four"))

    reloaded = SessionStore(tmp_path).read("s1")
    assert [line.id for line in reloaded.messages] == [first, second, third, fourth]
    assert [line.message[0].content for line in reloaded.branch()] == ["one", "two", "three", "four"]

"""Type stubs for the optional Rust ``_session_core`` PyO3 extension."""

from __future__ import annotations

from typing import TypedDict

class UsageDict(TypedDict):
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cache_reported: bool
    reasoning_tokens: int
    seconds: float
    requests: int
    context_tokens: int

class TimingsDict(TypedDict):
    read_ms: float
    range_ms: float
    parse_ms: float
    combine_ms: float
    branch_ms: float
    usage_ms: float
    window_select_ms: float
    window_copy_ms: float
    lines: int
    window_lines: int
    cache_hit: bool

class SessionWindowDict(TypedDict):
    window: bytes
    usage: UsageDict
    branch_len: int
    window_start: int

class SessionWindowProfileDict(SessionWindowDict):
    timings: TimingsDict

class SessionContextDict(TypedDict):
    context: bytes
    context_tokens: int

class LedgerScanDict(TypedDict):
    rows: list[list[object]]
    entries: int
    offset: int

def load_session_window(path: str, max_entries: int, window_slack: int) -> SessionWindowDict | None: ...
def load_session_window_profile(path: str, max_entries: int, window_slack: int) -> SessionWindowProfileDict | None: ...
def load_session_context(path: str) -> SessionContextDict | None: ...
def scan_ledger(path: str, start_offset: int) -> LedgerScanDict | None: ...

"""Regression tests for MonitorExtension incremental call counting."""

from __future__ import annotations

import json
from pathlib import Path

from zettcode.monitor.recorder import CALLS_FILE, MonitorExtension


def test_monitor_count_after_local_and_external_appends_and_partial_lines(tmp_path: Path) -> None:
    ext = MonitorExtension(root=tmp_path)
    sid = "sess-1"
    path = ext.folder(sid) / CALLS_FILE

    # Local appends update offset so subsequent external appends never double-count.
    ext._append(sid, {"ok": True})
    assert ext.count(sid) == 1
    ext._append(sid, {"ok": True})
    assert ext.count(sid) == 2

    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"number": 3, "ok": True}) + "\n")
    assert ext.count(sid) == 3

    # Partial trailing line without newline is not skipped permanently once completed.
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"number": 4, "ok": ')
    assert ext.count(sid) == 3
    with path.open("a", encoding="utf-8") as handle:
        handle.write("true}\n")
    assert ext.count(sid) == 4

    # Replacing the file (new inode) resets the count instead of seeking into the new file.
    replacement = ext.folder(sid) / "calls.tmp"
    replacement.write_text(json.dumps({"number": 1, "ok": True}) + "\n", encoding="utf-8")
    replacement.replace(path)
    assert ext.count(sid) == 1

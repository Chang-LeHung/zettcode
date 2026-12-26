"""The files part: the ``@`` provider and the plugin that registers it."""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path

from zettcode.engine.plugins.loader import PLUGIN_ENTRY_POINT_GROUP
from zettcode.files import FileMentions, FileResources
from zettcode.files.mentions import SKIP_DIRECTORIES


def test_files_are_offered_by_path_and_expanded_to_a_sentence_naming_it(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    files = FileMentions(tmp_path)

    assert [mention.token for mention in files.candidates("app")] == ["@src/app.py"]
    expanded = files.expand("src/app.py")
    assert expanded is not None and "src/app.py" in expanded
    assert files.expand("nothing.py") is None


def test_the_directories_nobody_references_are_not_listed(tmp_path: Path):
    for name in (".git", "node_modules"):
        assert name in SKIP_DIRECTORIES or name.startswith(".")
        (tmp_path / name).mkdir()
        (tmp_path / name / "hidden.txt").write_text("x", encoding="utf-8")

    assert FileMentions(tmp_path).candidates("hidden") == ()


def test_the_plugin_is_a_part_of_the_agent_found_through_its_entry_point_group():
    found = {point.name: point for point in entry_points(group=PLUGIN_ENTRY_POINT_GROUP)}

    assert found["files"].value == "zettcode.files.plugin:FileResources"

    assert FileResources.name == "files" and FileResources.setting is None, (
        "no setting: `[plugins] disable` is its switch"
    )


async def test_file_mentions_warm_and_refresh_nonblocking_on_running_loop(tmp_path: Path):
    import asyncio

    (tmp_path / "alpha.py").write_text("x = 1\n", encoding="utf-8")
    now = [0.0]
    ready = asyncio.Event()
    files = FileMentions(tmp_path, clock=lambda: now[0])

    files.warm(on_ready=ready.set)
    await asyncio.wait_for(ready.wait(), timeout=2.0)
    assert [mention.name for mention in files.candidates("alpha")] == ["alpha.py"]

    # After TTL expires, candidates() returns the cached list immediately without blocking
    # and refreshes the new file in the background.
    (tmp_path / "beta.py").write_text("y = 2\n", encoding="utf-8")
    ready.clear()
    now[0] = 60.0
    assert [mention.name for mention in files.candidates("alpha")] == ["alpha.py"]
    await asyncio.wait_for(ready.wait(), timeout=2.0)
    assert [mention.name for mention in files.candidates("beta")] == ["beta.py"]


def test_mention_provider_base_warm_is_a_noop():
    from zettcode.mention import Mention, MentionProvider

    class _Dummy(MentionProvider):
        kind = "dummy"

        def candidates(self, query: str):
            return (Mention("@a", "dummy", "a", "desc"),)

        def expand(self, name: str):
            return None

    _Dummy().warm(on_ready=lambda: None)

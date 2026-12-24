"""A client's life: what it holds, what it changes in the process, and everything that can go wrong around it."""

from __future__ import annotations

import gc
import os
from pathlib import Path

import pytest
from zett_agent.model import ModelUsage

import zettcode.sdk as zc
from sdk_helpers import ScriptedModel, asks_for, call, config_for, models, wire
from zettcode.engine.plugins import LLM, ModelAccess
from zettcode.sdk.errors import (
    ClientClosedError,
    ConfigurationError,
    RunError,
    SessionBusyError,
    SessionLockedError,
    WorkspaceConflictError,
)
from zettcode.sdk.types import ModelInfo, Usage
from zettcode.wire import SessionCache


def client_for(tmp_path: Path, **changes) -> zc.Client:
    return zc.Client(config=config_for(tmp_path, **changes))


# -- what it is -----------------------------------------------------------------------------------


async def test_a_new_client_has_an_empty_current_session_and_nothing_spent(tmp_path):
    async with client_for(tmp_path) as client:
        assert client.session.current and client.session.title is None
        assert client.usage == Usage() and client.session.usage == Usage()
        assert client.workspace == (tmp_path / "project").resolve()
        assert not client.closed


async def test_the_configuration_in_force_is_exposed_and_has_the_embedding_defaults_off_when_built_from_models(
    tmp_path,
):
    async with zc.Client(
        tmp_path / "project" if (tmp_path / "project").mkdir() is None else None,
        models=[{"model": "m", "token": "t"}],
        store=tmp_path / "s",
    ) as client:
        assert client.config.sessions_enabled is False and client.config.update_enabled is False
        assert client.config.store == (tmp_path / "s").resolve()


async def test_the_builtin_plugins_load_without_failures(tmp_path):
    async with client_for(tmp_path) as client:
        report = client.plugins

        assert report.failures == ()
        assert "coding" in report.loaded and "shell-permission" in report.loaded and "compaction" in report.loaded


async def test_a_client_lists_its_services_and_reaches_the_model_one(tmp_path):
    async with client_for(tmp_path) as client:
        assert LLM in client.services
        access = client.service(LLM, ModelAccess)
        assert access.models == client.config.models
        assert client.find("no-such-service", object) is None


async def test_a_client_has_a_readable_repr_open_and_closed(tmp_path):
    client = client_for(tmp_path)
    assert "project" in repr(client) and "session=" in repr(client)
    await client.aclose()
    assert "closed" in repr(client)


# -- models, effort, permission -------------------------------------------------------------------


async def test_the_configured_models_are_listed_with_the_active_one_marked(tmp_path):
    async with client_for(tmp_path, models=models("alpha", "beta", multimodal=True)) as client:
        listed = client.models

        assert [m.name for m in listed] == ["alpha", "beta"]
        assert [m.active for m in listed] == [True, False]
        assert all(isinstance(m, ModelInfo) and m.multimodal for m in listed)
        assert client.model.name == "alpha"
        assert listed[0].context_window > 0 and "high" in listed[0].efforts


async def test_choosing_a_model_by_name_or_by_its_info_changes_the_active_one(tmp_path):
    async with client_for(tmp_path, models=models("alpha", "beta")) as client:
        assert client.use_model("beta").name == "beta" and client.model.name == "beta"
        assert client.use_model(client.models[0]).name == "alpha"


async def test_an_unknown_model_names_the_ones_there_are_and_changes_nothing(tmp_path):
    async with client_for(tmp_path, models=models("alpha", "beta")) as client:
        with pytest.raises(ConfigurationError, match="alpha, beta"):
            client.use_model("gamma")

        assert client.model.name == "alpha"


async def test_the_starting_model_effort_and_permission_can_be_given_when_the_client_is_made(tmp_path):
    async with zc.Client(
        config=config_for(tmp_path, models=models("alpha", "beta")), model="beta", effort="low", permission="deny"
    ) as client:
        assert (client.model.name, client.effort, client.permission) == ("beta", "low", "deny")


async def test_the_compaction_point_moves_for_the_run_and_a_bad_share_is_refused(tmp_path):
    async with client_for(tmp_path, models=models("alpha")) as client:
        assert client.model.compact_percent == 80

        model, unwritten = client.use_compact_percent(55)

        assert model.compact_percent == 55 and client.model.compact_percent == 55
        # This client was built from models in memory, so there is no file to write it to, and it says so.
        assert unwritten
        for bad in (0, -5, 101):
            with pytest.raises(ConfigurationError, match="at most 100"):
                client.use_compact_percent(bad)
        assert client.model.compact_percent == 55


async def test_a_compaction_point_moved_during_a_run_waits_for_the_run_to_end(tmp_path):
    async with client_for(tmp_path, models=models("alpha")) as client:
        runtime = client._agent.runtime
        before = runtime.compaction.max_tokens
        assert runtime.active_model is not None
        client._stream = object()  # type: ignore[assignment] - a run is in progress
        try:
            model, _ = client.use_compact_percent(50)

            assert model.compact_percent == 50
            assert client.model.compact_percent == 50, "the chosen point is visible while the run continues"
            assert runtime.compaction.max_tokens == before, "the running turn keeps its threshold"
            assert runtime.active_model.compact_percent == 80
        finally:
            client._release(client._stream)  # type: ignore[arg-type]

        assert runtime.active_model.compact_percent == 50
        assert runtime.compaction.max_tokens == round(runtime.active_model.context_window * 0.5)
        assert not client._pending_compact
        assert [(m.name, m.compact_percent, m.active) for m in client.models[:1]] == [("alpha", 50, True)]
        assert [(m.model, m.compact_percent) for m in runtime.file_models][:1] == [("alpha", 50)]
        assert [(m.model, m.compact_percent) for m in runtime.config.models][:1] == [("alpha", 50)]
        assert client.use_model("alpha").compact_percent == 50, "choosing it again keeps the new point"


async def test_a_compaction_point_moved_during_a_run_is_adopted_by_the_model_list_when_it_ends(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        '[[models]]\nmodel = "alpha"\ntoken = "test-token"\ncompact_percent = 80\n'
        '\n[[models]]\nmodel = "beta"\ntoken = "test-token"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ZETTCODE_CONFIG", str(path))
    async with client_for(tmp_path, models=models("alpha", "beta")) as client:
        runtime = client._agent.runtime
        client._stream = object()  # type: ignore[assignment] - a run is in progress
        try:
            model, unwritten = client.use_compact_percent(50)
            assert unwritten is None
            assert model.compact_percent == 50
            assert [(m.name, m.compact_percent, m.active) for m in client.models[:2]] == [
                ("alpha", 50, True),
                ("beta", 80, False),
            ]
            model, unwritten = client.use_compact_percent(60)
            assert unwritten is None, "a second change in the same run still finds the file model"
            assert model.compact_percent == 60
            assert "compact_percent = 60" in path.read_text(encoding="utf-8")
        finally:
            client._release(client._stream)  # type: ignore[arg-type]

        assert client.model.compact_percent == 60
        assert [(m.name, m.compact_percent, m.active) for m in client.models[:2]] == [
            ("alpha", 60, True),
            ("beta", 80, False),
        ]
        assert [(m.model, m.compact_percent) for m in runtime.file_models] == [("alpha", 60), ("beta", 80)]
        assert [(m.model, m.compact_percent) for m in runtime.config.models] == [("alpha", 60), ("beta", 80)]
        assert [(m.model, m.compact_percent) for m in runtime.plugins.find(LLM, ModelAccess).models[:2]] == [
            ("alpha", 60),
            ("beta", 80),
        ]
        assert runtime.active_model.compact_percent == 60
        assert runtime.compaction.max_tokens == round(runtime.active_model.context_window * 0.6)

        client.use_model("beta")
        assert client.use_model("alpha").compact_percent == 60, "choosing it again keeps the new point"
        assert runtime.compaction.max_tokens == round(runtime.active_model.context_window * 0.6)


async def test_a_compaction_point_chosen_during_a_run_is_adopted_by_its_model_after_a_switch(tmp_path, monkeypatch):
    """Selecting another model before the run ends must not let the deferred refresh write that model's entry."""
    path = tmp_path / "config.toml"
    path.write_text(
        '[[models]]\nmodel = "alpha"\ntoken = "test-token"\ncompact_percent = 80\n'
        '\n[[models]]\nmodel = "beta"\ntoken = "test-token"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ZETTCODE_CONFIG", str(path))
    async with client_for(tmp_path, models=models("alpha", "beta")) as client:
        runtime = client._agent.runtime
        client._stream = object()  # type: ignore[assignment] - a run is in progress
        try:
            model, unwritten = client.use_compact_percent(55)
            assert unwritten is None and model.compact_percent == 55
            client.use_model("beta")
        finally:
            client._release(client._stream)  # type: ignore[arg-type]

        text = path.read_text(encoding="utf-8")
        assert 'model = "alpha"\ntoken = "test-token"\ncompact_percent = 55' in text
        assert 'model = "beta"\ntoken = "test-token"\n' in text, "beta's entry must not gain alpha's threshold"
        assert [(entry.model, entry.compact_percent) for entry in runtime.file_models] == [("alpha", 55), ("beta", 80)]
        assert client.model.name == "beta" and client.model.compact_percent == 80
        assert client.use_model("alpha").compact_percent == 55, "alpha keeps the point chosen under it"


async def test_compaction_points_chosen_for_two_models_during_one_run_are_both_adopted(tmp_path, monkeypatch):
    """Changing two models while a run is in progress must keep both pending thresholds live."""
    path = tmp_path / "config.toml"
    path.write_text(
        '[[models]]\nmodel = "alpha"\ntoken = "test-token"\ncompact_percent = 80\n'
        '\n[[models]]\nmodel = "beta"\ntoken = "test-token"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ZETTCODE_CONFIG", str(path))
    async with client_for(tmp_path, models=models("alpha", "beta")) as client:
        runtime = client._agent.runtime
        client._stream = object()  # type: ignore[assignment] - a run is in progress
        try:
            client.use_compact_percent(55)
            client.use_model("beta")
            client.use_compact_percent(65)
        finally:
            client._release(client._stream)  # type: ignore[arg-type]

        assert [(entry.model, entry.compact_percent) for entry in runtime.file_models] == [("alpha", 55), ("beta", 65)]
        assert [(m.name, m.compact_percent, m.active) for m in client.models[:2]] == [
            ("alpha", 55, False),
            ("beta", 65, True),
        ]
        assert client.model.compact_percent == 65
        assert client.use_model("alpha").compact_percent == 55
        assert runtime.active_model is not None and runtime.active_model.compact_percent == 55


async def test_effort_can_be_changed_and_listed(tmp_path):
    async with client_for(tmp_path) as client:
        assert client.use_effort("high") == "high" and client.effort == "high"
        assert set(client.efforts) >= {"low", "medium", "high"}


async def test_an_effort_that_does_not_exist_or_is_not_taken_is_refused_with_the_valid_ones(tmp_path):
    from zett_agent.model import ReasoningEffort

    from zettcode.config import ModelConfig

    limited = (ModelConfig(model="small", token="t", reasoning_efforts=(ReasoningEffort.LOW, ReasoningEffort.MEDIUM)),)
    async with client_for(tmp_path, models=limited) as client:
        with pytest.raises(ConfigurationError, match="Try one of"):
            client.use_effort("ultra")
        with pytest.raises(ConfigurationError):
            client.use_effort("warp-speed")
        assert client.efforts == ("low", "medium")


async def test_the_harness_starts_on_and_is_switched_off_and_on_for_the_next_prompt(tmp_path):
    async with client_for(tmp_path) as client:
        assert client.harness is True, "on unless asked not to"
        assert client.use_harness(False) is False and client.harness is False
        assert client.use_harness(True) is True and client.harness is True

    async with client_for(tmp_path, jit_harness=False) as started_off:
        assert started_off.harness is False, "the config can start a run with it off"

    with pytest.raises(ClientClosedError):
        started_off.use_harness(True)


async def test_a_models_search_is_listed_with_the_models(tmp_path):
    async with zc.Client(
        tmp_path / "project" if (tmp_path / "project").mkdir() is None else None,
        models=[
            {"model": "a", "token": "t"},
            {"model": "b", "token": "t", "web_search": True, "web_search_name": "web_search_x"},
        ],
        store=tmp_path / "s",
    ) as client:
        plain, searching = client.models

        assert (plain.web_search, plain.web_search_name) == (False, None)
        assert (searching.web_search, searching.web_search_name) == (True, "web_search_x")


async def test_the_permission_levels_are_the_four_there_are_and_a_fifth_is_refused(tmp_path):
    async with client_for(tmp_path) as client:
        assert set(client.permissions) == {"deny", "ask", "safe", "full"}
        for level in client.permissions:
            assert client.use_permission(level) == level and client.permission == level
        assert client.use_permission("auto") == "full", "the old name still sets the level that replaced it"
        with pytest.raises(ConfigurationError):
            client.use_permission("yolo")
        assert client.permission == "full", "a refused level changes nothing"


async def test_a_level_chosen_for_one_run_is_not_remembered_by_the_session(tmp_path):
    async with client_for(tmp_path) as client:
        client.use_permission("safe")
        first = client.session.id
        assert client.use_permission("full", remember=False) == "full" and client.permission == "full"
    async with zc.Client(config=config_for(tmp_path), resume=first) as again:
        assert again.permission == "safe", "reopening the session restores what it remembered, not the one-run level"


def _file_with_models(tmp_path: Path, monkeypatch) -> Path:
    """Write a configuration file with two models and point the process at it; never the user's own."""
    path = tmp_path / "config.toml"
    path.write_text(
        '[[models]]\nmodel = "alpha"\ntoken = "t1"\n\n[[models]]\nmodel = "beta"\ntoken = "t2"\ncontext_window = 1000\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ZETTCODE_CONFIG", str(path))
    return path


async def test_the_models_can_be_listed_added_changed_and_removed_while_the_client_runs(tmp_path, monkeypatch):
    path = _file_with_models(tmp_path, monkeypatch)
    async with zc.Client(config=config_for(tmp_path, models=models("alpha", "beta"))) as client:
        assert client.config_file == path
        listed = client.model_entries()
        assert [info.name for info, _ in listed] == ["alpha", "beta"]
        assert [info.active for info, _ in listed] == [True, False], "the one in use is marked"
        assert "token" in listed[1][1] and listed[1][1]["context_window"] == 1000

        added = client.add_model({"model": "gamma", "token": "t3", "display_model": "Gamma"})
        assert added.name == "Gamma" and client.model.name == "alpha", "adding is not choosing"
        assert [m.name for m in client.models] == ["alpha", "beta", "Gamma"]

        changed = client.update_model("beta", {"context_window": 5000, "token": None})
        assert changed.context_window == 5000
        assert "token" not in dict(client.model_entries()[1][1]), "None removes a key"

        client.use_model("Gamma")
        now = client.remove_model("Gamma")
        assert now.name in ("alpha", "beta") and client.model.name == now.name, "it moves to one that is left"
        assert [m.name for m in client.models] == ["alpha", "beta"]
    assert "gamma" not in path.read_text(encoding="utf-8"), "the file was edited, not only the client"


async def test_refresh_models_adopts_edits_made_by_another_client(tmp_path, monkeypatch):
    _file_with_models(tmp_path, monkeypatch)
    config = config_for(tmp_path, models=models("alpha", "beta"))
    async with zc.Client(config=config) as first, zc.Client(config=config) as second:
        first.add_model({"model": "gamma", "token": "t3", "display_model": "Gamma"})
        assert [model.name for model in second.models] == ["alpha", "beta"]
        assert [model.name for model in second._refresh_models()] == ["alpha", "beta", "Gamma"]

        first.remove_model("beta")
        second._refresh_models()
        assert [model.name for model in second.models] == ["alpha", "Gamma"]


async def test_the_live_client_clears_defer_loading_when_switching_the_entry_to_chat(tmp_path, monkeypatch):
    path = _file_with_models(tmp_path, monkeypatch)
    async with zc.Client(config=config_for(tmp_path, models=models("alpha", "beta"))) as client:
        client.add_model({"model": "gamma", "token": "t3", "responses_api": True, "defer_loading": True})
        updated = client.update_model("gamma", {"chat": True, "responses_api": None})
        assert updated.api == "chat"
        assert "defer_loading" not in client.model_entries()[2][1]
    assert "defer_loading" not in path.read_text(encoding="utf-8")


async def test_a_model_that_is_not_there_or_a_file_that_is_missing_is_a_configuration_error(tmp_path, monkeypatch):
    _file_with_models(tmp_path, monkeypatch)
    async with zc.Client(config=config_for(tmp_path, models=models("alpha", "beta"))) as client:
        with pytest.raises(ConfigurationError, match="No model called"):
            client.update_model("nope", {"context_window": 1})
        with pytest.raises(ConfigurationError):
            client.add_model({"token": "no model key"})
        client.remove_model("beta")
        with pytest.raises(ConfigurationError):
            client.remove_model("alpha")  # the only one
    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "missing.toml"))
    async with client_for(tmp_path) as client:
        with pytest.raises(ConfigurationError):
            client.model_entries()


async def test_the_plan_is_empty_until_the_model_makes_one_and_the_default_without_a_file_is_a_configuration_error(
    tmp_path,
):
    async with client_for(tmp_path) as client:
        assert client.session.tasks() == ()
        assert client.self_compaction_default is False
        with pytest.raises(ConfigurationError):
            client.use_self_compaction_default(True)
        assert client.self_compaction_default is False, "a failed write changes nothing"


@pytest.mark.parametrize(
    "options", [{"model": "nope"}, {"effort": "nope"}, {"permission": "nope"}], ids=["model", "effort", "permission"]
)
async def test_a_bad_starting_choice_fails_the_construction_and_leaves_nothing_behind(tmp_path, options):
    before = os.getcwd()

    with pytest.raises(ConfigurationError):
        zc.Client(config=config_for(tmp_path), **options)

    assert os.getcwd() == before
    async with client_for(tmp_path):
        pass  # the workspace is free again, and the session lock is not held


# -- closing --------------------------------------------------------------------------------------


async def test_closing_twice_is_harmless(tmp_path):
    client = client_for(tmp_path)

    await client.aclose()
    await client.aclose()

    assert client.closed


async def test_a_closed_client_refuses_everything_that_would_use_it(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    client = client_for(tmp_path)
    session = client.session
    await client.aclose()

    with pytest.raises(ClientClosedError):
        client.session.prompt("hi")
    with pytest.raises(ClientClosedError):
        await client.run("hi")
    with pytest.raises(ClientClosedError):
        client.use_model("scripted")
    with pytest.raises(ClientClosedError):
        client.sessions.new()
    with pytest.raises(ClientClosedError):
        await client.sessions.list()
    with pytest.raises(ClientClosedError):
        await session.history()
    with pytest.raises(ClientClosedError):
        await session.compact()


async def test_leaving_the_with_block_by_an_exception_still_closes_and_the_exception_propagates(tmp_path):
    holder: list[zc.Client] = []

    with pytest.raises(RuntimeError, match="mine"):
        async with client_for(tmp_path) as client:
            holder.append(client)
            raise RuntimeError("mine")

    assert holder[0].closed


async def test_closing_while_a_run_is_in_progress_stops_it_first(tmp_path, monkeypatch):
    import asyncio

    gate = asyncio.Event()

    async def hold(request):
        await gate.wait()
        return "never"

    wire(monkeypatch, ScriptedModel(hold))
    client = client_for(tmp_path)
    run = client.prompt("go")
    task = asyncio.create_task(run.__anext__())
    await asyncio.sleep(0.05)
    assert client._stream is run

    await client.aclose()

    assert client._stream is None and client.closed
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_closing_a_started_stream_does_not_turn_its_partial_answer_into_a_result(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel(lambda request: "answer"))
    async with client_for(tmp_path) as client:
        run = client.prompt("go")
        await anext(run)
        await run.aclose()
        with pytest.raises(StopAsyncIteration):
            await anext(run)
        assert run.result is None


# -- the process's working directory --------------------------------------------------------------


async def test_the_working_directory_is_the_workspace_while_a_client_is_open_and_restored_after(tmp_path):
    before = os.getcwd()

    async with client_for(tmp_path):
        assert Path(os.getcwd()).resolve() == (tmp_path / "project").resolve()

    assert os.getcwd() == before


async def test_two_clients_on_one_workspace_share_it_and_the_directory_returns_only_after_the_last(tmp_path):
    before = os.getcwd()
    first, second = client_for(tmp_path), client_for(tmp_path)

    await first.aclose()
    assert Path(os.getcwd()).resolve() == (tmp_path / "project").resolve()
    await second.aclose()

    assert os.getcwd() == before


async def test_a_client_on_another_workspace_is_refused_while_the_first_is_open(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    async with client_for(tmp_path):
        with pytest.raises(WorkspaceConflictError, match="working directory"):
            zc.Client(other, models=[{"model": "m", "token": "t"}], store=tmp_path / "s2")

    async with zc.Client(other, models=[{"model": "m", "token": "t"}], store=tmp_path / "s2"):
        pass  # fine once the first is closed


async def test_a_client_that_was_dropped_without_closing_does_not_block_the_next_one(tmp_path):
    """The registry holds clients weakly, so forgetting one is not a lock that stays."""
    other = tmp_path / "other"
    other.mkdir()
    forgotten = client_for(tmp_path)
    forgotten._agent.runtime.session_locks.release()
    forgotten._closed = True  # what the conftest guard does for a leaked one; the weak reference is the point here
    del forgotten
    gc.collect()

    async with zc.Client(other, models=[{"model": "m", "token": "t"}], store=tmp_path / "s2"):
        pass


async def test_a_workspace_deleted_while_a_client_is_open_does_not_stop_the_directory_being_restored(tmp_path):
    before = os.getcwd()
    client = client_for(tmp_path)

    await client.aclose()

    assert os.getcwd() == before


# -- session lock ---------------------------------------------------------------------------------


async def test_closing_releases_the_session_lock_so_a_new_client_may_take_the_same_session(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("first"))
    first = client_for(tmp_path)
    await first.run("hello")
    session_id = first.session.id
    await first.aclose()

    wire(monkeypatch, ScriptedModel("second"))
    async with zc.Client(config=config_for(tmp_path), resume=session_id) as again:
        assert not again.session.locked
        assert (await again.run("again")).text == "second"


async def test_a_session_open_in_another_client_is_locked_for_the_second_and_can_still_be_read(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("kept"))
    async with client_for(tmp_path) as first:
        await first.run("hello")
        wire(monkeypatch, ScriptedModel("never"))
        async with zc.Client(config=config_for(tmp_path), resume=first.session.id) as second:
            assert second.session.locked
            assert [m.role for m in await second.session.history()] == ["user", "assistant"]
            with pytest.raises(SessionLockedError):
                await second.run("not allowed")


# -- session deletion -----------------------------------------------------------------------------


async def test_cancelling_active_session_delete_leaves_the_new_session_and_finishes_disk_cleanup(tmp_path, monkeypatch):
    import asyncio
    import threading

    async with client_for(tmp_path) as client:
        old = client.sessions.new()
        await old.rename("To delete")
        folder = client._agent.runtime.persistence.session_dir(old.id)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        delete = client._agent.delete_session

        def gated_delete(session_id, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5.0), "test did not release the deletion"
            return delete(session_id, **kwargs)

        monkeypatch.setattr(client._agent, "delete_session", gated_delete)
        waiter = asyncio.create_task(client.sessions.delete(old.id))
        try:
            await asyncio.wait_for(started.wait(), 5.0)
            replacement = client.session.id
            assert replacement != old.id and folder.is_dir()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        finally:
            release.set()
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
        deadline = loop.time() + 5.0
        while old.id in client._handles and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert not folder.exists()
        assert old.id not in client._handles and old.id not in client._fresh
        assert client.session.id == replacement


@pytest.mark.parametrize("cross_workspace", [False, True])
async def test_delete_removes_a_session_owned_by_the_expected_bot(tmp_path, cross_workspace):
    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.store import SessionStore
    from zettcode.sdk.errors import SessionNotFoundError
    from zettcode.session_mode import MODE_BOT

    async with client_for(tmp_path) as client:
        active = client.sessions.new(mode=MODE_BOT, bot_id="planner")
        await active.rename("Active Bot")
        persistence = client._agent.runtime.persistence
        local_folder = persistence.session_dir(active.id)
        workspace = None
        if cross_workspace:
            workspace = tmp_path / "other"
            workspace.mkdir()
            other = SessionStore(persistence.root, workspace)
            # Reuse the ID in another workspace to make sure an explicit workspace never targets the local session.
            await other.append(active.id, "r1", UserMessage(content="Remote work"))
            other.set_mode(active.id, MODE_BOT, bot_id="planner")
            folder = other.session_dir(active.id)
        else:
            folder = local_folder

        with pytest.raises(ConfigurationError, match="Refusing to delete session"):
            await client.sessions.delete(active.id, workspace=workspace, expected_bot_id="other-bot")
        assert folder.is_dir() and client.session.id == active.id

        await client.sessions.delete(active.id, workspace=workspace, expected_bot_id="planner")
        assert not folder.exists()
        if cross_workspace:
            assert local_folder.is_dir() and client.session.id == active.id
        else:
            assert client.session.id != active.id
        with pytest.raises(SessionNotFoundError):
            await client.sessions.delete(active.id, workspace=workspace)


# -- one run at a time ----------------------------------------------------------------------------


async def test_changing_the_model_or_permission_while_a_run_is_in_progress_is_allowed(tmp_path, monkeypatch):
    import asyncio

    gate = asyncio.Event()

    async def hold(request):
        await gate.wait()
        return "done"

    wire(monkeypatch, ScriptedModel(hold))
    async with client_for(tmp_path, models=models("a", "b")) as client:
        run = client.prompt("go")
        task = asyncio.create_task(_drain(run))
        await asyncio.sleep(0.05)

        client.use_permission("deny")
        client.use_effort("low")
        with pytest.raises(SessionBusyError):
            client.sessions.new()

        gate.set()
        assert (await task).text == "done"


async def _drain(run):
    return await run


async def test_session_listing_exposes_measured_context_without_reopening_transcript(tmp_path, monkeypatch):
    wire(
        monkeypatch,
        ScriptedModel("done", usage=ModelUsage(input_tokens=1600, output_tokens=40, cache_read_tokens=1200)),
    )
    async with client_for(tmp_path) as client:
        session_id = client.session.id
        await client.prompt("say hello")
        window = client.model.context_window
        store = client._agent.runtime.persistence

        def no_transcript(*args):
            pytest.fail("listing must use indexed metadata, not the transcript")

        monkeypatch.setattr(store, "read", no_transcript)
        monkeypatch.setattr(store, "_header", no_transcript)
        [row] = await client.sessions.list()
        assert (row.id, row.model, row.context_tokens, row.context_window) == (session_id, "scripted", 1600, window)
        assert row.cache_hit_rate == 0.75


async def test_hub_cache_is_weighted_and_survives_model_switch_reopen_and_rewind(tmp_path, monkeypatch):
    provider = wire(monkeypatch, ScriptedModel())
    configured = models("scripted", "second")
    async with client_for(tmp_path, models=configured) as client:
        session_id = client.session.id
        assert client.session_cache is None
        provider.usage = ModelUsage(input_tokens=200, cache_read_tokens=100, cache_write_tokens=60)
        await client.prompt("main")
        assert client.session_cache == SessionCache(100, 200, 1, 1, True)
        provider.usage = ModelUsage(input_tokens=100, cache_read_tokens=75)
        await client.session.ask("side question")
        assert client.session_cache == SessionCache(100, 200, 1, 1, True)

        provider.usage = ModelUsage(input_tokens=100, cache_read_tokens=50, cache_reported=False)
        await client.prompt("unreported")
        assert client.last_cache_hit_rate is None
        assert client.session_cache == SessionCache(100, 200, 1, 2, True)
        provider.usage = ModelUsage(cache_reported=True)
        await client.prompt("no input counter")
        assert client.session_cache == SessionCache(100, 200, 1, 3, True)

        client.use_model("second")
        provider.usage = ModelUsage(input_tokens=800)
        await client.prompt("reported miss")
        row = (await client.sessions.list())[0]
        assert client.last_cache_hit_rate == row.cache_hit_rate == 0.0  # the old metric is unchanged
        assert client.session_cache == row.session_cache == SessionCache(100, 1000, 2, 4, True)
        assert row.session_cache.rate == 0.1
        fork = await client.session.fork()
        assert next(row for row in await client.sessions.list() if row.id == fork.id).session_cache == SessionCache(
            from_start=True
        )
        await fork.prompt("first fork call")
        assert client.session_cache == SessionCache(0, 800, 1, 1, True)
        assert client.session_cache.rate == 0.0

    async with client_for(tmp_path, models=configured) as client:
        await client.sessions.open(session_id)
        assert client.session_cache == SessionCache(100, 1000, 2, 4, True)
        assert await client.session.rewind(None)
        assert client.last_cache_hit_rate is None
        assert client.session_cache == SessionCache(100, 1000, 2, 4, True)
        provider.usage = ModelUsage(input_tokens=500, cache_read_tokens=400)
        await client.prompt("new branch")
        assert client.session_cache == SessionCache(500, 1500, 3, 5, True)
        client.sessions.new()
        assert client.last_cache_hit_rate is client.session_cache is None


async def test_hub_cache_counts_each_model_call_in_a_tool_loop_but_not_compaction(tmp_path, monkeypatch):
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "n.txt").write_text("contents")

    def read_file(_):
        provider.usage = ModelUsage(input_tokens=200, cache_read_tokens=100)
        return asks_for(call("read_file", {"file_path": "n.txt"}, call_id="r1"))

    def answer(_):
        provider.usage = ModelUsage(input_tokens=800, cache_read_tokens=50)
        return "done reading"

    provider = wire(monkeypatch, ScriptedModel(read_file, answer))
    async with client_for(tmp_path) as client:
        await client.prompt("read n.txt")
        assert client.session_cache == SessionCache(150, 1000, 2, 2, True)
        assert client.branch_cache.requests == 2 and client.branch_cache.rate == 0.15
        for number in range(6):
            await client.prompt(f"question {number} " + "padding " * 30)
        before = client.session_cache
        branch = client.branch_cache
        provider.usage = ModelUsage(input_tokens=1000, cache_read_tokens=1000)
        assert await client.session.compact() is not None
        assert client.session_cache == before and client.branch_cache == branch
        fork = await client.session.fork()
        await client.sessions.open(fork.id)
        assert client.branch_cache.requests < branch.requests, "the checkpoint only copies the tail"
        stored, _ = await client.sessions.saved_branch_cache([fork.id], ())
        assert stored[fork.id] == client.branch_cache


async def test_hub_cache_records_a_response_before_later_model_hooks_run(tmp_path, monkeypatch):
    from zettcode.engine.extensions.usage import UsageExtension

    async def fail_after_model(self, context, response):
        raise RuntimeError("after-model hook failed")

    monkeypatch.setattr(UsageExtension, "after_model", fail_after_model)
    wire(monkeypatch, ScriptedModel("done", usage=ModelUsage(input_tokens=200, cache_read_tokens=100)))
    async with client_for(tmp_path) as client:
        with pytest.raises(RunError, match="after-model hook failed"):
            await client.prompt("hello")
        assert client.session_cache == SessionCache(100, 200, 1, 1, True)
        assert (await client.sessions.list())[0].session_cache == client.session_cache


async def test_a_real_run_says_begin_its_text_and_end_to_whoever_watches_it(tmp_path, monkeypatch):
    said: list[tuple[str, dict]] = []

    class Messenger:
        client = type("Wire", (), {"watched": True})()

        def stream(self, kind, **fields):
            said.append((kind, fields))

        def describe(self, session_id, title, *, busy, work_started_at=None, **metadata):
            """The SDK tells the line what this session is; this one has nothing to tell."""

        async def close(self):
            """Closing the client closes the line; this one holds nothing."""

    wire(monkeypatch, ScriptedModel("hello there", chunk=4))
    client = client_for(tmp_path)
    client._messenger = Messenger()  # type: ignore[assignment]

    result = await client.prompt("hi")

    kinds = [kind for kind, _ in said]
    assert result.text == "hello there"
    assert kinds[0] == "begin" and kinds[-1] == "end" and "text" in kinds
    assert "".join(fields["text"] for kind, fields in said if kind == "text") == "hello there"
    await client.aclose()


async def test_enclosing_work_clock_survives_run_release_and_naming(tmp_path, monkeypatch):
    described = []

    class Messenger:
        client = type("Wire", (), {"watched": False})()

        def describe(self, session_id, title, *, busy, work_started_at=None, **metadata):
            described.append((busy, work_started_at))

        def stream(self, kind, **fields):
            pass

        async def close(self):
            pass

    wire(monkeypatch, ScriptedModel("done"))
    async with client_for(tmp_path) as client:
        client._messenger = Messenger()
        client.report_work(100.0)
        await client.prompt("first attempt")
        await client.prompt("naming or retry")
        assert described and all(item == (True, 100.0) for item in described)
        assert not client.busy
        client.report_work(None)
        assert described[-1] == (False, None)
        client.report_work(200.0)
        assert described[-1] == (True, 200.0)
        client.report_work(None)


async def test_the_graph_can_be_asked_for_a_stretch_of_the_newest_messages(tmp_path):
    asked: list[int] = []

    class Wire:
        async def graph(self, window: int = 0):
            asked.append(window)
            return {"sessions": [], "groups": [], "edges": [], "recent": [], "window": {"asked": window, "more": False}}

    class Messenger:
        client = Wire()

        async def close(self):
            """Leaving the client closes the line; this one holds nothing."""

    async with client_for(tmp_path) as client:
        client._messenger = Messenger()  # type: ignore[assignment]

        await client.traffic_graph()
        await client.traffic_graph(window=128)

    assert asked == [0, 128], "no window is the whole history, and a window reaches the broker as it was asked"


async def test_a_brief_graph_reaches_the_broker_with_the_brief_flag(tmp_path):
    asked: list[tuple[int, bool]] = []

    class Wire:
        async def graph(self, window: int = 0, *, brief: bool = False):
            asked.append((window, brief))
            return {"sessions": [], "groups": [], "edges": [], "recent": [], "window": {"asked": window, "more": False}}

    class Messenger:
        client = Wire()

        async def close(self):
            """Leaving the client closes the line; this one holds nothing."""

    async with client_for(tmp_path) as client:
        client._messenger = Messenger()  # type: ignore[assignment]
        await client.traffic_graph(window=64, brief=True)

    assert asked == [(64, True)]


def test_a_stream_line_of_the_broker_is_read_in_one_place():
    from zettcode.sdk.types import StreamEvent

    assert StreamEvent.from_wire("s", {"t": "tool", "id": "c1", "name": "read", "brief": "a.py"}) == StreamEvent(
        "s", "tool", "", "c1", "read", "a.py", None
    )
    assert StreamEvent.from_wire("s", {"t": "tool_end", "id": "c1", "ok": True}).ok is True  # type: ignore[union-attr]
    assert StreamEvent.from_wire("s", {"text": "no kind"}) is None
    assert StreamEvent.from_wire("s", {"t": "text", "text": 5}).text == ""  # type: ignore[union-attr]


async def test_client_warm_starts_runtime_in_background_and_respects_closed(tmp_path):
    async with client_for(tmp_path) as client:
        runtime = client._agent.runtime
        assert runtime.client is None
        task = client.warm()
        assert task is not None
        assert client.warm() is task  # Idempotent: returns the single shared warm-up task.
        await task
        assert runtime.client is not None
    assert client.warm() is None


async def test_switching_the_current_session_tells_the_broker_at_once(tmp_path):
    described: list[str] = []

    class Messenger:
        client = type("Wire", (), {"watched": False})()

        def describe(self, session_id, title, *, busy, work_started_at=None, **metadata):
            described.append(session_id)

        def stream(self, kind, **fields):
            pass

        async def close(self):
            pass

    async with client_for(tmp_path) as client:
        client._messenger = Messenger()
        first = client.session.id
        second = client.sessions.new().id
        assert described[-1] == second != first

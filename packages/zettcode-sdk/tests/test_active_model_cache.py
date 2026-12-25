"""``Client.active_model`` caches its projection per engine entry, pending compactions and override."""

from __future__ import annotations

from pathlib import Path

import zettcode.sdk as zc
from sdk_helpers import config_for, models


def client_for(tmp_path: Path, **changes) -> zc.Client:
    return zc.Client(config=config_for(tmp_path, **changes))


async def test_active_model_projection_is_cached_until_its_key_changes(tmp_path):
    async with client_for(tmp_path, models=models("alpha", "beta")) as client:
        assert client._active_model_cache is None
        first = client.active_model
        assert first is not None and first.name == "alpha"
        assert client._active_model_cache is not None
        entry = client._agent.active_model
        runtime = client._agent.runtime
        assert client._active_model_cache[0] == (entry, (), runtime.compact_percent_override)
        assert client.active_model is first
        assert client.model is first

        # A compaction point chosen during a run is part of the key and of the projection.
        client._stream = object()  # type: ignore[assignment] - a run is in progress
        try:
            shown, _ = client.use_compact_percent(50)
            assert shown.compact_percent == 50
            pending = client.active_model
            assert pending is not None and pending.compact_percent == 50
            assert pending is not first
            assert client.active_model is pending
            assert client._active_model_cache is not None
            assert client._active_model_cache[0][1] == ((entry.shown_name, entry.model, entry.base_url, 50),)

            shown, _ = client.use_compact_percent(60)
            assert shown.compact_percent == 60
            newest = client.active_model
            assert newest is not None and newest.compact_percent == 60
            assert newest is not pending
            assert client.active_model is newest
        finally:
            client._release(client._stream)  # type: ignore[arg-type]
        assert runtime.active_model is not None and runtime.active_model.compact_percent == 60
        released = client.active_model
        assert released is not None and released.compact_percent == 60
        assert released is not newest, "the adopted entry produces a new projection"
        assert client.active_model is released

        # A model switch changes the active entry in the key.
        beta = client.use_model("beta")
        assert beta.name == "beta"
        projected = client.active_model
        assert projected is not None and projected.name == "beta"
        assert client.active_model is projected

        # A runtime-wide compaction override changes the key and the projection.
        runtime.compact_percent_override = 35
        overridden = client.active_model
        assert overridden is not None and overridden.compact_percent == 35
        assert overridden is not projected
        assert client.active_model is overridden
        runtime.compact_percent_override = None
        reverted = client.active_model
        assert reverted is not None and reverted.compact_percent == 80
        assert client.active_model is reverted


async def test_a_client_around_an_agent_initializes_the_active_model_cache(tmp_path):
    async with client_for(tmp_path, models=models("alpha", "beta")) as client:
        assert client._active_model_cache is None
        around = zc.Client._around(client._agent)
        assert around._active_model_cache is None
        first = around.active_model
        assert first is not None and first.name == "alpha"
        assert around._active_model_cache is not None
        assert around.active_model is first
        assert first == client.active_model

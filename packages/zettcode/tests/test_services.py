"""``zettcode start|stop|restart [broker|gateway|hub|all]``: which steps run, and in what order."""

from __future__ import annotations

import pytest

from zettcode import services


def names(action: str, target: str) -> list[str]:
    return [step.__name__ for step in services.plan(action, target)]


def test_all_starts_the_broker_before_the_gateway_and_stops_it_after():
    assert names("start", "all") == ["_broker_start", "_gateway_start", "_hub_start_if_needed"]
    assert names("stop", "all") == ["_gateway_stop", "_hub_stop_if_running", "_broker_stop"]


def test_restart_all_takes_the_gateway_down_first_and_brings_it_up_last():
    assert names("restart", "all") == ["_restart_all"]


def test_one_target_runs_only_its_own_step():
    assert names("restart", "broker") == ["_broker_restart"]
    assert names("stop", "gateway") == ["_gateway_stop"]
    assert names("start", "hub") == ["_hub_start"]
    assert names("stop", "hub") == ["_hub_stop"]
    assert names("restart", "hub") == ["_hub_restart"]


def test_the_target_defaults_to_all_and_must_be_known():
    assert services.build_parser("start").parse_args([]).target == "all"
    with pytest.raises(SystemExit):
        services.build_parser("start").parse_args(["everything"])


def test_a_failed_step_ends_all_and_its_status_is_reported(monkeypatch):
    calls: list[str] = []

    def fail(assume_yes: bool) -> int:
        calls.append("first")
        return 1

    def after(assume_yes: bool) -> int:
        calls.append("second")
        return 0

    monkeypatch.setattr(services, "plan", lambda action, target: [fail, after])
    assert services.services_program("start", ["all"]) == 1
    assert calls == ["first"]


def _record(
    monkeypatch,
    *,
    broker_restart=0,
    gateway_stop=0,
    gateway_start=0,
    recorded="recorded-settings",
    hub_running=False,
    hub_bindings=False,
    hub_stop=0,
    hub_start=0,
):
    calls: list[tuple] = []
    monkeypatch.setattr(services, "_recorded", lambda: recorded)
    monkeypatch.setattr(services.gateway_cli, "settings_from", lambda argv, base=None: "settings")
    monkeypatch.setattr(
        services.gateway_cli,
        "stop",
        lambda directory, quiet=False: calls.append(("gateway.stop", quiet)) or gateway_stop,
    )
    monkeypatch.setattr(
        services.gateway_cli, "start", lambda settings: calls.append(("gateway.start", settings)) or gateway_start
    )
    monkeypatch.setattr(services.broker_cli, "start", lambda directory: calls.append(("broker.start",)) or 0)
    monkeypatch.setattr(
        services.broker_cli,
        "restart",
        lambda directory, companions, assume_yes=False: calls.append(("broker.restart", assume_yes)) or broker_restart,
    )
    monkeypatch.setattr(services.broker_cli, "stop", lambda directory: calls.append(("broker.stop",)) or 0)
    monkeypatch.setattr(services, "_hub_running", lambda: hub_running)
    monkeypatch.setattr(services, "_hub_has_enabled_bindings", lambda: hub_bindings)
    monkeypatch.setattr(services, "_hub_start", lambda assume_yes: calls.append(("hub.start",)) or hub_start)
    monkeypatch.setattr(services, "_hub_stop", lambda assume_yes: calls.append(("hub.stop",)) or hub_stop)
    return calls


def test_restart_all_passes_yes_on_and_brings_the_gateway_back_with_its_settings(monkeypatch):
    calls = _record(monkeypatch)
    assert services.services_program("restart", ["all", "-y"]) == 0
    assert calls == [("gateway.stop", True), ("broker.restart", True), ("gateway.start", "settings")]


def test_restart_all_restarts_im_hub_when_running(monkeypatch):
    calls = _record(monkeypatch, hub_running=True)
    assert services.services_program("restart", ["all", "-y"]) == 0
    assert calls == [
        ("gateway.stop", True),
        ("hub.stop",),
        ("broker.restart", True),
        ("gateway.start", "settings"),
        ("hub.start",),
    ]


def test_restart_all_starts_im_hub_when_enabled_bindings_exist(monkeypatch):
    calls = _record(monkeypatch, hub_running=False, hub_bindings=True)
    assert services.services_program("restart", ["all"]) == 0
    assert calls == [
        ("gateway.stop", True),
        ("broker.restart", False),
        ("gateway.start", "settings"),
        ("hub.start",),
    ]


def test_restart_all_restores_gateway_if_im_hub_refuses_to_stop(monkeypatch):
    calls = _record(monkeypatch, hub_running=True, hub_stop=3, recorded="recorded-settings")
    assert services.services_program("restart", ["all"]) == 3
    assert calls == [("gateway.stop", True), ("hub.stop",), ("gateway.start", "settings")]

    # When the gateway was NOT running before restart, do not start it if hub stop fails.
    calls = _record(monkeypatch, hub_running=True, hub_stop=3, recorded=None)
    assert services.services_program("restart", ["all"]) == 3
    assert calls == [("gateway.stop", True), ("hub.stop",)]


def test_restart_all_brings_the_gateway_and_hub_back_even_when_the_broker_would_not_restart(monkeypatch):
    calls = _record(monkeypatch, broker_restart=1, hub_running=True)
    assert services.services_program("restart", ["all"]) == 1
    assert calls[-2:] == [("gateway.start", "settings"), ("hub.start",)]


def test_start_all_and_stop_all_include_im_hub_only_when_configured_or_running(monkeypatch):
    calls = _record(monkeypatch, hub_running=False, hub_bindings=False)
    assert services.services_program("start", ["all"]) == 0
    assert calls == [("broker.start",), ("gateway.start", "settings")]

    calls = _record(monkeypatch, hub_running=False, hub_bindings=True)
    assert services.services_program("start", ["all"]) == 0
    assert calls == [("broker.start",), ("gateway.start", "settings"), ("hub.start",)]

    # Gateway failure during start all must NOT skip starting the configured IM hub.
    calls = _record(monkeypatch, gateway_start=2, hub_running=False, hub_bindings=True)
    assert services.services_program("start", ["all"]) == 2
    assert calls == [("broker.start",), ("gateway.start", "settings"), ("hub.start",)]

    calls = _record(monkeypatch, hub_running=True)
    assert services.services_program("stop", ["all"]) == 0
    assert calls == [("gateway.stop", False), ("hub.stop",), ("broker.stop",)]


def test_stop_all_stops_the_broker_even_when_the_gateway_could_not_be_identified(monkeypatch):
    calls = _record(monkeypatch, gateway_stop=1, hub_running=True)
    assert services.services_program("stop", ["all"]) == 1
    assert ("hub.stop",) in calls and ("broker.stop",) in calls


def test_hub_probes_avoid_disk_side_effects_and_handle_missing_or_corrupt_state(tmp_path, monkeypatch):
    import zettcode.im.bindings as im_bindings
    from zettcode.im.adapter import PLATFORM_TELEGRAM
    from zettcode.im.bindings import BindingsStore, ChannelBinding, make_binding_id

    im_root = tmp_path / "im"
    monkeypatch.setattr(im_bindings, "DEFAULT_IM_DIR", im_root)

    # Missing directory: both probes return False and NEVER create ~/.zettcode/im or worker.lock.
    assert services._hub_running() is False
    assert services._hub_has_enabled_bindings() is False
    assert not im_root.exists()

    # Corrupt bindings.json: safely returns False instead of crashing.
    im_root.mkdir(parents=True)
    (im_root / "bindings.json").write_text("{not valid json", encoding="utf-8")
    assert services._hub_has_enabled_bindings() is False

    # Disabled binding only -> False; enabled binding -> True.
    store = BindingsStore(im_root)
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(ChannelBinding(binding_id=bid, bot_id="rel", platform=PLATFORM_TELEGRAM, enabled=False))
    assert services._hub_has_enabled_bindings() is False
    store.set_enabled(bid, True)
    assert services._hub_has_enabled_bindings() is True


def test_a_service_word_after_a_global_option_is_refused_not_turned_into_a_session(monkeypatch):
    from zettcode import cli

    monkeypatch.setattr("sys.argv", ["zettcode", "-w", ".", "start"])
    monkeypatch.setattr("zettcode.broker.reload.check_in_background", lambda: None)
    with pytest.raises(SystemExit) as refused:
        cli.main()
    assert "put the word first" in str(refused.value)


def test_zettcode_hub_command_dispatches_and_refuses_leading_session_options(monkeypatch):
    import zettcode.im.cli as im_cli
    from zettcode import cli

    seen: list[list[str]] = []
    monkeypatch.setattr("zettcode.broker.reload.check_in_background", lambda: None)
    monkeypatch.setattr(im_cli, "hub_program", lambda argv: seen.append(list(argv)) or 0)

    monkeypatch.setattr("sys.argv", ["zettcode", "hub", "restart"])
    with pytest.raises(SystemExit) as ok:
        cli.main()
    assert ok.value.code == 0
    assert seen == [["restart"]]

    monkeypatch.setattr("sys.argv", ["zettcode", "-w", ".", "hub"])
    with pytest.raises(SystemExit) as refused:
        cli.main()
    assert "put the word first" in str(refused.value)

    seen.clear()
    assert services.services_program("start", ["hub"]) == 0
    assert services.services_program("restart", ["hub"]) == 0
    assert services.services_program("stop", ["hub"]) == 0
    assert seen == [["start"], ["restart"], ["stop"]]

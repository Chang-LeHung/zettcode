"""``/context`` reads the runtime's report service and converts it for the page."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from zettcode.app.plugins.loader import terminal_context
from zettcode.commands.context import ContextPagePlugin
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.extensions.context import ContextReport as EngineContextReport
from zettcode.engine.extensions.context import ContextShare as EngineShare
from zettcode.plugin_api import CONTEXT_REPORT, CommandContext, CommandUi, ContextReportService
from zettcode.sdk.types import ContextReport, ContextShare


class _Service(ContextReportService):
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def report(self, session_id: str):
        self.asked.append(session_id)
        return EngineContextReport(window=4_242, measured_by="t", shares=(EngineShare("User messages", 100, 1),))


class _Silent(CommandUi):
    def markdown(self, text: str) -> None:
        pass

    def notice(self, text: str) -> None:
        pass

    def error(self, text: str) -> None:
        pass

    def notify(self, text: str, *, level: str = "info") -> None:
        pass


async def test_the_page_is_drawn_from_the_context_report_service(tmp_path: Path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = ZettCodeConfig(workspace=workspace, models=(ModelConfig(model="m", token="t"),))
    service = _Service()
    ctx = terminal_context(config, {CONTEXT_REPORT: service})
    ContextPagePlugin().activate(ctx)
    (command,) = ctx.tui.registered_commands
    host = SimpleNamespace(
        client=SimpleNamespace(
            active_model=object(),
            model=SimpleNamespace(name="m", context_window=1_000, compact_percent=80.0, compaction_max_tokens=800),
            session=SimpleNamespace(path=workspace / "s.jsonl"),
        ),
        agent=SimpleNamespace(session_id="sess-9"),
        close_page=lambda: None,
        request_layout=lambda: None,
        transcript=SimpleNamespace(notice=lambda text: None, error=lambda text: None),
    )

    result = await command.handler(CommandContext(argument="", ui=_Silent(), host=host))

    assert service.asked == ["sess-9"], "the runtime service, asked for the session the shell is in"
    assert result.widget is not None and result.widget.report.window == 4_242
    assert isinstance(result.widget.report, ContextReport)
    assert result.widget.report.used == 100, "converted by context_report_from, not the client's own report"
    assert result.widget.workspace == workspace, "the page names the directory the session works in"
    assert result.widget.title == "Context  100 / 4,242 tokens"


def _context_host(
    workspace: Path,
    *,
    context_of=None,
    session_report: ContextReport | None = None,
    remote: bool = False,
):
    called: list[str] = []

    async def session_context():
        called.append("session.context")
        return session_report

    session = SimpleNamespace(path=workspace / "s.jsonl", context=session_context)
    sessions = SimpleNamespace()
    if context_of is not None:

        async def stored(session_id: str):
            called.append(f"context_of:{session_id}")
            return await context_of(session_id)

        sessions.context_of = stored
    host = SimpleNamespace(
        client=SimpleNamespace(
            active_model=object(),
            workspace=workspace,
            model=SimpleNamespace(name="m", context_window=1_000, compact_percent=80.0, compaction_max_tokens=800),
            session=session,
            sessions=sessions,
        ),
        agent=SimpleNamespace(session_id="sess-9"),
        close_page=lambda: None,
        request_layout=lambda: None,
        transcript=SimpleNamespace(notice=lambda text: None, error=lambda text: None),
        is_remote=remote,
    )
    return host, called


async def test_a_local_context_read_uses_the_sdk_stored_fast_path_before_the_full_session_path(tmp_path: Path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = ZettCodeConfig(workspace=workspace, models=(ModelConfig(model="m", token="t"),))
    ctx = terminal_context(config)
    ContextPagePlugin().activate(ctx)
    (command,) = ctx.tui.registered_commands
    stored = ContextReport(window=4_242, used=100, measured_by="t", shares=(ContextShare("User messages", 100, 1),))

    async def context_of(session_id: str):
        return stored

    host, called = _context_host(workspace, context_of=context_of)
    result = await command.handler(CommandContext(argument="", ui=_Silent(), host=host))

    assert called == ["context_of:sess-9"]
    assert result.widget is not None and result.widget.report.window == 4_242
    assert result.widget.report.used == 100


async def test_a_local_context_read_with_no_stored_report_falls_back_to_the_full_session_path(tmp_path: Path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = ZettCodeConfig(workspace=workspace, models=(ModelConfig(model="m", token="t"),))
    ctx = terminal_context(config)
    ContextPagePlugin().activate(ctx)
    (command,) = ctx.tui.registered_commands
    full = ContextReport(window=7_000, used=20, measured_by="live", shares=(ContextShare("Live", 20, 1),))

    async def context_of(session_id: str):
        return None

    host, called = _context_host(workspace, context_of=context_of, session_report=full)
    result = await command.handler(CommandContext(argument="", ui=_Silent(), host=host))

    assert called == ["context_of:sess-9", "session.context"]
    assert result.widget is not None and result.widget.report.window == 7_000


async def test_a_remote_context_read_uses_the_session_endpoint_and_never_the_local_stored_path(tmp_path: Path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = ZettCodeConfig(workspace=workspace, models=(ModelConfig(model="m", token="t"),))
    ctx = terminal_context(config)
    ContextPagePlugin().activate(ctx)
    (command,) = ctx.tui.registered_commands
    remote_report = ContextReport(window=5_000, used=30, measured_by="worker", shares=(ContextShare("Remote", 30, 1),))

    async def forbidden(session_id: str):
        raise AssertionError("a remote session reads the worker endpoint, not the local store")

    host, called = _context_host(workspace, context_of=forbidden, session_report=remote_report, remote=True)
    result = await command.handler(CommandContext(argument="", ui=_Silent(), host=host))

    assert called == ["session.context"]
    assert result.widget is not None and result.widget.report.window == 5_000


async def test_context_plugin_displays_vendor_context_page_for_external_session(tmp_path: Path):
    """Foreground external sessions render vendor-reported context totals instead of native buckets."""
    from zettcode.daemon.external_usage import ExternalUsage
    from zettcode.wire import SessionCache

    workspace = tmp_path / "work"
    workspace.mkdir()
    config = ZettCodeConfig(workspace=workspace, models=(ModelConfig(model="m", token="t"),))
    ctx = terminal_context(config)
    ContextPagePlugin().activate(ctx)
    (command,) = ctx.tui.registered_commands

    usage = ExternalUsage(
        context=42_000,
        window=200_000,
        sent=60_000,
        made=5_000,
        cache=SessionCache(read_tokens=21_000, input_tokens=42_000, scope="turn"),
    )
    journal_path = workspace / "events.jsonl"
    host = SimpleNamespace(
        client=SimpleNamespace(active_model=None, models=()),
        external_context_snapshot=lambda: ("Claude Code", "sonnet", workspace, journal_path, usage),
        close_page=lambda: None,
    )
    result = await command.handler(CommandContext(argument="", ui=_Silent(), host=host))
    assert result.widget is not None
    assert result.widget.adjustable is False
    assert result.widget.title == "Context  42,000 / 200,000 tokens"
    body_text = "\n".join("".join(text for text, _ in line) for line in result.widget.lines(100))
    assert "42,000 / 200,000" in body_text
    assert "Vendor-reported context" in body_text
    assert "not reported" in body_text

    # Vendor reported context occupancy without a window size.
    no_window = ExternalUsage(context=12_000, window=None)
    host_no_window = SimpleNamespace(
        client=SimpleNamespace(active_model=None, models=()),
        external_context_snapshot=lambda: ("AGY", "gemini", workspace, journal_path, no_window),
        close_page=lambda: None,
    )
    result_no_window = await command.handler(CommandContext(argument="", ui=_Silent(), host=host_no_window))
    assert result_no_window.widget is not None
    assert result_no_window.widget.title == "Context  12,000 tokens"
    no_win_text = "\n".join("".join(text for text, _ in line) for line in result_no_window.widget.lines(100))
    assert "window unreported" in no_win_text
    assert "/ 0" not in no_win_text

    # Vendor reported only cumulative totals (no live occupancy yet).
    totals_only = ExternalUsage(sent=5_000, made=1_200, requests=2, cost_usd=0.0125)
    host_totals = SimpleNamespace(
        client=SimpleNamespace(active_model=None, models=()),
        external_context_snapshot=lambda: ("Codex", "gpt-5", workspace, journal_path, totals_only),
        close_page=lambda: None,
    )
    result_totals = await command.handler(CommandContext(argument="", ui=_Silent(), host=host_totals))
    assert result_totals.widget is None
    assert result_totals.message is not None
    assert "input 5,000" in result_totals.message and "output 1,200" in result_totals.message

    # Fresh external draft with no turns yet.
    host_empty = SimpleNamespace(
        client=SimpleNamespace(active_model=None, models=()),
        external_context_snapshot=lambda: ("Claude Code", "sonnet", workspace, None, ExternalUsage()),
        close_page=lambda: None,
    )
    result_empty = await command.handler(CommandContext(argument="", ui=_Silent(), host=host_empty))
    assert result_empty.widget is None
    assert result_empty.message is not None and "No context usage reported" in result_empty.message

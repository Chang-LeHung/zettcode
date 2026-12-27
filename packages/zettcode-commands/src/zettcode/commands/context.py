"""``/context``: what the next request carries, by source and token share."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.app.ui.config_form import whole_if_whole
from zettcode.plugin_api.commands import CommandContext, CommandResult
from zettcode.plugin_api.plugin import TuiPlugin, require_tui
from zettcode.sdk.translation import context_report_from

from .context_page import ContextPage
from .handlers import COMMAND_ERRORS

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext


class ContextPagePlugin(TuiPlugin):
    """The `/context` page, beside the data it draws."""

    name = "context"
    description = "What is filling the context window"
    tips = ("/context shows what is filling the context window, and where this session is stored.",)

    def activate(self, ctx: PluginContext) -> None:
        tui = require_tui(ctx)
        workspace = ctx.workspace

        async def show(context: CommandContext) -> CommandResult:
            """Open the context page, or say why there is nothing to measure yet."""
            host = context.require_host()
            external_snapshot = getattr(host, "external_context_snapshot", None)
            if callable(external_snapshot) and (snap := external_snapshot()) is not None:
                from zettcode.sdk.types import ContextReport

                harness_title, model_label, ext_workspace, journal_path, ext_usage = snap
                if ext_usage.context is not None:
                    ext_report = ContextReport(
                        window=ext_usage.window or 0,
                        used=ext_usage.context,
                        measured_by=f"vendor ({harness_title})",
                        shares=(),
                        partial=False,
                        from_provider=True,
                    )
                    label = f"{harness_title} · {model_label}" if model_label else harness_title
                    return CommandResult(
                        widget=ContextPage(
                            ext_report,
                            path=journal_path,
                            workspace=ext_workspace,
                            model=label,
                            trigger=None,
                            compact_percent=None,
                            cache_hit_rate=ext_usage.cache.rate if ext_usage.cache is not None else None,
                            cache_read_tokens=ext_usage.cache.read_tokens if ext_usage.cache is not None else 0,
                            on_apply=None,
                            on_cancel=host.close_page,
                        )
                    )
                if ext_usage.sent is not None or ext_usage.made is not None or ext_usage.requests is not None:
                    parts: list[str] = []
                    if ext_usage.sent is not None:
                        parts.append(f"input {ext_usage.sent:,}")
                    if ext_usage.made is not None:
                        parts.append(f"output {ext_usage.made:,}")
                    if ext_usage.cache is not None and ext_usage.cache.read_tokens:
                        parts.append(f"cache read {ext_usage.cache.read_tokens:,}")
                    if ext_usage.requests is not None:
                        parts.append(f"requests {ext_usage.requests:,}")
                    if ext_usage.cost_usd is not None:
                        parts.append(f"cost ${ext_usage.cost_usd:.4f}")
                    totals = ", ".join(parts)
                    label = f"{harness_title} ({model_label})" if model_label else harness_title
                    return CommandResult(
                        message=(
                            f"{label} did not report live context occupancy or window size yet. "
                            f"Vendor-reported session totals: {totals}."
                        )
                    )
                return CommandResult(
                    message=(
                        f"No context usage reported by {harness_title} yet \u2014 send a prompt first, "
                        "then `/context` shows vendor-reported context usage."
                    )
                )
            if host.client.active_model is None:
                if host.client.models:
                    message = (
                        "No model is chosen yet \u2014 `/model` picks one; `/context` has something to "
                        "measure after the first request."
                    )
                else:
                    message = (
                        "No model is configured yet \u2014 `/config` adds one; `/context` has something to "
                        "measure after the first request."
                    )
                return CommandResult(message=message)
            remote = getattr(host, "is_remote", False)
            service = None if remote else ctx.agent.context_report_service()
            report = None
            if service is not None:
                report = context_report_from(await service.report(host.agent.session_id))
            if report is None and not remote:
                context_of = getattr(getattr(host.client, "sessions", None), "context_of", None)
                if callable(context_of):
                    try:
                        report = await context_of(host.agent.session_id)
                    except Exception:  # noqa: BLE001 - an optional fast read falls back to the full report below
                        report = None
            if report is None:
                report = await host.client.session.context()
            if report is None:
                return CommandResult(
                    message="No request yet \u2014 send one (or resume a session), then `/context` shows the breakdown."
                )

            page_service = None if remote else ctx.agent.context_page_service()
            active_workspace = host.client.workspace if remote else workspace
            if page_service is None:
                model = host.client.model
                model_name, path = model.name, host.client.session.path
                trigger, compact = model.compaction_max_tokens, model.compact_percent
                window = model.context_window
            else:
                snapshot = await page_service.snapshot(host.agent.session_id)
                model_name, path = snapshot.model_name, Path(snapshot.session_path)
                trigger, compact, window = (
                    snapshot.compaction_max_tokens,
                    snapshot.compact_percent,
                    snapshot.context_window,
                )

            def apply(percent: float) -> None:
                """Write the chosen compaction point and report what happened."""
                host.close_page()
                try:
                    if page_service is None:
                        model, unwritten = host.client.use_compact_percent(percent)
                        name = model.name
                    else:
                        name, unwritten = page_service.set_compact_percent(percent)
                except COMMAND_ERRORS as error:
                    host.transcript.error(str(error))
                    return
                said = f"{name}: compacts at {whole_if_whole(percent)}% of the window"
                said += f" ({round(window * percent / 100):,} tokens)"
                if unwritten is None:
                    host.transcript.notice(said)
                else:
                    host.transcript.notice(f"{said} for this run; not remembered: {unwritten}")
                host.request_layout()

            usage = getattr(host.client, "usage", None)
            return CommandResult(
                widget=ContextPage(
                    report,
                    path=path,
                    workspace=active_workspace,
                    model=model_name,
                    trigger=trigger,
                    compact_percent=compact,
                    cache_hit_rate=getattr(usage, "cache_hit_rate", None),
                    cache_read_tokens=int(getattr(usage, "cache_read_tokens", 0) or 0),
                    on_apply=apply,
                    on_cancel=host.close_page,
                )
            )

        tui.register_command(
            "context", "what is filling the context window: /context opens a panel", show, when_busy="now"
        )

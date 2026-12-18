"""The ``zettcode-server`` program: parse the command line, then serve until stopped.

Nothing heavy is imported until a server is actually started: ``--help`` and ``--version`` answer without loading
FastAPI, the agent, or the SDK, which is what keeps the command that explains the program the fastest one it has.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from zettcode.version import __version__

from .settings import DEFAULT_HOST, DEFAULT_PERMISSION, DEFAULT_PORT, TOKEN_VARIABLE, Settings


def build_parser(*, stdio: bool = False) -> argparse.ArgumentParser:
    """Return the parser for HTTP or stdio, with the same workspace and run settings."""
    parser = argparse.ArgumentParser(
        prog="zettcode-server stdio" if stdio else "zettcode-server",
        description=(
            "Use JSON-RPC 2.0 over stdin/stdout to serve the ZettCode coding agent."
            if stdio
            else "Serve the ZettCode coding agent over HTTP, for one workspace. Prompts stream as server-sent events."
        ),
        epilog=None if stdio else "Use 'zettcode-server stdio --help' for JSON-RPC over stdin/stdout.",
    )
    parser.add_argument(
        "-w",
        "--workspace",
        metavar="DIR",
        type=Path,
        default=Path.cwd(),
        help="directory the agent works in (default: the current directory)",
    )
    if not stdio:
        parser.add_argument("--host", default=DEFAULT_HOST, help=f"interface to bind (default: {DEFAULT_HOST})")
        parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port to bind (default: {DEFAULT_PORT})")
        parser.add_argument(
            "--token",
            default=None,
            help=f"bearer token every endpoint but /health requires (default: ${TOKEN_VARIABLE}, or none)",
        )
    permission_choices = (
        ("session", "deny", "ask", "safe", "full", "auto")
        if stdio
        else (
            "deny",
            "ask",
            "safe",
            "full",
            "auto",
        )
    )
    parser.add_argument(
        "--permission",
        choices=permission_choices,
        default=DEFAULT_PERMISSION,
        help=f"shell permission a run starts at (default: {DEFAULT_PERMISSION}); auto is the old name of full",
    )
    parser.add_argument(
        "--harness",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "start with the just-in-time harness on (--no-harness turns it off); by default the configuration decides,"
            " and [harness] jit starts it on unless it says false"
        ),
    )
    parser.add_argument("--model", default=None, help="model to start on, by name (default: the first configured)")
    parser.add_argument("--effort", default=None, help="reasoning effort to start on (default: the model's own)")
    parser.add_argument("--config", metavar="FILE", type=Path, default=None, help="configuration file to read")
    parser.add_argument(
        "--log-level",
        choices=("critical", "error", "warning", "info", "debug", "trace"),
        default="info",
        help="log level (default: info)",
    )
    parser.add_argument("--version", action="version", version=version_text())
    return parser


def version_text() -> str:
    """Return the line ``--version`` prints: the server and the agent are one package, so one version."""
    return f"zettcode-server {__version__}"


def settings_from(argv: list[str] | None = None, *, stdio: bool = False) -> Settings:
    """Return the settings the arguments name; ``--help`` and ``--version`` exit here, before any import."""
    args = build_parser(stdio=stdio).parse_args(argv)
    if not stdio and not 0 < args.port < 65536:
        raise SystemExit(f"zettcode-server: --port must be between 1 and 65535, not {args.port}")
    workspace = args.workspace.expanduser()
    if not workspace.is_dir():
        raise SystemExit(f"zettcode-server: no such directory: {workspace}")
    return Settings(
        workspace=workspace.resolve(),
        host=DEFAULT_HOST if stdio else args.host,
        port=DEFAULT_PORT if stdio else args.port,
        token=None if stdio else args.token or os.environ.get(TOKEN_VARIABLE) or None,
        permission=None if args.permission == "session" else args.permission,
        harness=args.harness,
        model=args.model,
        effort=args.effort,
        config_path=args.config.expanduser() if args.config is not None else None,
        log_level=args.log_level,
    )


def main(argv: list[str] | None = None) -> None:
    """Installed console-script entry point: serve until interrupted."""
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["stdio"]:
        settings = settings_from(arguments[1:], stdio=True)
        from .stdio import run_stdio

        run_stdio(settings)
        return
    settings = settings_from(arguments)
    from .app import create_app

    try:
        import uvicorn
    except ImportError as error:  # pragma: no cover - the wheel declares it
        raise SystemExit(f"zettcode-server: uvicorn is not installed: {error}") from error

    token = "on" if settings.token else "off"
    print(
        f"{version_text()} · {settings.url} · workspace {settings.workspace} · permission {settings.permission} "
        f"· token {token}",
        flush=True,
    )
    import asyncio

    from zettcode.sdk.errors import ConfigurationError

    app = create_app(settings)
    config = uvicorn.Config(app, host=settings.host, port=settings.port, log_level=settings.log_level, lifespan="off")

    async def serve() -> None:
        # Own startup outside uvicorn's lifespan wrapper so configuration errors print one line, not a traceback.
        async with app.router.lifespan_context(app):
            await uvicorn.Server(config).serve()

    try:
        if hasattr(config, "get_loop_factory"):
            # Uvicorn 0.36+ supplies a runner shim for Python versions without asyncio.run(loop_factory=...).
            from uvicorn._compat import asyncio_run

            asyncio_run(serve(), loop_factory=config.get_loop_factory())
        else:
            config.setup_event_loop()
            asyncio.run(serve())
    except ConfigurationError as error:
        raise SystemExit(f"zettcode-server: {error}") from error
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

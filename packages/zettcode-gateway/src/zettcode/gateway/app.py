"""The gateway as a web application: sign-in, the JSON endpoints, the event socket, and the page itself.

Session operations live in :mod:`.service`; the web app decides what it exposes. Its private chats are the daemon
roles created through this app, while the graph and groups describe the whole broker. Every route but the page, its
files and the sign-in asks for a signed-in browser (a cookie) or the token as a bearer.

The gateway can start agents that run commands, so a browser is trusted only after it has shown the token, the cookie
is not readable by the page's scripts and is not sent across sites, and a request that carries an ``Origin`` has to
carry the gateway's own.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hmac
import json
import logging
import os
import secrets
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from zettcode.version import __version__

from .audit import Audit
from .backend import Backend, GatewayStartError
from .bots import VendorBots
from .external_backend import ExternalBackend
from .metrics import Metrics, route_name
from .roles import Roles
from .runfile import clear as clear_runfile
from .runfile import write as write_runfile
from .service import Gateway, GatewayError
from .settings import Settings

logger = logging.getLogger("zettcode.gateway")

#: The folder that holds the page, its script and its style.
STATIC = Path(__file__).parent / "static"

#: What a checkout that has not built the page says instead of it.
NOT_BUILT = (
    "The gateway's page has not been built in this checkout. Run `make gateway-ui` (needs Node 20+), or install the "
    "published package, which carries it. The API is up."
)

#: The cookie a signed-in browser carries, and how long it stays good.
COOKIE = "zg_session"
COOKIE_SECONDS = 30 * 24 * 3600

#: The most a request body may be, in bytes. A message is at most 32,000 characters.
MAX_BODY = 256 * 1024

#: The most a message that sends pictures may be: what the broker takes (``MAX_MESSAGE_BODY``, which a test keeps equal).
MAX_SEND_BODY = (1 << 20) + (8 << 20) // 3 * 4 + 4

#: Wrong tokens tolerated in a window before sign-in is refused for a while.
LOGIN_FAILURES = 8
LOGIN_WINDOW = 600.0

#: What a WebSocket is closed with when it is not signed in.
UNAUTHORIZED = 4401

#: The subprotocol a native client asks for, and the prefix under which it offers its token. A browser cannot put an
#: ``Authorization`` header on a WebSocket, so the token goes beside the subprotocol, base64url-encoded: a protocol
#: name is a token and base64url is made of token characters.
WS_PROTOCOL = "zettcode"
WS_TOKEN_PREFIX = "zettcode.token."

#: The names a browser on this machine reaches it by.
LOOPBACK_NAMES = frozenset({"127.0.0.1", "::1", "localhost"})

#: What the page may load: its own files, and inline styles (the math typesetter writes them) but never inline script, so a message with
#: markup in it has nowhere to run. Images from other sites are not loaded: a message cannot make the page call out.
POLICY = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)


class Auth:
    """Who is signed in: the tokens, the cookies issued for them, and how many wrong tokens have been tried.

    There are two roles. The ``token`` signs in as ``write`` (everything), the optional ``read_token`` as ``read`` (it
    may look at everything and change nothing). With no token at all every request on this machine is ``write``.
    """

    def __init__(self, token: str, clock: Callable[[], float] = time.monotonic, read_token: str = "") -> None:
        self.token = token
        # A read token equal to the write token would silently be the write token; there is no read-only then.
        self.read_token = read_token if token and read_token != token else ""
        self.clock = clock
        self._sessions: dict[str, tuple[float, str]] = {}
        self._failures: deque[float] = deque()

    def token_ok(self, given: str) -> bool:
        """Return whether ``given`` is the (write) token, compared in constant time."""
        return bool(self.token) and hmac.compare_digest(given.encode(), self.token.encode())

    def token_role(self, given: str) -> str | None:
        """Return the role a token signs in as, or ``None`` when it is neither token."""
        # Both are always compared, so the time taken does not say which of them was close.
        write = self.token_ok(given)
        read = bool(self.read_token) and hmac.compare_digest(given.encode(), self.read_token.encode())
        return "write" if write else "read" if read else None

    def locked_out(self) -> bool:
        """Return whether too many wrong tokens were tried lately."""
        now = self.clock()
        while self._failures and now - self._failures[0] > LOGIN_WINDOW:
            self._failures.popleft()
        return len(self._failures) >= LOGIN_FAILURES

    def failed(self) -> None:
        """Count a wrong token."""
        self._failures.append(self.clock())

    def issue(self, role: str = "write") -> str:
        """Return a new cookie value for a browser that showed a token of this role."""
        value = secrets.token_urlsafe(32)
        now = self.clock()
        # Drop what has run out, so the table holds what can still sign in rather than every login since the start.
        for stale in [key for key, (expires, _) in self._sessions.items() if expires < now]:
            del self._sessions[stale]
        self._sessions[value] = (now + COOKIE_SECONDS, role)
        return value

    def revoke(self, value: str | None) -> None:
        """Forget a cookie, so it no longer signs anybody in."""
        if value:
            self._sessions.pop(value, None)

    def cookie_role(self, value: str | None) -> str | None:
        """Return the role a cookie was issued for, or ``None`` when it was not issued or has run out."""
        if not value:
            return None
        found = self._sessions.get(value)
        if found is None:
            return None
        if found[0] < self.clock():
            self._sessions.pop(value, None)
            return None
        return found[1]

    def cookie_ok(self, value: str | None) -> bool:
        """Return whether a cookie was issued and has not run out."""
        return self.cookie_role(value) is not None

    @property
    def open(self) -> bool:
        """Return whether there is no token, so nothing is asked of a browser but that it is on this machine."""
        return not self.token

    def role(self, connection: HTTPConnection) -> str | None:
        """Return ``write`` or ``read`` for a request or socket that is signed in, by cookie or bearer token, else ``None``.

        With no token every request is let in as ``write``, but only one addressed to this machine by name: a page on
        another site can make a browser send requests to a local port, and a name that resolves to it (DNS rebinding)
        would otherwise be trusted as the page itself.
        """
        if self.open:
            return "write" if urlsplit("//" + connection.headers.get("host", "")).hostname in LOOPBACK_NAMES else None
        cookie = self.cookie_role(connection.cookies.get(COOKIE))
        if cookie:
            return cookie
        scheme, _, given = connection.headers.get("authorization", "").partition(" ")
        return self.token_role(given.strip()) if scheme.lower() == "bearer" else None

    def allowed(self, connection: HTTPConnection) -> bool:
        """Return whether a request or socket is signed in at all, as either role."""
        return self.role(connection) is not None


def same_origin(connection: HTTPConnection, *, required: bool = False, allowed: tuple[str, ...] = ()) -> bool:
    """Return whether a request did not come from another site: it names this host in ``Origin``.

    A request with no ``Origin`` is let through unless ``required``: a browser sends one on every write and every socket,
    and with no token (nothing but this check stands between a page on another site and a gateway that runs commands) a
    program that writes to the gateway says where it is from too.

    ``allowed`` names the origins of a native client (see :attr:`Settings.allowed_origins`); they are let through as
    the gateway's own, and every request from them still has to carry the token.
    """
    origin = connection.headers.get("origin")
    if not origin:
        return not required
    if origin in allowed:
        return True
    return urlsplit(origin).netloc == connection.headers.get("host", "")


def refuses_read_only(request: Request, *, reader_may: bool, write_only: bool) -> bool:
    """Return whether a read-only sign-in may not make this request.

    The decision is the route's, declared where the route is registered (``api(..., reader_may=True)``), not read off
    the path: a route added later is refused to a reader unless it says otherwise. The rule is "any method but the
    routes that say so": marking a thread as seen (it writes the gateway's own seen file, not the sessions) is one, and
    sign-in and sign-out are public. A GET is let through unless the route is ``write_only``: the folder picker lists
    directories on the machine and belongs to starting a daemon, which a reader cannot do.
    """
    if write_only:
        return True
    return request.method not in ("GET", "HEAD") and not reader_may


def offered(connection: HTTPConnection) -> list[str]:
    """Return the WebSocket subprotocols the client offered, trimmed."""
    header = connection.headers.get("sec-websocket-protocol", "")
    return [item.strip() for item in header.split(",") if item.strip()]


def websocket_token(connection: HTTPConnection) -> str:
    """Return the token a native client offered as a subprotocol, or ``""`` when it offered none it can be read from."""
    for protocol in offered(connection):
        if not protocol.startswith(WS_TOKEN_PREFIX):
            continue
        encoded = protocol[len(WS_TOKEN_PREFIX) :]
        try:
            return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return ""
    return ""


class Headers:
    """ASGI middleware that puts the response headers every answer of the gateway carries on it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def wrapped(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                headers.extend(
                    (name.encode(), value.encode())
                    for name, value in (
                        ("content-security-policy", POLICY),
                        ("x-content-type-options", "nosniff"),
                        ("referrer-policy", "no-referrer"),
                        ("x-frame-options", "DENY"),
                    )
                )
            await send(message)

        await self.app(scope, receive, wrapped)


class Files(StaticFiles):
    """The page's files, always revalidated: the page and its script change together and must not be mixed."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache"
        return response


Handler = Callable[[Request], Awaitable[Any]]


def create_app(settings: Settings, backend: Backend | None = None, *, static: Path = STATIC) -> Starlette:
    """Return the application for these settings; a test gives a backend of its own, and the folder the page is in."""
    auth = Auth(settings.token, read_token=settings.read_token)
    audit = Audit(settings.audit_path)
    metrics = Metrics()
    allowed = settings.allowed_origins
    roles = Roles(settings.directory)
    gateway = Gateway(
        backend if backend is not None else ExternalBackend(settings.directory, settings.store),
        settings,
        roles=roles,
    )
    vendor_bots = VendorBots(gateway, roles)

    def role_threads(views: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            view
            for view in views
            if (view["kind"] == "daemon" and roles.is_native(view["id"]))
            or ("provider" in view and roles.external(view["id"]) is not None)
        ]

    def has_private_chat(session_id: str) -> bool:
        if roles.external(session_id) is not None:
            return gateway.has_vendor_thread(session_id)
        return roles.is_native(session_id) and gateway.is_daemon(session_id)

    def private_event(event: dict[str, Any]) -> dict[str, Any] | None:
        kind = event.get("type")
        if kind == "threads":
            return event | {"threads": role_threads(event["threads"])}
        if kind in ("thread", "stream", "inbound") and not has_private_chat(event["id"]):
            return None
        return event  # Graph and group traffic describe the whole broker, not just the private chats.

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        try:
            await gateway.start()
        except Exception as error:
            logger.exception("start.failed", extra={"host": settings.host, "port": settings.port})
            if isinstance(error, GatewayStartError):
                sys.stderr.write(f"zettcode gateway: {error}\n")
            raise
        # Written only once the gateway is a session: a second one that lost the session would otherwise replace
        # the record of the one that kept it. The record is what `zettcode gateway stop|restart` finds.
        write_runfile(settings)
        logger.info("start", extra={"host": settings.host, "port": settings.port})
        restore = asyncio.create_task(vendor_bots.restore())
        try:
            yield
        finally:
            restore.cancel()
            await asyncio.gather(restore, return_exceptions=True)
            clear_runfile(settings.directory, pid=os.getpid())
            await gateway.close()
            logger.info("stop", extra={"host": settings.host, "port": settings.port})

    # -- plumbing ---------------------------------------------------------------------------------
    def api(
        handler: Handler,
        *,
        public: bool = False,
        reader_may: bool = False,
        write_only: bool = False,
        private_role: bool = False,
    ) -> Callable[[Request], Awaitable[Response]]:
        """Wrap an endpoint: check who is asking, run it, and answer a refusal or a fault in the one shape."""

        async def route(request: Request) -> Response:
            status = 500
            role: str | None = None
            started = time.monotonic()
            try:
                role = auth.role(request)
                if not public and role is None:
                    raise GatewayError(401, "unauthorized", "Sign in first")
                if request.method not in ("GET", "HEAD") and not same_origin(
                    request, required=auth.open, allowed=allowed
                ):
                    raise GatewayError(403, "forbidden", "This request came from another site")
                if (
                    role == "read"
                    and not public
                    and refuses_read_only(request, reader_may=reader_may, write_only=write_only)
                ):
                    raise GatewayError(403, "read_only", "This sign-in can look but not change anything")
                if private_role and not has_private_chat(request.path_params["id"]):
                    raise GatewayError(404, "not_found", "No such bot is listed")
                result = await handler(request)
                response = result if isinstance(result, Response) else JSONResponse(result)
                status = response.status_code
                return response
            except GatewayError as error:
                status = error.status
                headers = {"retry-after": str(error.extra["retry_after"])} if "retry_after" in error.extra else None
                return JSONResponse(error.to_dict(), error.status, headers=headers)
            except Exception as error:  # noqa: BLE001 - one request failing must not end the server
                logger.exception("request.failed", extra={"method": request.method, "route": request.url.path})
                return JSONResponse(
                    {"error": {"code": "internal", "message": f"The request failed ({type(error).__name__})"}}, 500
                )
            finally:
                metrics.request(route_name(handler), request.method, status, time.monotonic() - started)
                # Every change is recorded, and so is every refusal of one: a read-only sign-in that tried to write is
                # exactly what a person reading the log wants to find. Reads are not (the page polls them).
                if not public and (request.method not in ("GET", "HEAD") or status in (401, 403)):
                    audit.record(
                        "request",
                        role=role,
                        method=request.method,
                        path=request.url.path,
                        status=status,
                        # A 5xx on a change means the gateway does not know whether it took effect.
                        outcome="unknown" if status >= 500 and request.method not in ("GET", "HEAD") else None,
                        client=request.client.host if request.client else None,
                    )

        # What this route's requests are counted under, readable by a test that the names are all different.
        setattr(route, "metrics_name", route_name(handler))  # noqa: B010
        return route

    async def body(request: Request, limit: int = MAX_BODY) -> dict[str, Any]:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise GatewayError(413, "too_long", "The request is too large")
        data = b""
        async for chunk in request.stream():
            data += chunk
            if len(data) > limit:
                raise GatewayError(413, "too_long", "The request is too large")
        try:
            parsed = json.loads(data or b"{}")
        except ValueError:
            raise GatewayError(400, "invalid", "The body is not JSON") from None
        if not isinstance(parsed, dict):
            raise GatewayError(400, "invalid", "The body is a JSON object")
        return parsed

    # -- sign-in ----------------------------------------------------------------------------------
    async def session(request: Request) -> Any:
        role = auth.role(request)
        return {"authenticated": role is not None, "open": auth.open, "role": role}

    async def login(request: Request) -> Any:
        client = request.client.host if request.client else None
        if auth.locked_out():
            audit.record("login.locked", client=client)
            metrics.login("locked")
            raise GatewayError(429, "rate", "Too many wrong tokens; wait a few minutes", retry_after=60)
        given = (await body(request)).get("token")
        role = auth.token_role(given.strip()) if isinstance(given, str) else None
        if role is None:
            auth.failed()
            audit.record("login.failed", client=client)
            metrics.login("failed")
            await asyncio.sleep(0.4)
            raise GatewayError(401, "unauthorized", "That is not the token")
        audit.record("login", role=role, client=client)
        metrics.login(role)
        response = JSONResponse({"authenticated": True, "role": role})
        response.set_cookie(
            COOKIE,
            auth.issue(role),
            max_age=COOKIE_SECONDS,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return response

    async def logout(request: Request) -> Any:
        audit.record("logout", role=auth.role(request), client=request.client.host if request.client else None)
        auth.revoke(request.cookies.get(COOKIE))
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(COOKIE, path="/")
        return response

    # -- the endpoints ----------------------------------------------------------------------------
    async def metrics_text(_: Request) -> Any:
        threads = gateway.threads()
        gauges: dict[str, float] = {
            "threads": len(threads),
            "threads_online": sum(1 for item in threads if item.get("online")),
            "threads_working": sum(1 for item in threads if item.get("status") == "working"),
            "broker_reachable": 1 if gateway.status()["broker"]["reachable"] else 0,
        }
        text = metrics.render(gauges, {"version": __version__})
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4; charset=utf-8")

    async def status(_: Request) -> Any:
        return gateway.status()

    async def config(_: Request) -> Any:
        return (await gateway.config()) | {"vendor_providers": vendor_bots.providers()}

    async def harness_models(request: Request) -> Any:
        workspace = gateway.workspace(request.query_params.get("workspace", ""))
        return await gateway.harness_models(request.path_params["id"], workspace)

    async def add_model(request: Request) -> Any:
        return await gateway.add_model(await body(request))

    async def change_model(request: Request) -> Any:
        return await gateway.change_model(request.path_params["name"], await body(request))

    async def remove_model(request: Request) -> Any:
        return await gateway.remove_model(request.path_params["name"])

    async def dirs(request: Request) -> Any:
        return gateway.browse(request.query_params.get("path", ""))

    async def threads(_: Request) -> Any:
        return {"threads": role_threads(gateway.threads()), "status": gateway.status()}

    async def graph(_: Request) -> Any:
        result = await gateway.graph()
        # The native Hub's broker metadata is not part of the public gateway response.
        if "sessions" in result:
            return {
                **result,
                "sessions": [
                    {key: value for key, value in entry.items() if key not in ("session_cache", "branch_cache")}
                    for entry in result["sessions"]
                ],
            }
        return result

    async def usage(_: Request) -> Any:
        return await gateway.usage()

    async def older(request: Request) -> Any:
        query = request.query_params
        return await gateway.older(query.get("before"), query.get("limit"), query.get("group"))

    async def send_group(request: Request) -> Any:
        given = await body(request)
        return await gateway.send_group(request.path_params["name"], str(given.get("text") or ""))

    async def join_group(request: Request) -> Any:
        return await gateway.join_group(request.path_params["name"])

    async def invite_group(request: Request) -> Any:
        given = await body(request)
        return await gateway.invite_group(request.path_params["name"], str(given.get("member") or ""))

    async def create_group(request: Request) -> Any:
        given = await body(request)
        return await gateway.create_group(str(given.get("name") or ""), given.get("members"))

    async def delete_group(request: Request) -> Any:
        return await gateway.delete_group(request.path_params["name"])

    async def leave_group(request: Request) -> Any:
        return await gateway.leave_group(request.path_params["name"])

    async def remove_group_member(request: Request) -> Any:
        return await gateway.remove_group_member(request.path_params["name"], request.path_params["member"])

    async def timeline(request: Request) -> Any:
        query = request.query_params
        return await gateway.timeline(query.get("since"), query.get("until"), query.get("limit"))

    async def thread(request: Request) -> Any:
        everything = request.query_params.get("all") in ("1", "true")
        return await gateway.thread(request.path_params["id"], everything=everything)

    async def read(request: Request) -> Any:
        await gateway.read(request.path_params["id"])
        return {"ok": True}

    async def recheck(request: Request) -> Any:
        return {"thread": await gateway.recheck(request.path_params["id"])}

    async def profile(request: Request) -> Any:
        return await gateway.update_profile(request.path_params["id"], await body(request))

    async def send(request: Request) -> Any:
        data = await body(request, MAX_SEND_BODY)
        text = data.get("text")
        reply = data.get("reply")
        if not isinstance(text, str) or (reply is not None and not isinstance(reply, bool)):
            raise GatewayError(400, "invalid", "text is a string and reply a boolean")
        sent = await gateway.send(request.path_params["id"], text, reply=reply, images=data.get("images"))
        return sent | {"status": gateway.status()}

    async def picture(request: Request) -> Any:
        data, media_type = await gateway.picture(request.path_params["id"], request.path_params["picture"])
        # Named by its own hash, so it never changes: a browser keeps it. Only a type a model takes is served (the service
        # checks it as it serves, whatever the stored file says), and the app never lets a browser guess another.
        return Response(
            data,
            media_type=media_type,
            headers={"cache-control": "private, max-age=31536000, immutable"},
        )

    def check_role_registry() -> None:
        try:
            roles.check_writable()
        except OSError as error:
            # The registry check provides a path-free reason; keep the original exception in the log.
            logger.warning("roles.preflight_failed", exc_info=error)
            raise GatewayError(
                500,
                "role_save_failed",
                f"{error}. Check roles.json in the gateway directory and restart the gateway. No bot was started.",
            ) from error

    async def list_vendor_bots(_: Request) -> Any:
        return vendor_bots.list()

    async def list_vendor_models(request: Request) -> Any:
        return await vendor_bots.models(request.path_params["provider"])

    async def create_vendor_bot(request: Request) -> Any:
        return await update_vendor_threads(vendor_bots.create(await body(request)))

    async def restart_vendor_bot(request: Request) -> Any:
        return await update_vendor_threads(vendor_bots.restart(request.path_params["id"]))

    async def stop_vendor_bot(request: Request) -> Any:
        return await update_vendor_threads(vendor_bots.stop(request.path_params["id"]))

    async def delete_vendor_bot(request: Request) -> Any:
        return await update_vendor_threads(vendor_bots.delete(request.path_params["id"]))

    async def update_vendor_threads(operation: Awaitable[Any]) -> Any:
        try:
            return await operation
        finally:
            try:
                await gateway.refresh()
            except Exception:  # noqa: BLE001 - a refresh failure does not undo the lifecycle result
                logger.exception("vendor_bots.refresh_failed")

    async def spawn(request: Request) -> Any:
        return await gateway.spawn(await body(request), before_start=check_role_registry, on_started=roles.add)

    def require_native(session_id: str) -> None:
        if not roles.is_native(session_id) or not gateway.is_daemon(session_id):
            raise GatewayError(404, "not_found", "No such daemon bot is listed")

    async def stop(request: Request) -> Any:
        require_native(request.path_params["id"])
        given = await body(request)
        return await gateway.stop(request.path_params["id"], force=given.get("force") is True)

    async def restart(request: Request) -> Any:
        require_native(request.path_params["id"])
        return await gateway.restart(request.path_params["id"])

    async def delete(request: Request) -> Any:
        session_id = request.path_params["id"]
        if not roles.is_native(session_id):
            raise GatewayError(404, "not_found", "No such bot is listed")
        return await gateway.delete(session_id, on_deleted=roles.discard)

    async def log(request: Request) -> Any:
        require_native(request.path_params["id"])
        return await gateway.log(request.path_params["id"])

    async def index(_: Request) -> Response:
        page = static / "index.html"
        if not page.is_file():
            # The page is built from clients/gateway when a distribution is made and is not kept in the repository, so a
            # checkout that has not built it has an API and no page: say so, rather than answer 404 to the first request.
            return PlainTextResponse(NOT_BUILT, status_code=503)
        return FileResponse(page, headers={"cache-control": "no-store"})

    async def manifest(_: Request) -> Response:
        return FileResponse(
            static / "manifest.webmanifest",
            media_type="application/manifest+json",
            headers={"cache-control": "no-cache"},
        )

    async def worker(_: Request) -> Response:
        script = static / "sw.js"
        if not script.is_file():
            return PlainTextResponse("", status_code=404)
        # Served from the root so its scope is the whole page, and never cached: a browser checks it afresh anyway, and
        # an old worker must not outlive the page it belongs to.
        return FileResponse(script, media_type="text/javascript", headers={"cache-control": "no-cache"})

    # -- the event socket -------------------------------------------------------------------------
    async def events(websocket: WebSocket) -> None:
        protocols = offered(websocket)
        subprotocol = WS_PROTOCOL if WS_PROTOCOL in protocols else None
        offered_role = auth.role(websocket) or auth.token_role(websocket_token(websocket))
        client = websocket.client.host if websocket.client else None
        if offered_role is None or not same_origin(websocket, required=auth.open, allowed=allowed):
            audit.record_limited("socket.refused", client or "-", client=client)
            # Accept first: a close before the handshake is an HTTP refusal, which a browser reports as 1006, and the
            # page could not tell a refused token from a dropped network. Echo the offered subprotocol as well: a
            # browser that negotiated one refuses a handshake that comes back without it.
            await websocket.accept(subprotocol=subprotocol)
            await websocket.close(UNAUTHORIZED)
            return
        # The socket only sends events: the page writes over HTTP, where a read-only sign-in is refused. Nothing a
        # client sends on it is acted on, so a read-only sign-in may hold it; this is where to refuse a frame that
        # ever changes something.
        # A native client offers ``zettcode`` beside its token; echo it, or the browser would refuse the socket.
        await websocket.accept(subprotocol=subprotocol)
        queue = gateway.subscribe(project=private_event)

        async def pump() -> None:
            with contextlib.suppress(Exception):
                while True:
                    event = await queue.get()
                    if event.get("type") == "close":
                        await websocket.close(1013)  # "try again later": the page reconnects and reads everything again
                        return
                    await websocket.send_text(json.dumps(event, separators=(",", ":")))

        writer = asyncio.ensure_future(pump())
        # Counted and logged only once the socket is accepted and subscribed, right before the ``try`` whose ``finally``
        # takes it off: a handshake that fails earlier would otherwise leave the gauge one too high and the audit log
        # showing a sign-in that never had a socket.
        audit.record("socket", role=offered_role, client=client)
        metrics.socket_opened()
        try:
            while True:
                await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            gateway.unsubscribe(queue)
            metrics.socket_closed()

    routes = [
        Route("/", index),
        Route("/manifest.webmanifest", manifest),
        Route("/sw.js", worker),
        Route("/api/session", api(session, public=True)),
        Route("/api/login", api(login, public=True), methods=["POST"]),
        Route("/api/logout", api(logout, public=True), methods=["POST"]),
        Route("/api/status", api(status)),
        Route("/metrics", api(metrics_text)),
        Route("/api/config", api(config)),
        Route("/api/models", api(add_model), methods=["POST"]),
        Route("/api/models/{name:path}", api(change_model), methods=["PATCH"]),
        Route("/api/models/{name:path}", api(remove_model), methods=["DELETE"]),
        Route("/api/dirs", api(dirs, write_only=True)),
        Route("/api/graph", api(graph)),
        Route("/api/usage", api(usage)),
        Route("/api/graph/timeline", api(timeline)),
        Route("/api/graph/older", api(older)),
        Route("/api/threads", api(threads)),
        Route("/api/threads/{id}", api(thread, private_role=True)),
        Route("/api/threads/{id}/read", api(read, reader_may=True, private_role=True), methods=["POST"]),
        Route("/api/threads/{id}/profile", api(profile, private_role=True), methods=["PATCH"]),
        Route("/api/threads/{id}/recheck", api(recheck, private_role=True), methods=["POST"]),
        Route("/api/threads/{id}/send", api(send, private_role=True), methods=["POST"]),
        Route("/api/threads/{id}/pictures/{picture}", api(picture, private_role=True)),
        Route("/api/groups", api(create_group), methods=["POST"]),
        Route("/api/groups/{name}", api(delete_group), methods=["DELETE"]),
        Route("/api/groups/{name}/send", api(send_group), methods=["POST"]),
        Route("/api/groups/{name}/join", api(join_group), methods=["POST"]),
        Route("/api/groups/{name}/members", api(invite_group), methods=["POST"]),
        Route("/api/groups/{name}/members/{member}", api(remove_group_member), methods=["DELETE"]),
        Route("/api/groups/{name}/leave", api(leave_group), methods=["POST"]),
        Route("/api/bots/vendor", api(list_vendor_bots)),
        Route("/api/bots/vendor/models/{provider}", api(list_vendor_models, write_only=True)),
        Route("/api/harnesses/{id}/models", api(harness_models, write_only=True)),
        Route("/api/bots/vendor", api(create_vendor_bot), methods=["POST"]),
        Route("/api/bots/vendor/{id}/restart", api(restart_vendor_bot), methods=["POST"]),
        Route("/api/bots/vendor/{id}/stop", api(stop_vendor_bot), methods=["POST"]),
        Route("/api/bots/vendor/{id}", api(delete_vendor_bot), methods=["DELETE"]),
        Route("/api/daemons", api(spawn), methods=["POST"]),
        Route("/api/daemons/{id}", api(delete), methods=["DELETE"]),
        Route("/api/daemons/{id}/stop", api(stop, private_role=True), methods=["POST"]),
        Route("/api/daemons/{id}/restart", api(restart, private_role=True), methods=["POST"]),
        Route("/api/daemons/{id}/log", api(log, private_role=True)),
        WebSocketRoute("/api/events", events),
        Mount("/static", Files(directory=static, check_dir=False), name="static"),
    ]
    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[
            # Outermost, so a refusal from the routes below still carries the headers a native client's browser
            # needs to read it, and a preflight is answered before it can be mistaken for a write that needs the token.
            Middleware(
                CORSMiddleware,
                allow_origins=list(allowed),
                allow_methods=["GET", "HEAD", "POST", "PATCH", "DELETE", "OPTIONS"],
                allow_headers=["authorization", "content-type"],
                # The desktop page, or an operator's --client-origin page, can be reached over a private network;
                # the allowlist is what keeps a public page out, and the token is still required.
                allow_private_network=True,
                max_age=600,
            ),
            Middleware(Headers),
        ],
    )
    app.state.gateway = gateway
    app.state.auth = auth
    return app

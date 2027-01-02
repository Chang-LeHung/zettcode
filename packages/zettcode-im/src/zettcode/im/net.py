"""Shared outbound network resilience helpers for ``zettcode-im``.

Centralizes safe HTTP/WebSocket client construction, proxy discovery that degrades gracefully when
optional SOCKS packages (``python-socks`` / ``socksio``) are absent, bounded WebSocket sends/closes
that cannot hang on half-open sockets, TCP keepalive setup, jittered backoff, and lightweight
network-change fingerprinting.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import ipaddress
import logging
import random
import re
import socket
import ssl
import time
import urllib.request
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 20.0
DEFAULT_WRITE_TIMEOUT = 15.0
DEFAULT_POOL_TIMEOUT = 10.0
DEFAULT_WS_OPEN_TIMEOUT = 15.0
DEFAULT_WS_CLOSE_TIMEOUT = 5.0
DEFAULT_WS_SEND_TIMEOUT = 10.0
DEFAULT_WS_PING_INTERVAL = 20.0
DEFAULT_WS_PING_TIMEOUT = 20.0
DEFAULT_WS_MAX_SIZE = 8 * 1024 * 1024


def has_socks_ws_support() -> bool:
    """Return whether ``python-socks`` is installed for ``websockets`` SOCKS proxy support."""
    return importlib.util.find_spec("python_socks") is not None


def has_socks_http_support() -> bool:
    """Return whether ``socksio`` is installed for ``httpx`` SOCKS proxy support."""
    return importlib.util.find_spec("socksio") is not None


def _safe_getproxies() -> dict[str, str]:
    """Read environment and OS proxy settings without ever raising on platform quirks."""
    try:
        raw = urllib.request.getproxies()
    except Exception:  # noqa: BLE001
        return {}
    return {
        str(k).lower(): str(v).strip()
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
    }


def _safe_proxy_bypass(host_port: str) -> bool:
    try:
        return bool(urllib.request.proxy_bypass(host_port))
    except Exception:  # noqa: BLE001
        return False


def _normalize_proxy_url(scheme_key: str, raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if "://" not in value:
        value = f"socks5h://{value}" if scheme_key == "socks" else f"http://{value}"
    elif scheme_key == "socks" and value.lower().startswith("http://"):
        # macOS SystemConfiguration reports SOCKS proxies as {"socks": "http://host:port"}.
        value = "socks5h://" + value[7:]
    return value


def _proxy_scheme(proxy_url: str) -> str:
    return (urlparse(proxy_url).scheme or "").strip().lower()


def _is_socks_proxy(proxy_url: str) -> bool:
    return _proxy_scheme(proxy_url).startswith("socks")


def _is_http_proxy(proxy_url: str) -> bool:
    return _proxy_scheme(proxy_url) in ("http", "https")


def _redact_url(url: str) -> str:
    """Strip credentials and query parameters from a URL before logging."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return "<redacted>"
    host = parsed.hostname or ""
    if not host:
        return "<redacted>"
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    scheme = parsed.scheme or "http"
    return f"{scheme}://{host}{port}"


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _is_ipv4_network(value: str) -> bool:
    if "/" not in value:
        return False
    try:
        net = ipaddress.ip_network(value, strict=False)
    except ValueError:
        return False
    return isinstance(net, ipaddress.IPv4Network)


def _host_matches_no_proxy(host: str, no_proxy: str) -> bool:
    """Check whether ``host`` matches a comma-separated ``NO_PROXY`` specification."""
    if not no_proxy:
        return False
    target = host.strip().lower().rstrip(".")
    target_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    with contextlib.suppress(ValueError):
        target_ip = ipaddress.ip_address(target)
    for raw_entry in no_proxy.split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if entry.startswith("<") and entry.endswith(">"):
            if entry == "<local>" and "." not in target and target_ip is None:
                return True
            continue
        if "://" in entry:
            entry = (urlparse(entry).hostname or "").strip().lower()
        elif entry.startswith("[") and "]" in entry:
            entry = entry[1 : entry.index("]")]
        elif ":" in entry and "/" not in entry and entry.count(":") == 1:
            entry = entry.split(":", 1)[0]
        if not entry:
            continue
        if "/" in entry and target_ip is not None:
            with contextlib.suppress(ValueError):
                if target_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            continue
        if entry.startswith("*."):
            suffix = entry[1:]
            if target == suffix[1:] or target.endswith(suffix):
                return True
        elif entry.startswith("."):
            if target == entry[1:] or target.endswith(entry):
                return True
        elif target == entry or target.endswith(f".{entry}"):
            return True
    return False


def resolve_ws_proxy(
    url: str, *, proxies: dict[str, str] | None = None, socks_supported: bool | None = None
) -> str | None:
    """Resolve a usable proxy URL for ``url`` without picking SOCKS when ``python-socks`` is missing.

    ``websockets`` 15+ inspects ``urllib.request.getproxies()`` and prefers ``socks`` over ``https``,
    which immediately raises ``ImportError: connecting through a SOCKS proxy requires python-socks``
    whenever a macOS VPN/proxy tool exposes both HTTP and SOCKS system proxies.
    """
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return None
    port = parsed.port or (443 if parsed.scheme.lower() == "wss" else 80)

    if proxies is None:
        if _safe_proxy_bypass(f"{host}:{port}"):
            return None
        table = _safe_getproxies()
    else:
        table = {k.lower(): v.strip() for k, v in proxies.items() if v.strip()}
        if _host_matches_no_proxy(host, table.get("no", "")):
            return None

    allow_socks = has_socks_ws_support() if socks_supported is None else socks_supported

    is_secure = parsed.scheme.lower() == "wss"
    # Prefer explicit WS/HTTP CONNECT proxies over SOCKS; only fall back to SOCKS if supported.
    order = ("wss", "https", "socks", "all") if is_secure else ("ws", "http", "https", "socks", "all")
    for key in order:
        raw = table.get(key)
        if not raw:
            continue
        candidate = _normalize_proxy_url(key, raw)
        if not candidate:
            continue
        if _is_socks_proxy(candidate):
            if allow_socks:
                return candidate
            continue
        if _is_http_proxy(candidate):
            return candidate
    return None


def _validate_httpx_pattern(pattern: str) -> bool:
    """Return whether ``httpx`` accepts ``pattern`` as a mount URLPattern without raising."""
    try:
        from httpx._utils import URLPattern

        URLPattern(pattern)
    except Exception:  # noqa: BLE001
        return False
    return True


def _build_safe_httpx_mounts(
    *,
    proxies: dict[str, str],
    verify: Any,
    limits: Any,
    allow_socks: bool = False,
) -> dict[str, Any]:
    """Build ``httpx`` mounts from ``proxies``, skipping unsupported SOCKS and malformed ``NO_PROXY`` rules."""
    import httpx

    no_hosts = [item.strip() for item in proxies.get("no", "").split(",") if item.strip()]
    if "*" in no_hosts:
        return {}

    mounts: dict[str, Any] = {}
    for scheme in ("http", "https", "all"):
        raw = proxies.get(scheme)
        if not raw:
            continue
        normalized = _normalize_proxy_url(scheme, raw)
        if not normalized:
            continue
        if _is_socks_proxy(normalized):
            if not allow_socks:
                continue
        elif not _is_http_proxy(normalized):
            continue
        try:
            mounts[f"{scheme}://"] = httpx.AsyncHTTPTransport(verify=verify, limits=limits, proxy=normalized)
        except Exception:  # noqa: BLE001 - malformed proxy string must not crash client creation
            continue

    if not mounts:
        return {}

    for hostname in no_hosts:
        if hostname.startswith("<") and hostname.endswith(">"):
            # macOS SystemConfiguration sentinel such as "<local>" is not a URLPattern.
            continue
        if "://" in hostname:
            key = hostname
        elif _is_ip_literal(hostname):
            bracketed = f"[{hostname}]" if ":" in hostname else hostname
            key = f"all://{bracketed}"
        elif _is_ipv4_network(hostname):
            key = f"all://{hostname}"
        elif hostname.lower() == "localhost":
            key = "all://localhost"
        elif hostname.startswith("*."):
            key = f"all://{hostname}"
        elif hostname.startswith("."):
            key = f"all://*{hostname}"
        else:
            key = f"all://*{hostname}"
        # Skip entries rejected by httpx URLPattern (e.g., IPv6 CIDRs like fe80::/10 or fc00::/7 on macOS VPNs).
        if _validate_httpx_pattern(key):
            mounts[key] = None
    return mounts


def make_http_client(
    *,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    write_timeout: float = DEFAULT_WRITE_TIMEOUT,
    pool_timeout: float = DEFAULT_POOL_TIMEOUT,
    follow_redirects: bool = False,
    proxies: dict[str, str] | None = None,
    socks_supported: bool | None = None,
) -> Any:
    """Create an ``httpx.AsyncClient`` with reliable TLS roots, structured timeouts, and safe proxy handling."""
    import httpx

    from zettcode.engine.tls import client_ssl_context

    verify = client_ssl_context()
    timeout = httpx.Timeout(
        connect=connect_timeout,
        read=read_timeout,
        write=write_timeout,
        pool=pool_timeout,
    )
    limits = httpx.Limits(
        max_keepalive_connections=10,
        max_connections=20,
        keepalive_expiry=30.0,
    )
    allow_socks = has_socks_http_support() if socks_supported is None else socks_supported
    table = _safe_getproxies() if proxies is None else {k.lower(): v.strip() for k, v in proxies.items() if v.strip()}
    mounts = _build_safe_httpx_mounts(proxies=table, verify=verify, limits=limits, allow_socks=allow_socks)
    return httpx.AsyncClient(
        timeout=timeout,
        limits=limits,
        verify=verify,
        follow_redirects=follow_redirects,
        trust_env=False,
        mounts=mounts or None,
    )


def _enable_tcp_keepalive(ws: Any) -> None:
    """Enable OS-level TCP keepalive on an open WebSocket transport (best-effort)."""
    transport = getattr(ws, "transport", None)
    if transport is None:
        return
    get_extra = getattr(transport, "get_extra_info", None)
    if not callable(get_extra):
        return
    sock = get_extra("socket")
    if sock is None:
        return
    with contextlib.suppress(OSError, AttributeError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # Tune keepalive probes where the OS exposes constants so dead NAT entries fail faster.
    if hasattr(socket, "TCP_KEEPIDLE"):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
    elif hasattr(socket, "TCP_KEEPALIVE"):  # macOS
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, 30)
    if hasattr(socket, "TCP_KEEPINTVL"):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
    if hasattr(socket, "TCP_KEEPCNT"):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)


_PROXY_AUTH_RE = re.compile(r"\b407\b")


def _is_proxy_auth_error(error: BaseException) -> bool:
    resp = getattr(error, "response", None)
    if resp is not None and getattr(resp, "status_code", None) == 407:
        return True
    msg = str(error)
    return bool(_PROXY_AUTH_RE.search(msg)) or "proxy authentication" in msg.lower()


async def ws_connect(
    url: str,
    *,
    ping_interval: float | None = DEFAULT_WS_PING_INTERVAL,
    ping_timeout: float | None = DEFAULT_WS_PING_TIMEOUT,
    open_timeout: float = DEFAULT_WS_OPEN_TIMEOUT,
    close_timeout: float = DEFAULT_WS_CLOSE_TIMEOUT,
    max_size: int = DEFAULT_WS_MAX_SIZE,
    connect_fn: Any | None = None,
    proxies: dict[str, str] | None = None,
    **extra: Any,
) -> Any:
    """Open a WebSocket with safe proxy resolution, automatic direct fallback, TLS roots, and TCP keepalive."""
    import websockets
    from websockets.exceptions import InvalidProxy, ProxyError

    from zettcode.engine.tls import ws_ssl_kwargs

    opener = connect_fn or websockets.connect
    kwargs: dict[str, Any] = {
        "ping_interval": ping_interval,
        "ping_timeout": ping_timeout,
        "open_timeout": open_timeout,
        "close_timeout": close_timeout,
        "max_size": max_size,
        **ws_ssl_kwargs(url),
        **extra,
    }
    explicit_proxy = "proxy" in extra
    resolved_proxy = extra["proxy"] if explicit_proxy else resolve_ws_proxy(url, proxies=proxies)
    kwargs["proxy"] = resolved_proxy

    try:
        ws = await asyncio.wait_for(opener(url, **kwargs), timeout=open_timeout + 5.0)
    except ssl.SSLError:
        raise
    except (OSError, asyncio.TimeoutError, TimeoutError, ProxyError, InvalidProxy, ImportError) as error:
        if explicit_proxy or resolved_proxy is None or _is_proxy_auth_error(error):
            raise
        # When offline (no default route), avoid doubling the handshake timeout with a direct attempt.
        if connect_fn is None and proxies is None and not _default_route_ip():
            raise
        logger.debug(
            "WebSocket connect via proxy %s failed (%s); retrying direct",
            _redact_url(resolved_proxy),
            type(error).__name__,
        )
        direct_kwargs = {**kwargs, "proxy": None}
        try:
            ws = await asyncio.wait_for(opener(url, **direct_kwargs), timeout=open_timeout + 5.0)
        except Exception as direct_error:
            raise direct_error from error

    _enable_tcp_keepalive(ws)
    return ws


async def safe_ws_send(ws: Any, data: str | bytes, *, timeout: float = DEFAULT_WS_SEND_TIMEOUT) -> None:
    """Send a WebSocket frame with a hard timeout so a stalled half-open socket cannot hang forever."""
    await asyncio.wait_for(ws.send(data), timeout=timeout)


async def safe_ws_close(ws: Any, *, timeout: float = 3.0) -> None:
    """Close a WebSocket with a hard timeout, aborting the underlying transport if close hangs."""
    if ws is None:
        return
    try:
        await asyncio.wait_for(ws.close(), timeout=timeout)
    except Exception:  # noqa: BLE001
        transport = getattr(ws, "transport", None)
        abort = getattr(transport, "abort", None)
        if callable(abort):
            with contextlib.suppress(Exception):
                abort()


class RetiredHttpPool:
    """Bounded grace-period holder for retired ``httpx.AsyncClient`` instances.

    Swapping out a stale HTTP pool on transient send/API errors avoids aborting concurrent in-flight
    requests on that client, while draining clients older than ``grace_seconds`` (or exceeding
    ``max_kept``) prevents unbounded file-descriptor leaks on long-lived adapters.
    """

    def __init__(self, *, grace_seconds: float = 30.0, max_kept: int = 4) -> None:
        self._grace_seconds = max(0.0, float(grace_seconds))
        self._max_kept = max(1, int(max_kept))
        self._items: list[tuple[float, Any]] = []

    async def retire(self, client: Any) -> None:
        """Retire ``client`` and close any previously retired clients past the grace period or cap."""
        if client is not None:
            self._items.append((time.monotonic(), client))
        await self.drain(force=False)

    async def drain(self, *, force: bool = False) -> None:
        """Close retired clients; when ``force`` is ``False``, only close expired or overflow entries."""
        if not self._items:
            return
        if force:
            to_close = [client for _, client in self._items]
            self._items.clear()
        else:
            now = time.monotonic()
            keep: list[tuple[float, Any]] = []
            to_close = []
            for ts, client in self._items:
                if now - ts >= self._grace_seconds:
                    to_close.append(client)
                else:
                    keep.append((ts, client))
            while len(keep) > self._max_kept:
                _, oldest = keep.pop(0)
                to_close.append(oldest)
            self._items = keep
        for client in to_close:
            with contextlib.suppress(Exception):
                await client.aclose()


def is_transient_transport_error(error: BaseException) -> bool:
    """Return whether ``error`` (or its cause chain) looks like a transient socket/network/WS/HTTP error."""
    try:
        import httpx

        httpx_transient: tuple[type[BaseException], ...] = (httpx.TransportError, httpx.TimeoutException)
    except ImportError:
        httpx_transient = ()

    try:
        from websockets.exceptions import ConnectionClosed

        ws_transient: tuple[type[BaseException], ...] = (ConnectionClosed,)
    except ImportError:
        ws_transient = ()

    seen: set[int] = set()
    cur: BaseException | None = error
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return False
        if isinstance(
            cur,
            (OSError, asyncio.TimeoutError, TimeoutError, ConnectionError, *httpx_transient, *ws_transient),
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _default_route_ip() -> str:
    """Return the local source IP selected by the kernel routing table for outbound internet traffic.

    Uses a non-blocking UDP ``connect()`` which sends zero network packets and completes in <1ms.
    Returns ``""`` when offline or when no default route is available.
    """
    for family, target in ((socket.AF_INET, ("8.8.8.8", 80)), (socket.AF_INET6, ("2001:4860:4860::8888", 80))):
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socket.SOCK_DGRAM)
            sock.setblocking(False)
            sock.connect(target)
            addr = sock.getsockname()
            if addr and isinstance(addr[0], str):
                return addr[0]
        except OSError:
            continue
        finally:
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()
    return ""


def network_fingerprint() -> tuple[tuple[tuple[str, str], ...], str]:
    """Return a lightweight ``(proxies, default_route_ip)`` snapshot for detecting network/VPN changes."""
    proxies = tuple(sorted(_safe_getproxies().items()))
    return proxies, _default_route_ip()


def backoff_delay(failures: int, schedule: Sequence[float], *, jitter: float = 0.2) -> float:
    """Return exponential backoff seconds from ``schedule`` with bounded ±``jitter``."""
    if not schedule:
        return 1.0
    idx = min(max(0, failures), len(schedule) - 1)
    base = float(schedule[idx])
    if jitter <= 0.0 or base <= 0.0:
        return max(0.0, base)
    factor = 1.0 + random.uniform(-jitter, jitter)
    return max(0.1, base * factor)


__all__ = [
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_POOL_TIMEOUT",
    "DEFAULT_READ_TIMEOUT",
    "DEFAULT_WRITE_TIMEOUT",
    "DEFAULT_WS_CLOSE_TIMEOUT",
    "DEFAULT_WS_MAX_SIZE",
    "DEFAULT_WS_OPEN_TIMEOUT",
    "DEFAULT_WS_PING_INTERVAL",
    "DEFAULT_WS_PING_TIMEOUT",
    "DEFAULT_WS_SEND_TIMEOUT",
    "RetiredHttpPool",
    "backoff_delay",
    "has_socks_http_support",
    "has_socks_ws_support",
    "is_transient_transport_error",
    "make_http_client",
    "network_fingerprint",
    "resolve_ws_proxy",
    "safe_ws_close",
    "safe_ws_send",
    "ws_connect",
]

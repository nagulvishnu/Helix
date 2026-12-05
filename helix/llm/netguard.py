"""Outbound-request guard for model providers (SSRF / DNS-rebinding defence).

A user's BYOK ``base_url`` makes the server issue HTTP requests to a host the
user chose. Without a guard that is a server-side request forgery primitive:
``http://2130706433/``, ``http://127.1/`` or a DNS name that resolves to
loopback would all reach services that only trust the local machine,
including CODRA itself (BUG-015).

Two layers:

* :func:`check_host` — used when a base URL is *saved*: refuses every spelling
  of a non-public IPv4/IPv6 literal (decimal, hex, octal, short forms) and any
  hostname that currently resolves to a non-public address.
* :class:`GuardedTransport` — used for every request to a *user-supplied* base
  URL: resolves the host once, refuses non-public answers, and connects to that
  exact IP (pinning), keeping the original ``Host`` header and TLS server name.
  A rebinding DNS answer between "check" and "connect" therefore cannot redirect
  the connection. Redirects are never followed.

Operator-configured endpoints (environment variables, e.g. a local Ollama at
``http://localhost:11434``) are trusted and are not routed through the guard.
"""
from __future__ import annotations

import ipaddress
import socket
from typing import Any

import httpx


class UnsafeDestination(Exception):
    """The destination is not a public internet address."""


def _is_public(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_unspecified or addr.is_multicast
                or getattr(addr, "is_site_local", False))


def ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse ``host`` as an IP literal in *any* spelling a resolver would accept."""
    h = (host or "").strip().strip("[]")
    if not h:
        return None
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    # inet_aton accepts the legacy forms: 2130706433, 0x7f000001, 0177.0.0.1, 127.1
    if all(c in "0123456789abcdefxABCDEFX." for c in h):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(h))
        except OSError:
            return None
    return None


def resolve_all(host: str, port: int | None = None) -> list[str]:
    infos = socket.getaddrinfo(host, port or 443, proto=socket.IPPROTO_TCP)
    return list(dict.fromkeys(info[4][0] for info in infos))


def check_host(host: str, *, resolve: bool = True) -> str | None:
    """Return an error string when ``host`` is not a public destination, else None.

    A name that does not resolve *now* is accepted here (the provider may be
    temporarily unreachable); the transport re-checks at connect time.
    """
    literal = ip_literal(host)
    if literal is not None:
        return None if _is_public(literal) else f"base_url host {host!r} is not a public address"
    if not resolve:
        return None
    try:
        addrs = resolve_all(host)
    except (socket.gaierror, UnicodeError, OSError):
        return None
    for a in addrs:
        try:
            if not _is_public(ipaddress.ip_address(a.split("%", 1)[0])):
                return f"base_url host {host!r} resolves to a non-public address"
        except ValueError:
            return f"base_url host {host!r} resolves to an unparsable address"
    return None


def pick_public_address(host: str, port: int | None) -> str:
    literal = ip_literal(host)
    if literal is not None:
        if not _is_public(literal):
            raise UnsafeDestination(f"{host} is not a public address")
        return str(literal)
    try:
        addrs = resolve_all(host, port)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise httpx.ConnectError(f"could not resolve {host}") from exc
    public: list[str] = []
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%", 1)[0])
        if not _is_public(ip):
            # One private answer poisons the whole set: a rebinding resolver
            # often mixes a public and a private record.
            raise UnsafeDestination(f"{host} resolves to a non-public address")
        public.append(str(ip))
    if not public:
        raise httpx.ConnectError(f"no address for {host}")
    return public[0]


class GuardedTransport(httpx.HTTPTransport):
    """Resolve once, refuse non-public answers, connect to the checked IP."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        ip = pick_public_address(host, request.url.port)
        if ip != host:
            port = request.url.port
            host_header = host if port is None else f"{host}:{port}"
            request.headers["Host"] = host_header
            request.url = request.url.copy_with(host=ip)
            # TLS: verify the certificate against the original name (SNI).
            request.extensions = {**request.extensions, "sni_hostname": host}
        return super().handle_request(request)


def client(timeout: Any, *, guarded: bool) -> httpx.Client:
    """An httpx client for provider calls; ``guarded`` for user-supplied base URLs."""
    if guarded:
        return httpx.Client(timeout=timeout, transport=GuardedTransport(),
                            follow_redirects=False)
    return httpx.Client(timeout=timeout, follow_redirects=False)


def safe_error_detail(response: httpx.Response, limit: int = 160) -> str:
    """A short provider error message, never the raw body.

    Only the conventional JSON ``error.message`` / ``message`` field is kept;
    an HTML page or arbitrary body (what an internal service would return) is
    dropped, so error messages cannot be used to read internal responses.
    """
    try:
        data = response.json()
    except Exception:
        return ""
    msg: Any = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
        elif isinstance(err, str):
            msg = err
        msg = msg or data.get("message")
    if not isinstance(msg, str):
        return ""
    return " ".join(msg.split())[:limit]

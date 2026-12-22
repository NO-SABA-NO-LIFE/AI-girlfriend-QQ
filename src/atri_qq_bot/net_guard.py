"""Shared network guard for downloading untrusted external URLs.

All outbound web fetches that may be influenced by chat content must use this
module: validate the URL, resolve and connect only to public addresses, check
every redirect hop, disable environment proxies, and read response bodies with
a hard byte limit. DNS is re-resolved inside the transport right before the TCP
connection is opened, and the connection is made to the validated address while
TLS keeps the original hostname for SNI/verification.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx


class UnsafeURLError(ValueError):
    """Raised when a URL points to a local, private, or otherwise unsafe host."""


class ResponseTooLargeError(ValueError):
    """Raised when a response exceeds the configured byte budget."""


def _allow_private_for_tests() -> bool:
    # Explicit test-only escape hatch for local HTTP fixture servers. Never
    # enabled by the application or its .env loader.
    return os.getenv("ATRI_NET_GUARD_ALLOW_PRIVATE", "") == "1"


def is_public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if _allow_private_for_tests():
        return True
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return bool(address.is_global) and not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def validate_public_http_url(value: str) -> str:
    candidate = str(value or "").strip()
    if not candidate or len(candidate) > 2048:
        return ""
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.casefold() not in {"http", "https"} or not hostname:
        return ""
    if parsed.username or parsed.password:
        return ""
    normalized = hostname.casefold().rstrip(".")
    if not _allow_private_for_tests() and (
        normalized in {"localhost", "localhost.localdomain"}
        or normalized.endswith((".local", ".internal", ".localhost"))
    ):
        return ""
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        address = None
    if address is not None and not is_public_ip(address):
        return ""
    host_for_netloc = f"[{normalized}]" if ":" in normalized else normalized
    if port is not None:
        if port < 1 or port > 65535:
            return ""
        netloc = f"{host_for_netloc}:{port}"
    else:
        netloc = host_for_netloc
    return urlunsplit((
        parsed.scheme.casefold(),
        netloc,
        parsed.path or "/",
        parsed.query,
        "",
    ))


def _normalize_redirect_target(current_url: str, location: str) -> str:
    if not location:
        return ""
    try:
        joined = urljoin(current_url, str(location).strip())
    except ValueError:
        return ""
    return validate_public_http_url(joined)


async def resolve_public_host(hostname: str, port: int = 443) -> list[str]:
    """Resolve *hostname* and return public IP strings, rejecting private mixes."""
    normalized = str(hostname or "").strip().strip("[]").rstrip(".")
    if not normalized:
        raise UnsafeURLError("域名无效")
    try:
        literal = ipaddress.ip_address(normalized)
    except ValueError:
        literal = None
    if literal is not None:
        if not is_public_ip(literal):
            raise UnsafeURLError("目标地址属于本机或内网")
        return [str(literal)]
    lower = normalized.casefold()
    if not _allow_private_for_tests() and (
        lower in {"localhost", "localhost.localdomain"}
        or lower.endswith((".local", ".internal", ".localhost"))
    ):
        raise UnsafeURLError("目标地址属于本机或内网")
    infos = await asyncio.to_thread(
        socket.getaddrinfo, normalized, port, type=socket.SOCK_STREAM
    )
    if not infos:
        raise UnsafeURLError("域名无法解析")
    addresses: list[str] = []
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError as exc:
            raise UnsafeURLError("域名解析结果无效") from exc
        if not is_public_ip(address):
            raise UnsafeURLError("域名解析到了本机或内网地址")
        if str(address) not in addresses:
            addresses.append(str(address))
    if not addresses:
        raise UnsafeURLError("域名无法解析")
    return addresses


async def ensure_public_hostname(url: str) -> None:
    parsed = urlsplit(url)
    hostname = parsed.hostname or ""
    try:
        port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
    except ValueError as exc:
        raise UnsafeURLError("端口无效") from exc
    await resolve_public_host(hostname, port)


def _install_public_network_backend(client: httpx.AsyncClient) -> None:
    """Replace httpx's DNS/connect backend without passing ``transport=``.

    Keeping the default transport constructor preserves compatibility with
    tests that monkeypatch ``httpx.AsyncClient`` with a MockTransport wrapper.
    MockTransport has no ``_pool`` attribute, so the swap is skipped there.
    """
    try:
        from httpcore._backends.anyio import AnyIOBackend
    except Exception:  # pragma: no cover - fallback for unexpected httpcore builds
        return

    transport = getattr(client, "_transport", None)
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        return

    class _PublicAsyncBackend(AnyIOBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ):
            addresses = await resolve_public_host(host, port)
            return await super().connect_tcp(
                addresses[0], port, timeout, local_address, socket_options
            )

    pool._network_backend = _PublicAsyncBackend()


def make_public_async_client(
    *,
    timeout: float | httpx.Timeout,
    follow_redirects: bool = False,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    client = httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=follow_redirects,
        trust_env=False,
        headers=headers,
    )
    _install_public_network_backend(client)
    return client


@asynccontextmanager
async def open_public_stream(
    url: str,
    *,
    timeout: float | httpx.Timeout = 20.0,
    headers: dict[str, str] | None = None,
    max_redirects: int = 3,
    method: str = "GET",
) -> AsyncIterator[tuple[httpx.Response, str]]:
    """Open a validated public HTTP stream, validating every redirect hop."""
    current_url = validate_public_http_url(url)
    if not current_url:
        raise UnsafeURLError("URL 无效或指向本机/内网地址")
    async with make_public_async_client(timeout=timeout, headers=headers) as client:
        for _ in range(max_redirects + 1):
            await ensure_public_hostname(current_url)
            async with client.stream(method, current_url) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    target = _normalize_redirect_target(
                        current_url, response.headers.get("location", "")
                    )
                    if not target:
                        raise UnsafeURLError("页面跳转到了无效或不安全的地址")
                    current_url = target
                    continue
                yield response, current_url
                return
        raise UnsafeURLError("页面跳转次数过多")


async def read_response_limited(
    response: httpx.Response,
    max_bytes: int,
    *,
    truncate: bool = False,
) -> bytes:
    """Read at most *max_bytes* while streaming; reject overflow by default."""
    limit = max(1, int(max_bytes))
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        remaining = limit - total
        if remaining <= 0:
            if truncate:
                break
            raise ResponseTooLargeError(f"响应超过大小上限 {limit} 字节")
        if len(chunk) > remaining:
            if truncate:
                chunks.append(chunk[:remaining])
                total = limit
                break
            raise ResponseTooLargeError(f"响应超过大小上限 {limit} 字节")
        chunks.append(chunk)
        total += len(chunk)
        if total >= limit and truncate:
            break
    return b"".join(chunks)

"""SSRF protection and outbound URL validation for HTTP workflow steps.

Blocks private, loopback, link-local, cloud metadata, CGNAT, multicast,
reserved, IPv4-mapped IPv6, NAT64, single-label Docker hostnames, and
fail-closed DNS resolution failures.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import ParseResult, urlparse

from src.config import settings
from src.lib.utils import AppError

ALLOWED_SCHEMES = frozenset({"http", "https"})

BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)

BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)

# Explicit non-global IPv4 networks (belt-and-suspenders on top of ip.is_global)
_EXTRA_BLOCKED_V4 = (
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT (RFC 6598)
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local / Cloud metadata
    ipaddress.ip_network("192.0.0.0/24"),  # IETF protocol assignments
    ipaddress.ip_network("192.0.2.0/24"),  # TEST-NET-1
    ipaddress.ip_network("198.18.0.0/15"),  # Benchmarking
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),  # TEST-NET-3
    ipaddress.ip_network("240.0.0.0/4"),  # Reserved
)

_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_IPV4_COMPAT = ipaddress.ip_network("::/96")

_OBFUSCATED_IPV4_LABEL = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|[0-9]+)$", re.IGNORECASE)

ResolverFn = Callable[[str], Awaitable[list[str]]]


def get_allowed_internal_hosts() -> set[str]:
    """Parse configured allowlist of internal hostnames (default: empty)."""
    raw = settings.http_allowed_internal_hosts
    if not raw:
        return set()
    return {h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip()}


def _strip_ip_brackets_and_zone(raw_ip: str) -> str:
    cleaned = raw_ip.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    return cleaned


def is_private_or_reserved_ip(raw_ip: str) -> bool:
    """Return True if the IP is private, loopback, link-local, metadata, or non-global.

    Handles IPv4, IPv6, IPv4-mapped IPv6 (::ffff:127.0.0.1), and NAT64
    (64:ff9b::/96) by unwrapping embedded IPv4 addresses. Unparseable IPs
    fail closed (return True).
    """
    cleaned = _strip_ip_brackets_and_zone(raw_ip)
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return True

    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_private_or_reserved_ip(str(ip.ipv4_mapped))
        if ip in _IPV4_TRANSLATED or ip in _IPV4_COMPAT:
            return True
        if ip in _NAT64_LOCAL:
            return True
        if ip in _NAT64_WELL_KNOWN:
            embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            return is_private_or_reserved_ip(str(embedded_v4))
        if ip.sixtofour is not None and is_private_or_reserved_ip(str(ip.sixtofour)):
            return True
        if ip.teredo is not None:
            server, client = ip.teredo
            if is_private_or_reserved_ip(str(server)) or is_private_or_reserved_ip(
                str(client)
            ):
                return True
        return (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or ip.is_site_local
        )

    # IPv4
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True

    return any(ip in net for net in _EXTRA_BLOCKED_V4)


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(_strip_ip_brackets_and_zone(hostname))
        return True
    except ValueError:
        return False


def _is_obfuscated_ipv4(hostname: str) -> bool:
    """Detect decimal/hex/octal IPv4 obfuscations like 2130706433 or 0177.0.0.1."""
    parts = hostname.split(".")
    if 1 <= len(parts) <= 4 and all(_OBFUSCATED_IPV4_LABEL.match(p) for p in parts):
        # Standard dotted decimal IPv4 is handled by _is_ip_literal; any non-standard
        # numeric-only form (single int, 2/3-part IPv4, leading-zero octal, 0x hex)
        # is rejected outright.
        if not _is_ip_literal(hostname):
            return True
    return False


def validate_outbound_url_sync(
    url: str,
    *,
    allowed_internal_hosts: set[str] | None = None,
) -> ParseResult:
    """Synchronously validate URL syntax, scheme, credentials, and host rules.

    Raises:
        AppError: SSRF_BLOCKED (400) if URL violates SSRF policy.
    """
    if not isinstance(url, str) or not url.strip():
        raise AppError(
            code="SSRF_BLOCKED",
            message="Outbound URL must be a non-empty string.",
            status_code=400,
        )

    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise AppError(
            code="SSRF_BLOCKED",
            message=f"Malformed outbound URL: {exc}",
            status_code=400,
        ) from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise AppError(
            code="SSRF_BLOCKED",
            message=f"URL scheme '{scheme}' is not allowed; only http and https are permitted.",
            status_code=400,
        )

    if parsed.username is not None or parsed.password is not None:
        raise AppError(
            code="SSRF_BLOCKED",
            message="URLs containing embedded credentials are not allowed.",
            status_code=400,
        )

    # Validate port syntax if present
    try:
        _ = parsed.port
    except ValueError as exc:
        raise AppError(
            code="SSRF_BLOCKED",
            message=f"Invalid port in outbound URL: {exc}",
            status_code=400,
        ) from exc

    raw_host = parsed.hostname
    if not raw_host:
        raise AppError(
            code="SSRF_BLOCKED",
            message="Outbound URL must include a hostname.",
            status_code=400,
        )

    hostname = raw_host.lower().rstrip(".")
    allowlist = (
        allowed_internal_hosts
        if allowed_internal_hosts is not None
        else get_allowed_internal_hosts()
    )
    if hostname in allowlist:
        return parsed

    if hostname in BLOCKED_HOSTNAMES or any(
        hostname.endswith(suffix) for suffix in BLOCKED_SUFFIXES
    ):
        raise AppError(
            code="SSRF_BLOCKED",
            message="Outbound requests to localhost, local, internal, or metadata hosts are blocked.",
            status_code=400,
        )

    if _is_obfuscated_ipv4(hostname):
        raise AppError(
            code="SSRF_BLOCKED",
            message="Obfuscated IP address literals are not allowed.",
            status_code=400,
        )

    if _is_ip_literal(hostname):
        if is_private_or_reserved_ip(hostname):
            raise AppError(
                code="SSRF_BLOCKED",
                message="Outbound requests to private, loopback, link-local, or reserved IP addresses are blocked.",
                status_code=400,
            )
        return parsed

    # Block single-label hostnames (e.g., Docker service names like shared-postgres, redis)
    if "." not in hostname:
        raise AppError(
            code="SSRF_BLOCKED",
            message="Single-label internal hostnames are not allowed.",
            status_code=400,
        )

    return parsed


async def resolve_host_ips(hostname: str) -> list[str]:
    """Resolve a hostname to all A/AAAA IP address strings using asyncio getaddrinfo."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            ip_str = str(sockaddr[0])
            if ip_str not in seen:
                seen.add(ip_str)
                ips.append(ip_str)
    return ips


async def validate_outbound_url(
    url: str,
    *,
    resolver: ResolverFn | None = None,
    allowed_internal_hosts: set[str] | None = None,
) -> str:
    """Validate an outbound URL synchronously and via fail-closed DNS resolution.

    Args:
        url: Target URL string.
        resolver: Optional async DNS resolver override for testing.
        allowed_internal_hosts: Optional internal host allowlist override.

    Returns:
        The validated URL string.

    Raises:
        AppError: SSRF_BLOCKED (400) if URL or any resolved IP violates policy,
            or if DNS resolution fails.
    """
    allowlist = (
        allowed_internal_hosts
        if allowed_internal_hosts is not None
        else get_allowed_internal_hosts()
    )
    parsed = validate_outbound_url_sync(url, allowed_internal_hosts=allowlist)
    hostname = (parsed.hostname or "").lower().rstrip(".")

    if hostname in allowlist or _is_ip_literal(hostname):
        return url

    resolve_fn = resolver or resolve_host_ips
    try:
        resolved_ips = await resolve_fn(hostname)
    except Exception as exc:
        raise AppError(
            code="SSRF_BLOCKED",
            message=f"DNS resolution failed for outbound host '{hostname}'.",
            status_code=400,
        ) from exc

    if not resolved_ips:
        raise AppError(
            code="SSRF_BLOCKED",
            message=f"DNS resolution returned no addresses for outbound host '{hostname}'.",
            status_code=400,
        )

    for ip_str in resolved_ips:
        if is_private_or_reserved_ip(ip_str):
            raise AppError(
                code="SSRF_BLOCKED",
                message=(
                    f"Outbound host '{hostname}' resolved to a blocked "
                    "private, loopback, link-local, or reserved IP address."
                ),
                status_code=400,
            )

    return url

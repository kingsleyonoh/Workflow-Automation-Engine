"""Unit tests for outbound URL SSRF protection."""

import pytest

from src.lib.ssrf import (
    is_private_or_reserved_ip,
    validate_outbound_url,
    validate_outbound_url_sync,
)
from src.lib.utils import AppError


class TestIpClassification:
    """Verify private, loopback, link-local, CGNAT, mapped IPv6, and NAT64 detection."""

    @pytest.mark.parametrize(
        "ip",
        [
            "127.0.0.1",
            "127.255.255.254",
            "10.0.0.1",
            "172.16.0.1",
            "172.18.0.5",
            "172.31.255.254",
            "192.168.1.1",
            "169.254.169.254",
            "169.254.0.1",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "::",
            "fc00::1",
            "fd12:3456:789a::1",
            "fe80::1",
            "fe80::1%eth0",
            "ff02::1",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:172.18.0.2",
            "::ffff:0:127.0.0.1",
            "::ffff:0:169.254.169.254",
            "::127.0.0.1",
            "::169.254.169.254",
            "2002:7f00:0001::1",
            "2002:a9fe:a9fe::1",
            "64:ff9b::127.0.0.1",
            "64:ff9b::169.254.169.254",
            "64:ff9b:1::1",
            "not-an-ip",
        ],
    )
    def test_private_or_reserved_ips_blocked(self, ip: str):
        assert is_private_or_reserved_ip(ip) is True

    @pytest.mark.parametrize(
        "ip",
        [
            "93.184.216.34",
            "1.1.1.1",
            "8.8.8.8",
            "2606:2800:220:1:248:1893:25c8:1946",
            "::ffff:93.184.216.34",
        ],
    )
    def test_public_ips_allowed(self, ip: str):
        assert is_private_or_reserved_ip(ip) is False


class TestUrlValidation:
    """Verify scheme, credentials, hostnames, IP literals, and DNS validation."""

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "ftp://example.com/resource",
            "gopher://127.0.0.1:6379/_INFO",
            "https://user:pass@api.example.com/data",
            "http://localhost/admin",
            "http://LOCALHOST./admin",
            "http://sub.localhost/admin",
            "http://service.local/api",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://shared-postgres:5432/",
            "http://shared-redis:6379/",
            "http://notification-hub:3000/api/events",
            "http://127.0.0.1:8000/api/health",
            "http://169.254.169.254/latest/meta-data/",
            "http://172.18.0.4:3000/",
            "http://[::1]:8000/",
            "http://[::ffff:169.254.169.254]/",
            "http://[::ffff:0:169.254.169.254]/",
            "http://[::127.0.0.1]/",
            "http://[2002:7f00:0001::1]/",
            "http://2130706433/",
            "http://0177.0.0.1/",
            "http://0x7f000001/",
        ],
    )
    def test_sync_blocks_ssrf_targets(self, url: str):
        with pytest.raises(AppError) as exc_info:
            validate_outbound_url_sync(url)
        assert exc_info.value.code == "SSRF_BLOCKED"

    async def test_async_blocks_dns_resolving_to_private_ip(self):
        async def fake_resolver(_host: str) -> list[str]:
            return ["93.184.216.34", "10.0.0.5"]

        with pytest.raises(AppError) as exc_info:
            await validate_outbound_url(
                "https://rebind.example.com/hook", resolver=fake_resolver
            )
        assert exc_info.value.code == "SSRF_BLOCKED"

    async def test_async_fails_closed_on_dns_error(self):
        async def failing_resolver(_host: str) -> list[str]:
            raise OSError("DNS lookup failed")

        with pytest.raises(AppError) as exc_info:
            await validate_outbound_url(
                "https://nonexistent.example.com/hook", resolver=failing_resolver
            )
        assert exc_info.value.code == "SSRF_BLOCKED"

    async def test_async_allows_public_hostname(self):
        async def public_resolver(_host: str) -> list[str]:
            return ["93.184.216.34"]

        url = await validate_outbound_url(
            "https://api.example.com/v1/ok", resolver=public_resolver
        )
        assert url == "https://api.example.com/v1/ok"

    async def test_explicit_internal_host_allowlist(self):
        url = await validate_outbound_url(
            "http://notification-hub:3000/api/events",
            allowed_internal_hosts={"notification-hub"},
        )
        assert url == "http://notification-hub:3000/api/events"

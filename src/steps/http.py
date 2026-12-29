"""HTTP step executor for external API calls.

Makes async HTTP requests via httpx with Jinja2 templating in URL,
headers, and body. Enforces SSRF protection (including per-hop redirect
validation when redirects are explicitly enabled) and streaming response
size limits. Raises step errors on non-2xx responses and transport failures.
"""

import math
import time
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import httpx

from src.api.workflow_models import is_sensitive_header_name
from src.config import settings
from src.lib.expressions import evaluate_expression
from src.lib.logger import get_logger
from src.lib.ssrf import validate_outbound_url
from src.lib.utils import AppError
from src.steps.base import BaseStepExecutor

logger = get_logger(__name__)

MAX_RESPONSE_BODY_SIZE = settings.max_response_body_size
HTTP_STEP_TIMEOUT = settings.http_step_timeout
MAX_HTTP_STEP_TIMEOUT = 600
MAX_REDIRECTS = 3

ALLOWED_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
SENSITIVE_REDIRECT_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "x-api-key"}
)


def _strip_url_query(url: str) -> str:
    """Remove userinfo, query string, and fragment before logging or errors."""
    try:
        parsed = urlparse(url)
        safe_netloc = parsed.netloc.rsplit("@", 1)[-1]
        return urlunparse((parsed.scheme, safe_netloc, parsed.path, "", "", ""))
    except Exception:
        base = url.split("?", 1)[0].split("#", 1)[0]
        if "://" in base:
            scheme, rest = base.split("://", 1)
            authority, sep, path = rest.partition("/")
            authority = authority.rsplit("@", 1)[-1]
            return f"{scheme}://{authority}{sep}{path}"
        return base


def _same_origin(url_a: str, url_b: str) -> bool:
    """Return True if two URLs share scheme, hostname, and effective port."""
    pa, pb = urlparse(url_a), urlparse(url_b)
    scheme_a = pa.scheme.lower()
    scheme_b = pb.scheme.lower()
    port_a = pa.port or (443 if scheme_a == "https" else 80)
    port_b = pb.port or (443 if scheme_b == "https" else 80)
    return (
        scheme_a == scheme_b
        and (pa.hostname or "").lower() == (pb.hostname or "").lower()
        and port_a == port_b
    )


def _strip_sensitive_headers(headers: dict[str, str]) -> dict[str, str]:
    """Remove credential-bearing headers when redirecting across origins."""
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in SENSITIVE_REDIRECT_HEADERS
        and not is_sensitive_header_name(k)
    }


async def _read_bounded_body(
    response: httpx.Response, max_bytes: int
) -> tuple[str, bool]:
    """Stream response body up to max_bytes without buffering unbounded payloads."""
    chunks: list[bytes] = []
    total = 0
    truncated = False

    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - total
        if len(chunk) > remaining:
            if remaining > 0:
                chunks.append(chunk[:remaining])
            truncated = True
            break
        chunks.append(chunk)
        total += len(chunk)

    raw_bytes = b"".join(chunks)
    encoding = response.encoding or "utf-8"
    try:
        text = raw_bytes.decode(encoding, errors="replace")
    except LookupError:
        text = raw_bytes.decode("utf-8", errors="replace")

    if truncated:
        text = text + "... [truncated]"
    return text, truncated


class HttpExecutor(BaseStepExecutor):
    """Step executor that makes async HTTP requests.

    Config: ``{ url, method, headers, body, timeout_seconds, follow_redirects }``
    Output: ``{ status_code, headers, body, duration_ms }``

    Jinja2 templating is applied to url, header values, and body.
    SSRF validation is enforced on the initial URL and on every redirect hop
    when ``follow_redirects`` is enabled. Non-2xx responses and transport
    failures raise step errors so the execution engine can apply its configured
    retry and exhaustion semantics.
    """

    async def execute(
        self, config: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute an HTTP request with the given config and context.

        Args:
            config: Step configuration with url, method, headers, body.
            context: Execution context for Jinja2 template evaluation.

        Returns:
            Dict with status_code, headers, body, duration_ms.

        Raises:
            AppError: STEP_CONFIG_ERROR if url, method, or timeout is invalid.
            AppError: SSRF_BLOCKED if target or redirect URL violates SSRF rules.
            AppError: HTTP_STEP_ERROR on non-2xx or connection failure.
            AppError: HTTP_STEP_TIMEOUT on request timeout.
        """
        url_template = config.get("url")
        if not url_template:
            raise AppError(
                code="STEP_CONFIG_ERROR",
                message="HTTP step requires 'url' in config.",
                status_code=400,
            )

        raw_method = config.get("method", "GET")
        if (
            not isinstance(raw_method, str)
            or raw_method.upper() not in ALLOWED_HTTP_METHODS
        ):
            raise AppError(
                code="STEP_CONFIG_ERROR",
                message=f"Unsupported HTTP method '{raw_method}'.",
                status_code=400,
            )
        method = raw_method.upper()

        timeout_seconds = config.get("timeout_seconds", HTTP_STEP_TIMEOUT)
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or math.isnan(timeout_seconds)
            or math.isinf(timeout_seconds)
            or timeout_seconds <= 0
            or timeout_seconds > MAX_HTTP_STEP_TIMEOUT
        ):
            raise AppError(
                code="STEP_CONFIG_ERROR",
                message=(
                    f"timeout_seconds must be between 0 and "
                    f"{MAX_HTTP_STEP_TIMEOUT}."
                ),
                status_code=400,
            )

        follow_redirects = bool(config.get("follow_redirects", False))

        # Evaluate Jinja2 templates
        url = evaluate_expression(url_template, context)
        headers = _render_headers(config.get("headers", {}), context)
        body = _render_body(config.get("body"), context)

        # Enforce strict SSRF guard on initial target URL
        await validate_outbound_url(url)

        safe_log_url = _strip_url_query(url)
        logger.info(
            "http_step_execute",
            method=method,
            url=safe_log_url[:200],
        )

        max_bytes = MAX_RESPONSE_BODY_SIZE
        start = time.monotonic()

        current_url = url
        current_method = method
        current_headers = dict(headers)
        current_content: bytes | None = body.encode("utf-8") if body else None

        status_code: int = 0
        response_headers: dict[str, str] = {}
        response_body: str = ""

        try:
            async with httpx.AsyncClient(
                timeout=timeout_seconds,
                follow_redirects=False,
            ) as client:
                for redirect_count in range(MAX_REDIRECTS + 1):
                    remaining_timeout = timeout_seconds - (time.monotonic() - start)
                    if remaining_timeout <= 0:
                        raise httpx.TimeoutException(
                            "Cumulative timeout exhausted across redirects"
                        )
                    async with client.stream(
                        method=current_method,
                        url=current_url,
                        headers=current_headers,
                        content=current_content,
                        timeout=remaining_timeout,
                    ) as response:
                        status_code = response.status_code
                        response_headers = dict(response.headers)

                        if (
                            follow_redirects
                            and status_code in REDIRECT_STATUS_CODES
                            and "location" in response.headers
                        ):
                            if redirect_count >= MAX_REDIRECTS:
                                raise AppError(
                                    code="HTTP_STEP_ERROR",
                                    message=(
                                        f"HTTP {method} {safe_log_url} exceeded "
                                        f"maximum redirects ({MAX_REDIRECTS})."
                                    ),
                                    status_code=502,
                                )

                            location = response.headers["location"]
                            next_url = urljoin(current_url, location)
                            await validate_outbound_url(next_url)

                            if not _same_origin(current_url, next_url):
                                current_headers = _strip_sensitive_headers(
                                    current_headers
                                )

                            if status_code == 303 or (
                                status_code in (301, 302)
                                and current_method == "POST"
                            ):
                                current_method = "GET"
                                current_content = None
                                current_headers = {
                                    k: v
                                    for k, v in current_headers.items()
                                    if k.lower()
                                    not in ("content-length", "content-type")
                                }

                            current_url = next_url
                            continue

                        response_body, _ = await _read_bounded_body(
                            response, max_bytes
                        )
                        break
        except AppError:
            raise
        except httpx.TimeoutException as exc:
            safe_error_url = _strip_url_query(current_url)
            raise AppError(
                code="HTTP_STEP_TIMEOUT",
                message=(
                    f"HTTP {method} {safe_error_url} timed out after "
                    f"{timeout_seconds}s."
                ),
                status_code=504,
            ) from exc
        except httpx.HTTPError as exc:
            safe_error_url = _strip_url_query(current_url)
            raise AppError(
                code="HTTP_STEP_ERROR",
                message=(
                    f"HTTP {method} {safe_error_url} failed "
                    f"({type(exc).__name__})."
                ),
                status_code=502,
            ) from exc

        duration_ms = int((time.monotonic() - start) * 1000)

        # Only 2xx responses complete the step successfully.
        if not 200 <= status_code < 300:
            safe_error_url = _strip_url_query(current_url)
            raise AppError(
                code="HTTP_STEP_ERROR",
                message=(
                    f"HTTP {method} {safe_error_url} returned {status_code}: "
                    f"{response_body[:200]}"
                ),
                status_code=502,
                details=[
                    {
                        "status_code": status_code,
                        "body": response_body[:500],
                    }
                ],
            )

        return {
            "status_code": status_code,
            "headers": response_headers,
            "body": response_body,
            "duration_ms": duration_ms,
        }


def _render_headers(headers: dict[str, str], context: dict[str, Any]) -> dict[str, str]:
    """Evaluate Jinja2 templates in header values.

    Args:
        headers: Header name-value pairs (values may be templates).
        context: Execution context for template evaluation.

    Returns:
        Dict with evaluated header values.
    """
    if not headers:
        return {}
    return {key: evaluate_expression(value, context) for key, value in headers.items()}


def _render_body(body: str | None, context: dict[str, Any]) -> str | None:
    """Evaluate Jinja2 template in request body.

    Args:
        body: Request body string (may be a Jinja2 template).
        context: Execution context for template evaluation.

    Returns:
        Evaluated body string, or None if no body.
    """
    if not body:
        return None
    return evaluate_expression(body, context)

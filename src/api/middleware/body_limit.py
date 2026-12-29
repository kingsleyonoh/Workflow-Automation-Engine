"""Pure ASGI middleware enforcing MAX_PAYLOAD_SIZE across all endpoints.

Validates Content-Length headers safely (rejecting malformed or negative
values with 400 and oversized values with 413) and bounds streaming
chunked request bodies so no route can buffer unbounded payloads into RAM.
"""

from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config import settings
from src.lib.utils import create_error_response


class _PayloadTooLargeError(Exception):
    """Raised when streamed request body bytes exceed settings.max_payload_size."""


class BodySizeLimitMiddleware:
    """ASGI middleware enforcing settings.max_payload_size on HTTP requests."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        max_bytes = settings.max_payload_size

        # Fast-path Content-Length validation across ALL Content-Length headers
        parsed_lengths: set[int] = set()
        for header_name, header_val in scope.get("headers", ()):
            if header_name.lower() != b"content-length":
                continue
            try:
                raw = header_val.decode("ascii").strip(" \t")
            except UnicodeDecodeError:
                response = JSONResponse(
                    status_code=400,
                    content=create_error_response(
                        code="INVALID_CONTENT_LENGTH",
                        message="Invalid Content-Length header.",
                    ),
                )
                await response(scope, receive, send)
                return

            if not raw or not (raw.isascii() and raw.isdigit()):
                response = JSONResponse(
                    status_code=400,
                    content=create_error_response(
                        code="INVALID_CONTENT_LENGTH",
                        message="Invalid Content-Length header.",
                    ),
                )
                await response(scope, receive, send)
                return

            parsed_lengths.add(int(raw))

        if len(parsed_lengths) > 1:
            response = JSONResponse(
                status_code=400,
                content=create_error_response(
                    code="INVALID_CONTENT_LENGTH",
                    message="Conflicting Content-Length headers.",
                ),
            )
            await response(scope, receive, send)
            return

        if parsed_lengths:
            content_length = next(iter(parsed_lengths))
            if content_length > max_bytes:
                response = JSONResponse(
                    status_code=413,
                    content=create_error_response(
                        code="PAYLOAD_TOO_LARGE",
                        message="Request payload exceeds maximum allowed size.",
                    ),
                )
                await response(scope, receive, send)
                return

        bytes_received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal bytes_received
            message = await receive()
            if message.get("type") == "http.request":
                body: bytes = message.get("body", b"")
                bytes_received += len(body)
                if bytes_received > max_bytes:
                    raise _PayloadTooLargeError()
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _PayloadTooLargeError:
            if not response_started:
                response = JSONResponse(
                    status_code=413,
                    content=create_error_response(
                        code="PAYLOAD_TOO_LARGE",
                        message="Request payload exceeds maximum allowed size.",
                    ),
                )
                await response(scope, receive, send)
            return
        except Exception as exc:
            # Handle wrapped exceptions if downstream caught/re-raised or Starlette
            # wrapped _PayloadTooLargeError inside an ExceptionGroup
            if _contains_payload_too_large(exc) and not response_started:
                response = JSONResponse(
                    status_code=413,
                    content=create_error_response(
                        code="PAYLOAD_TOO_LARGE",
                        message="Request payload exceeds maximum allowed size.",
                    ),
                )
                await response(scope, receive, send)
                return
            raise


def _contains_payload_too_large(
    exc: BaseException,
    seen: set[int] | None = None,
) -> bool:
    """Check whether an exception or ExceptionGroup contains _PayloadTooLargeError."""
    if seen is None:
        seen = set()
    exc_id = id(exc)
    if exc_id in seen:
        return False
    seen.add(exc_id)

    if isinstance(exc, _PayloadTooLargeError):
        return True
    sub: Any = getattr(exc, "exceptions", None)
    if sub:
        return any(_contains_payload_too_large(item, seen) for item in sub)
    cause = exc.__cause__ or exc.__context__
    if cause is not None and cause is not exc:
        return _contains_payload_too_large(cause, seen)
    return False

"""Webhook trigger service for inbound webhook processing.

Validates HMAC-SHA256 signatures, logs deliveries in webhook_deliveries
table, and triggers new workflow executions from webhook payloads.
"""

import hashlib
import hmac
import re
import time
import uuid
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models import WebhookDelivery, Workflow
from src.db.tenant_scope import bind_tenant
from src.lib.logger import get_logger
from src.lib.utils import AppError

logger = get_logger(__name__)


async def lookup_workflow_by_path(
    session: AsyncSession,
    webhook_path: str,
) -> Workflow:
    """Look up a workflow by its webhook_path.

    Args:
        session: Async SQLAlchemy session.
        webhook_path: The unique webhook path slug.

    Returns:
        The matching Workflow instance.

    Raises:
        AppError: NOT_FOUND (404) if no workflow matches.
    """
    if settings.tenant_rls_enabled:
        tenant_id = await session.scalar(
            text("SELECT workflow_directory.by_path(:path)"), {"path": webhook_path}
        )
        if tenant_id is None:
            raise AppError(
                code="NOT_FOUND", message="Webhook path not found.", status_code=404
            )
        await bind_tenant(session, tenant_id)
    stmt = select(Workflow).where(Workflow.webhook_path == webhook_path)
    result = await session.execute(stmt)
    workflow = result.scalar_one_or_none()

    if workflow is None:
        raise AppError(
            code="NOT_FOUND",
            message="Webhook path not found.",
            status_code=404,
        )

    return workflow


def validate_hmac_signature(
    secret: str,
    body: bytes,
    signature_header: str | None,
    timestamp_header: str | None = None,
    *,
    require_timestamp: bool | None = None,
    tolerance_seconds: int | None = None,
) -> None:
    """Validate HMAC-SHA256 signature from X-Hub-Signature-256 header.

    Supports both legacy body-only signatures (``sha256=HMAC(secret, body)``)
    and replay-protected timestamped signatures when ``X-Webhook-Timestamp``
    is provided (``sha256=HMAC(secret, f"{ts}." + body)``).

    Args:
        secret: The webhook secret for HMAC computation.
        body: The raw request body bytes.
        signature_header: The X-Hub-Signature-256 header value.
        timestamp_header: Optional X-Webhook-Timestamp Unix epoch header.
        require_timestamp: Override settings.require_webhook_timestamp.
        tolerance_seconds: Override settings.webhook_timestamp_tolerance_seconds.

    Raises:
        AppError: INVALID_SIGNATURE (401) if signature or timestamp is missing,
                  stale, or invalid.
    """
    if not signature_header:
        raise AppError(
            code="INVALID_SIGNATURE",
            message="Missing X-Hub-Signature-256 header.",
            status_code=401,
        )

    must_require_ts = (
        settings.require_webhook_timestamp
        if require_timestamp is None
        else require_timestamp
    )
    max_skew = (
        settings.webhook_timestamp_tolerance_seconds
        if tolerance_seconds is None
        else tolerance_seconds
    )

    if must_require_ts and not timestamp_header:
        raise AppError(
            code="INVALID_SIGNATURE",
            message="Missing X-Webhook-Timestamp header.",
            status_code=401,
        )

    signed_payload = body
    if timestamp_header is not None:
        raw_ts = timestamp_header.strip()
        if not re.fullmatch(r"[0-9]+", raw_ts):
            raise AppError(
                code="INVALID_SIGNATURE",
                message="Invalid X-Webhook-Timestamp header.",
                status_code=401,
            )
        ts = int(raw_ts)

        now = int(time.time())
        if abs(now - ts) > max_skew:
            raise AppError(
                code="INVALID_SIGNATURE",
                message="Webhook timestamp outside allowed tolerance window.",
                status_code=401,
            )
        signed_payload = f"{ts}.".encode() + body

    expected = hmac.new(
        secret.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()
    expected_sig = f"sha256={expected}"

    if not hmac.compare_digest(signature_header, expected_sig):
        raise AppError(
            code="INVALID_SIGNATURE",
            message="Invalid webhook signature.",
            status_code=401,
        )


async def log_webhook_delivery(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    workflow_id: uuid.UUID,
    method: str,
    headers: dict[str, Any],
    payload: dict[str, Any],
    source_ip: str | None,
    status: str,
    execution_id: uuid.UUID | None = None,
    rejection_reason: str | None = None,
) -> WebhookDelivery:
    """Log a webhook delivery in the webhook_deliveries table.

    Args:
        session: Async SQLAlchemy session.
        tenant_id: Tenant UUID from the matched workflow.
        workflow_id: Matched workflow UUID.
        method: HTTP method of the request.
        headers: Request headers as dict.
        payload: Request payload as dict.
        source_ip: Client IP address.
        status: Delivery status (received/accepted/rejected/error).
        execution_id: UUID of the execution created, if any.
        rejection_reason: Reason for rejection, if applicable.

    Returns:
        The created WebhookDelivery instance.
    """
    delivery = WebhookDelivery(
        tenant_id=tenant_id,
        workflow_id=workflow_id,
        execution_id=execution_id,
        method=method,
        headers=headers,
        payload=payload,
        source_ip=source_ip,
        status=status,
        rejection_reason=rejection_reason,
    )
    session.add(delivery)
    await session.flush()

    logger.info(
        "webhook_delivery_logged",
        delivery_id=str(delivery.id),
        workflow_id=str(workflow_id),
        status=status,
    )

    return delivery

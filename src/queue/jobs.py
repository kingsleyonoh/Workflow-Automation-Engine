"""Background cleanup and pruning jobs for arq cron scheduler.

Provides three periodic jobs:
- cleanup_stale_executions: hourly, marks stuck 'running' executions as 'failed'
- prune_execution_logs: daily at 2am, deletes logs older than 30 days
- prune_webhook_deliveries: daily at 3am, deletes deliveries older than 7 days
"""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models import Execution, ExecutionLog, StepExecution, WebhookDelivery
from src.db.tenant_scope import bind_tenant, directory_ids
from src.lib.logger import get_logger
from src.lib.utils import utc_now

logger = get_logger(__name__)

STALE_THRESHOLD = timedelta(hours=1)
LOG_RETENTION = timedelta(days=30)
WEBHOOK_RETENTION = timedelta(days=7)
STALE_ERROR_MSG = "Execution timed out (stale)"
STALE_STEP_ERROR_MSG = "Parent execution timed out (stale)"


async def _run_scoped(
    ctx: dict[str, Any], operation: Callable[[AsyncSession], Awaitable[int]]
) -> int:
    factory = ctx["db_session_factory"]
    if not settings.tenant_rls_enabled:
        async with factory() as session:
            return await operation(session)
    async with factory() as session:
        tenants = await directory_ids(session)
    total = 0
    for tenant_id in tenants:
        async with factory() as session:
            await bind_tenant(session, tenant_id)
            total += await operation(session)
    return total


async def cleanup_stale_executions(ctx: dict[str, Any]) -> int:
    """Mark executions stuck in 'running' for >1h as 'failed'.

    Also marks their pending/running steps as 'failed'.
    Uses a fresh session per tenant when isolation is enabled.

    Args:
        ctx: arq worker context with db_session_factory.

    Returns:
        Number of stale executions cleaned up.
    """
    return await _run_scoped(ctx, _cleanup_stale_executions)


async def _cleanup_stale_executions(session: AsyncSession) -> int:
    cutoff = utc_now() - STALE_THRESHOLD
    now = utc_now()

    # Select only IDs to avoid loading large JSONB context/trigger_data rows into memory
    stmt = select(Execution.id).where(
        Execution.status == "running",
        Execution.started_at < cutoff,
    )
    result = await session.execute(stmt)
    stale_ids = list(result.scalars().all())

    if not stale_ids:
        logger.info("stale_cleanup_complete", count=0)
        return 0

    # Mark stale executions as failed
    await session.execute(
        update(Execution)
        .where(Execution.id.in_(stale_ids))
        .values(
            status="failed",
            error=STALE_ERROR_MSG,
            completed_at=now,
        )
    )

    # Mark pending/running steps of stale executions as failed
    await session.execute(
        update(StepExecution)
        .where(
            StepExecution.execution_id.in_(stale_ids),
            StepExecution.status.in_(["pending", "running", "queued"]),
        )
        .values(
            status="failed",
            error=STALE_STEP_ERROR_MSG,
            completed_at=now,
        )
    )

    await session.commit()

    logger.info("stale_cleanup_complete", count=len(stale_ids))
    return len(stale_ids)


async def prune_execution_logs(ctx: dict[str, Any]) -> int:
    """Delete execution logs older than 30 days.

    Processes each tenant separately when isolation is enabled.

    Args:
        ctx: arq worker context with db_session_factory.

    Returns:
        Number of deleted log rows.
    """
    return await _run_scoped(ctx, _prune_execution_logs)


async def _prune_execution_logs(session: AsyncSession) -> int:
    cutoff = utc_now() - LOG_RETENTION

    stmt = delete(ExecutionLog).where(ExecutionLog.created_at < cutoff)
    result = await session.execute(stmt)
    deleted = result.rowcount
    await session.commit()

    logger.info("log_pruning_complete", deleted_count=deleted)
    return deleted


async def prune_webhook_deliveries(ctx: dict[str, Any]) -> int:
    """Delete webhook deliveries older than 7 days.

    Processes each tenant separately when isolation is enabled.

    Args:
        ctx: arq worker context with db_session_factory.

    Returns:
        Number of deleted delivery rows.
    """
    return await _run_scoped(ctx, _prune_webhook_deliveries)


async def _prune_webhook_deliveries(session: AsyncSession) -> int:
    cutoff = utc_now() - WEBHOOK_RETENTION

    stmt = delete(WebhookDelivery).where(WebhookDelivery.created_at < cutoff)
    result = await session.execute(stmt)
    deleted = result.rowcount
    await session.commit()

    logger.info("webhook_pruning_complete", deleted_count=deleted)
    return deleted

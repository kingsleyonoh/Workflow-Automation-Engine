"""Cron scheduler service for scheduled workflow execution.

On app startup, loads all active cron workflows across all tenants,
parses their cron expressions, and schedules them with APScheduler.
On workflow update/delete, dynamically updates the scheduler.
"""

import asyncio
import contextlib
import time
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import and_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models import Workflow
from src.db.tenant_scope import bind_tenant, verify_runtime
from src.lib.logger import get_logger

logger = get_logger(__name__)

# Module-level scheduler instance
_scheduler: AsyncIOScheduler | None = None


async def reserve_cron_slot(session: AsyncSession) -> None:
    """Serialize new activations until commit, across API processes."""
    if not settings.tenant_rls_enabled:
        return
    # Separate statements give the count a fresh READ COMMITTED snapshot
    # after waiting for a concurrent activator to finish.
    await session.execute(text("SELECT pg_advisory_xact_lock(721083, 1)"))
    count = await session.scalar(
        text("SELECT count(*) FROM workflow_directory.cron_slots(:capacity)"),
        {"capacity": settings.max_cron_workflows},
    )
    if count >= settings.max_cron_workflows:
        from src.lib.utils import AppError

        raise AppError(
            code="CRON_CAPACITY",
            message="Scheduled workflow capacity reached. No changes were saved.",
            status_code=409,
        )


async def has_cron_slot(session: AsyncSession, workflow: Workflow) -> bool:
    """Use the startup ordering to distinguish reserved slots from overflow.

    An active definition without an expression holds a database slot even
    though it has no scheduler entry. Count its tenant's global slots and
    check the same tenant-local prefix as startup in one database snapshot.
    """
    if not settings.tenant_rls_enabled:
        return True
    return bool(
        await session.scalar(
            text("""
            SELECT EXISTS (
                SELECT 1 FROM (
                    SELECT id FROM public.workflows
                    WHERE tenant_id = :tenant AND is_active AND trigger_type = 'cron'
                    ORDER BY created_at, id
                    LIMIT (
                        SELECT count(*)
                        FROM workflow_directory.cron_slots(:capacity) AS slots(owner_id)
                        WHERE owner_id = :tenant
                    )
                ) AS admitted WHERE admitted.id = :workflow
            )
        """),
            {
                "tenant": workflow.tenant_id,
                "workflow": workflow.id,
                "capacity": settings.max_cron_workflows,
            },
        )
    )


async def load_cron_workflows(
    session: AsyncSession,
    limit: int | None = None,
) -> list[Workflow]:
    """Load all active cron-triggered workflows from the database.

    Args:
        session: Async SQLAlchemy session.

    Returns:
        List of active cron Workflow instances, limited by
        MAX_CRON_WORKFLOWS setting.
    """
    stmt = (
        select(Workflow)
        .where(
            and_(
                Workflow.trigger_type == "cron",
                Workflow.is_active.is_(True),
            )
        )
        .limit(settings.max_cron_workflows if limit is None else limit)
    )
    if limit is not None:
        stmt = stmt.order_by(Workflow.created_at, Workflow.id)
    result = await session.execute(stmt)
    workflows = list(result.scalars().all())

    logger.info(
        "cron_workflows_loaded",
        count=len(workflows),
        max_allowed=settings.max_cron_workflows,
    )

    return workflows


def parse_cron_expression(expression: str) -> dict[str, str]:
    """Parse a standard 5-field cron expression into components.

    Args:
        expression: Standard cron expression (minute hour day month day_of_week).

    Returns:
        Dict with keys: minute, hour, day, month, day_of_week.

    Raises:
        ValueError: If the expression is not a valid 5-field cron expression.
    """
    parts = expression.strip().split()
    if len(parts) != 5:
        raise ValueError(
            f"Invalid cron expression: {expression!r}. "
            "Expected 5 fields: minute hour day month day_of_week"
        )

    # Validate by attempting to create a CronTrigger
    try:
        CronTrigger(
            minute=parts[0],
            hour=parts[1],
            day=parts[2],
            month=parts[3],
            day_of_week=parts[4],
        )
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid cron expression: {expression!r}. {exc}") from exc

    return {
        "minute": parts[0],
        "hour": parts[1],
        "day": parts[2],
        "month": parts[3],
        "day_of_week": parts[4],
    }


def build_trigger_data() -> dict[str, Any]:
    """Build the trigger_data payload for a cron-triggered execution.

    Returns:
        Dict with triggered_by and scheduled_time fields.
    """
    return {
        "triggered_by": "cron",
        "scheduled_time": datetime.now(UTC).isoformat(),
    }


_CRON_LOCK_TTL_SECONDS = 55

_RELEASE_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

_RENEW_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""


def _compute_cron_lock_ttl(workflow: Workflow) -> int:
    """Compute a Redis lock TTL covering the workflow's effective timeout."""
    from src.engine.orchestrator import _compute_effective_timeout
    from src.engine.parser import parse_workflow_definition

    try:
        parsed = parse_workflow_definition(
            {
                "name": workflow.name,
                "trigger_type": workflow.trigger_type,
                "steps": workflow.steps,
            }
        )
        effective_timeout = _compute_effective_timeout(parsed)
    except Exception:
        effective_timeout = float(settings.execution_timeout_seconds)

    return max(60, int(effective_timeout) + 30)


async def _acquire_cron_lock(
    workflow_id: str,
    *,
    ttl_seconds: int | None = None,
    lock_key: str | None = None,
) -> tuple[str | None, str | None]:
    """Acquire a best-effort Redis distributed lock for a cron tick.

    Returns ``(lock_key, token)`` when acquired, ``(None, None)`` when Redis
    is unreachable (fail-open so local crons still execute), or raises
    ``_CronLockBusyError`` if another replica already owns the tick.
    """
    import secrets

    resolved_key = lock_key or f"cron:lock:{workflow_id}"
    resolved_ttl = (
        ttl_seconds
        if ttl_seconds is not None
        else max(60, int(settings.execution_timeout_seconds) + 30)
    )
    token = secrets.token_hex(12)
    try:
        from src.db.redis import get_redis

        redis = get_redis()
        acquired = await redis.set(
            resolved_key,
            token,
            nx=True,
            ex=resolved_ttl,
        )
        if not acquired:
            raise _CronLockBusyError(workflow_id)
        return resolved_key, token
    except _CronLockBusyError:
        raise
    except Exception:
        logger.debug("cron_lock_redis_unavailable", workflow_id=workflow_id)
        return None, None


async def _renew_cron_lock(
    lock_key: str | None,
    token: str | None,
    ttl_seconds: int,
) -> bool:
    """Extend a held Redis cron lock only if the token still matches."""
    if not lock_key or not token:
        return False
    try:
        from src.db.redis import get_redis

        redis = get_redis()
        renewed = await redis.eval(
            _RENEW_LOCK_LUA,
            1,
            lock_key,
            token,
            str(ttl_seconds),
        )  # type: ignore[misc]
        return bool(renewed)
    except Exception:
        logger.debug("cron_lock_renew_skipped", lock_key=lock_key)
        return False


async def _cron_lock_heartbeat(
    lock_key: str,
    token: str,
    ttl_seconds: int,
    interval_seconds: float | None = None,
) -> None:
    """Periodically renew a synchronous cron lock while execution is active."""
    interval = (
        interval_seconds
        if interval_seconds is not None
        else max(15.0, ttl_seconds / 3.0)
    )
    while True:
        await asyncio.sleep(interval)
        renewed = await _renew_cron_lock(lock_key, token, ttl_seconds)
        if not renewed:
            return


async def _release_cron_lock(lock_key: str | None, token: str | None) -> None:
    """Release a previously acquired Redis cron lock."""
    if not lock_key or not token:
        return
    try:
        from src.db.redis import get_redis

        redis = get_redis()
        await redis.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)  # type: ignore[misc]
    except Exception:
        logger.debug("cron_lock_release_skipped", lock_key=lock_key)


class _CronLockBusyError(Exception):
    """Internal signal that another instance is already running this cron tick."""


async def _execute_cron_workflow(workflow_id: str, tenant_id: str) -> None:
    """Execute a cron-triggered workflow.

    Called by APScheduler on each cron tick. Uses a distributed Redis lock
    to prevent overlapping or multi-replica duplicate runs, then delegates
    to the orchestrator (or arq worker when async_execution_enabled is True).

    Args:
        workflow_id: UUID string of the workflow to execute.
        tenant_id: UUID string of the tenant owning the workflow.
    """
    import uuid

    from src.db.postgres import async_session_factory
    from src.engine.orchestrator import start_execution

    trigger_data = build_trigger_data()

    if settings.async_execution_enabled:
        tick_bucket = int(time.time()) // 60
        bucket_key = f"cron:lock:{workflow_id}:{tick_bucket}"
        try:
            lock_key, lock_token = await _acquire_cron_lock(
                workflow_id,
                ttl_seconds=_CRON_LOCK_TTL_SECONDS,
                lock_key=bucket_key,
            )
        except _CronLockBusyError:
            logger.info("cron_execution_skipped_lock_busy", workflow_id=workflow_id)
            return

        try:
            from src.queue.tasks import dispatch_workflow

            await dispatch_workflow(
                workflow_id=workflow_id,
                tenant_id=tenant_id,
                trigger_data=trigger_data,
            )
            logger.info(
                "cron_execution_dispatched",
                workflow_id=workflow_id,
                tenant_id=tenant_id,
            )
            # Intentionally keep the tick-bucket lock until its TTL expires so
            # another replica ticking later in the same minute does not enqueue
            # a duplicate job.
            return
        except Exception:
            logger.error(
                "cron_execution_error",
                workflow_id=workflow_id,
                tenant_id=tenant_id,
                exc_info=True,
            )
            await _release_cron_lock(lock_key, lock_token)
            return

    initial_ttl = max(60, int(settings.execution_timeout_seconds) + 30)
    try:
        lock_key, lock_token = await _acquire_cron_lock(
            workflow_id,
            ttl_seconds=initial_ttl,
        )
    except _CronLockBusyError:
        logger.info("cron_execution_skipped_lock_busy", workflow_id=workflow_id)
        return

    heartbeat_task: asyncio.Task[None] | None = None
    try:
        async with async_session_factory() as session:
            await bind_tenant(session, uuid.UUID(tenant_id))
            stmt = select(Workflow).where(
                Workflow.id == uuid.UUID(workflow_id),
                Workflow.tenant_id == uuid.UUID(tenant_id),
            )
            result = await session.execute(stmt)
            workflow = result.scalar_one_or_none()

            if workflow is None or not workflow.has_active_schedule:
                logger.warning(
                    "cron_schedule_no_longer_active",
                    workflow_id=workflow_id,
                )
                return

            lock_ttl = _compute_cron_lock_ttl(workflow)
            if lock_key and lock_token:
                if lock_ttl > initial_ttl:
                    await _renew_cron_lock(lock_key, lock_token, lock_ttl)
                heartbeat_task = asyncio.create_task(
                    _cron_lock_heartbeat(lock_key, lock_token, lock_ttl)
                )

            await start_execution(
                session=session,
                workflow=workflow,
                trigger_data=trigger_data,
                tenant_id=uuid.UUID(tenant_id),
            )
            await session.commit()

        logger.info(
            "cron_execution_triggered",
            workflow_id=workflow_id,
            tenant_id=tenant_id,
        )

    except Exception:
        logger.error(
            "cron_execution_error",
            workflow_id=workflow_id,
            tenant_id=tenant_id,
            exc_info=True,
        )
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
        await _release_cron_lock(lock_key, lock_token)


def get_scheduler() -> AsyncIOScheduler | None:
    """Get the module-level scheduler instance.

    Returns:
        The scheduler, or None if not started.
    """
    return _scheduler


async def start_scheduler() -> AsyncIOScheduler:
    """Start the cron scheduler and load all cron workflows.

    Loads active cron workflows from the database, schedules each
    one with APScheduler, and starts the scheduler.

    Returns:
        The started AsyncIOScheduler instance.
    """
    global _scheduler

    from src.db.postgres import async_session_factory

    scheduler = AsyncIOScheduler(timezone=settings.cron_timezone)

    if settings.tenant_rls_enabled:
        async with async_session_factory() as session:
            await verify_runtime(session)
            capacity = settings.max_cron_workflows
            slots = list(
                await session.scalars(
                    text("SELECT * FROM workflow_directory.cron_slots(:limit)"),
                    {"limit": capacity + 1},
                )
            )
        # Pre-existing excess must not prevent API startup or disable all jobs.
        if len(slots) > capacity:
            logger.error("cron_capacity_exceeded", capacity=capacity)
        workflows: list[Workflow] = []
        for tenant_id, limit in Counter(slots[:capacity]).items():
            async with async_session_factory() as session:
                await bind_tenant(session, tenant_id)
                workflows.extend(await load_cron_workflows(session, limit))
    else:
        async with async_session_factory() as session:
            workflows = await load_cron_workflows(session)

    for wf in workflows:
        cron_expr = (wf.trigger_config or {}).get("cron_expression", "")
        if not cron_expr:
            logger.warning(
                "cron_workflow_missing_expression",
                workflow_id=str(wf.id),
            )
            continue

        try:
            fields = parse_cron_expression(cron_expr)
            trigger = CronTrigger(**fields, timezone=settings.cron_timezone)
            scheduler.add_job(
                _execute_cron_workflow,
                trigger=trigger,
                args=[str(wf.id), str(wf.tenant_id)],
                id=f"cron_{wf.id}",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            logger.info(
                "cron_job_scheduled",
                workflow_id=str(wf.id),
                expression=cron_expr,
            )
        except ValueError:
            logger.warning(
                "cron_invalid_expression",
                workflow_id=str(wf.id),
                expression=cron_expr,
            )

    scheduler.start()
    _scheduler = scheduler

    logger.info(
        "cron_scheduler_started",
        jobs_count=len(scheduler.get_jobs()),
    )

    return scheduler


async def stop_scheduler() -> None:
    """Stop the cron scheduler if it is running."""
    global _scheduler

    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        logger.info("cron_scheduler_stopped")
        _scheduler = None


async def add_cron_job(workflow: Workflow, *, slot_reserved: bool = False) -> None:
    """Add or update a cron job for a workflow.

    Called when a cron workflow is created or updated.

    Args:
        workflow: The cron Workflow instance.
        slot_reserved: The definition was admitted or owns an existing slot.
    """
    if _scheduler is None:
        return

    cron_expr = (workflow.trigger_config or {}).get("cron_expression", "")
    if not cron_expr:
        await remove_cron_job(str(workflow.id))
        return

    # Retiring entries can still be in memory. Capacity belongs to the DB.
    if settings.tenant_rls_enabled and not slot_reserved:
        logger.error("cron_capacity_exceeded", capacity=settings.max_cron_workflows)
        return

    try:
        fields = parse_cron_expression(cron_expr)
        trigger = CronTrigger(**fields, timezone=settings.cron_timezone)
        _scheduler.add_job(
            _execute_cron_workflow,
            trigger=trigger,
            args=[str(workflow.id), str(workflow.tenant_id)],
            id=f"cron_{workflow.id}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info(
            "cron_job_added",
            workflow_id=str(workflow.id),
            expression=cron_expr,
        )
    except ValueError:
        logger.warning(
            "cron_add_invalid_expression",
            workflow_id=str(workflow.id),
            expression=cron_expr,
        )


async def remove_cron_job(workflow_id: str) -> None:
    """Remove a cron job for a workflow.

    Called when a cron workflow is deleted or deactivated.

    Args:
        workflow_id: UUID string of the workflow.
    """
    if _scheduler is None:
        return

    job_id = f"cron_{workflow_id}"
    job = _scheduler.get_job(job_id)
    if job:
        _scheduler.remove_job(job_id)
        logger.info("cron_job_removed", workflow_id=workflow_id)

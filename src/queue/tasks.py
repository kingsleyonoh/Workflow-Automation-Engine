"""Step and workflow execution task definitions for arq worker.

Defines the execute_step and execute_workflow arq tasks that look up
persisted records with strict tenant scoping, dispatch to the correct
executor, record execution logs, publish SSE events, and handle
success/failure. Also provides dispatch_step and dispatch_execution for
enqueuing jobs onto the shared arq Redis pool.
"""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings

from src.config import settings
from src.db.tenant_scope import bind_tenant
from src.engine.models import StepType
from src.lib.logger import get_logger
from src.lib.utils import AppError
from src.steps.base import BaseStepExecutor
from src.steps.condition import ConditionExecutor
from src.steps.delay import DelayExecutor
from src.steps.http import HttpExecutor
from src.steps.sub_workflow import SubWorkflowExecutor
from src.steps.transform import TransformExecutor

logger = get_logger(__name__)

STEP_REGISTRY: dict[StepType, type[BaseStepExecutor]] = {
    StepType.HTTP: HttpExecutor,
    StepType.TRANSFORM: TransformExecutor,
    StepType.CONDITION: ConditionExecutor,
    StepType.DELAY: DelayExecutor,
    StepType.SUB_WORKFLOW: SubWorkflowExecutor,
}


def _parse_redis_url(url: str) -> RedisSettings:
    """Parse a Redis URL into arq RedisSettings.

    Args:
        url: Redis connection URL (redis://host:port/db).

    Returns:
        arq RedisSettings instance.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return RedisSettings(
        host=parsed.hostname or "localhost",
        port=parsed.port or 6379,
        database=int(parsed.path.lstrip("/") or 0),
        password=parsed.password,
    )


def _resolve_step_config(
    workflow_steps: list[dict[str, Any]] | None,
    step_id: str,
    fallback_input: dict[str, Any] | None,
) -> dict[str, Any]:
    """Resolve step config from workflow definition, falling back to input_data."""
    if workflow_steps:
        for step in workflow_steps:
            if isinstance(step, dict) and step.get("id") == step_id:
                cfg = step.get("config")
                if isinstance(cfg, dict):
                    return cfg
    return fallback_input or {}


async def execute_step(
    ctx: dict[str, Any],
    step_execution_id: str,
    execution_id: str,
    tenant_id: str,
) -> dict[str, Any]:
    """Execute a single workflow step as an arq task.

    Looks up the step execution record with strict tenant scoping,
    resolves its workflow step config, runs the matching executor,
    merges output, logs, and publishes SSE updates.

    Args:
        ctx: arq worker context (contains db_session_factory, redis).
        step_execution_id: UUID of the step execution record.
        execution_id: UUID of the parent execution.
        tenant_id: UUID of the tenant.

    Returns:
        Step output dict on success.

    Raises:
        AppError: On step execution failure or missing/mismatched records.
    """
    from sqlalchemy import and_, select

    from src.db.models import Execution, StepExecution, Workflow
    from src.engine.context import get_step_input, merge_step_output
    from src.engine.logging import record_execution_log
    from src.engine.orchestrator import publish_execution_event
    from src.engine.state import transition_step

    session_factory = ctx.get("db_session_factory")
    if session_factory is None:
        raise AppError(
            code="WORKER_ERROR",
            message="Database session factory not available in worker context.",
            status_code=500,
        )

    se_uuid = uuid.UUID(step_execution_id)
    ex_uuid = uuid.UUID(execution_id)
    tenant_uuid = uuid.UUID(tenant_id)

    async with session_factory() as session:
        await bind_tenant(session, tenant_uuid)
        # Look up step execution (strictly tenant- and execution-scoped)
        stmt = select(StepExecution).where(
            and_(
                StepExecution.id == se_uuid,
                StepExecution.execution_id == ex_uuid,
                StepExecution.tenant_id == tenant_uuid,
            )
        )
        result = await session.execute(stmt)
        step_exec = result.scalar_one_or_none()

        if step_exec is None:
            raise AppError(
                code="NOT_FOUND",
                message=f"Step execution {step_execution_id} not found.",
                status_code=404,
            )

        # Look up execution for context (strictly tenant-scoped)
        ex_stmt = select(Execution).where(
            and_(
                Execution.id == ex_uuid,
                Execution.tenant_id == tenant_uuid,
            )
        )
        ex_result = await session.execute(ex_stmt)
        execution = ex_result.scalar_one_or_none()

        if execution is None:
            raise AppError(
                code="NOT_FOUND",
                message=f"Execution {execution_id} not found.",
                status_code=404,
            )

        if execution.status == "cancelled":
            if step_exec.status in ("pending", "queued", "running"):
                await transition_step(session, se_uuid, "skipped")
                await session.commit()
            return {}

        # Load owning workflow so we read the real step definition config
        wf_stmt = select(Workflow).where(
            and_(
                Workflow.id == execution.workflow_id,
                Workflow.tenant_id == tenant_uuid,
            )
        )
        wf_result = await session.execute(wf_stmt)
        workflow = wf_result.scalar_one_or_none()
        step_config = _resolve_step_config(
            workflow.steps if workflow else None,
            step_exec.step_id,
            step_exec.input_data,
        )

        # Transition pending/failed -> queued -> running safely
        if step_exec.status in ("pending", "failed"):
            await transition_step(session, se_uuid, "queued")
        await transition_step(session, se_uuid, "running")
        await publish_execution_event(
            ex_uuid,
            "step_running",
            {"step_id": step_exec.step_id, "status": "running"},
        )

        # Determine executor
        step_type = StepType(step_exec.step_type)
        executor_class = STEP_REGISTRY.get(step_type)

        if executor_class is None:
            error_msg = f"Unsupported step type: {step_exec.step_type}"
            await transition_step(session, se_uuid, "failed", error=error_msg)
            await session.commit()
            raise AppError(
                code="UNSUPPORTED_STEP_TYPE",
                message=error_msg,
                status_code=400,
            )

        # Get context and inject runtime metadata (stripped by Jinja2 evaluator)
        context = execution.context or {}
        step_input = get_step_input(context, step_exec.step_id, step_config)
        step_input["_session"] = session
        step_input["_depth"] = context.get("_depth", 0)
        step_input["_tenant_id"] = str(tenant_uuid)
        executor = executor_class()

        try:
            output = await executor.execute(step_config, step_input)

            # Success: transition and merge output
            await transition_step(session, se_uuid, "completed")
            step_exec.output_data = output
            session.add(step_exec)
            await merge_step_output(session, ex_uuid, step_exec.step_id, output)
            await record_execution_log(
                session=session,
                tenant_id=tenant_uuid,
                execution_id=ex_uuid,
                step_id=step_exec.step_id,
                level="info",
                message=f"Worker completed step '{step_exec.step_id}'.",
            )
            await session.commit()
            await publish_execution_event(
                ex_uuid,
                "step_completed",
                {"step_id": step_exec.step_id, "status": "completed"},
            )

            logger.info(
                "step_completed",
                step_execution_id=step_execution_id,
                step_type=step_exec.step_type,
            )
            return output

        except (AppError, Exception) as exc:
            error_msg = str(exc)
            step_exec.attempt = (step_exec.attempt or 0) + 1
            session.add(step_exec)

            await transition_step(session, se_uuid, "failed", error=error_msg)
            await record_execution_log(
                session=session,
                tenant_id=tenant_uuid,
                execution_id=ex_uuid,
                step_id=step_exec.step_id,
                level="error",
                message=f"Worker step '{step_exec.step_id}' failed: {error_msg}",
            )
            await session.commit()
            await publish_execution_event(
                ex_uuid,
                "step_failed",
                {
                    "step_id": step_exec.step_id,
                    "status": "failed",
                    "error": error_msg,
                },
            )

            logger.warning(
                "step_failed",
                step_execution_id=step_execution_id,
                error=error_msg,
            )
            raise


async def execute_workflow(
    ctx: dict[str, Any],
    workflow_id: str,
    tenant_id: str,
    trigger_data: dict[str, Any],
    replayed_from: str | None = None,
) -> str | None:
    """Execute a full workflow DAG asynchronously inside the arq worker.

    Args:
        ctx: arq worker context containing db_session_factory.
        workflow_id: UUID of the workflow to run.
        tenant_id: UUID of the owning tenant.
        trigger_data: Trigger payload dict.
        replayed_from: Optional UUID of original execution being replayed.

    Returns:
        The created execution UUID, or None for a retired schedule tick.
    """
    from sqlalchemy import and_, select

    from src.db.models import Workflow
    from src.engine.orchestrator import start_execution

    session_factory = ctx.get("db_session_factory")
    if session_factory is None:
        raise AppError(
            code="WORKER_ERROR",
            message="Database session factory not available in worker context.",
            status_code=500,
        )

    wf_uuid = uuid.UUID(workflow_id)
    tenant_uuid = uuid.UUID(tenant_id)
    replay_uuid = uuid.UUID(replayed_from) if replayed_from else None

    async with session_factory() as session:
        await bind_tenant(session, tenant_uuid)
        stmt = select(Workflow).where(
            and_(
                Workflow.id == wf_uuid,
                Workflow.tenant_id == tenant_uuid,
            )
        )
        result = await session.execute(stmt)
        workflow = result.scalar_one_or_none()
        # A queued tick may outlive its schedule. Replays are explicit runs.
        if (
            replayed_from is None
            and trigger_data.get("triggered_by") == "cron"
            and (workflow is None or not workflow.has_active_schedule)
        ):
            logger.info("cron_schedule_no_longer_active", workflow_id=workflow_id)
            return None
        if workflow is None or not workflow.is_active:
            raise AppError(
                code="NOT_FOUND",
                message=f"Active workflow {workflow_id} not found.",
                status_code=404,
            )

        execution = await start_execution(
            session=session,
            workflow=workflow,
            trigger_data=trigger_data,
            tenant_id=tenant_uuid,
            replayed_from=replay_uuid,
        )
        await session.commit()
        return str(execution.id)


_arq_pool: ArqRedis | None = None
_arq_pool_url: str | None = None
_arq_pool_loop: asyncio.AbstractEventLoop | None = None


def _current_running_loop() -> asyncio.AbstractEventLoop | None:
    """Return the active event loop if inside one, otherwise None."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


async def _get_arq_pool() -> ArqRedis:
    """Return a shared arq Redis pool bound to the current event loop and URL."""
    global _arq_pool, _arq_pool_url, _arq_pool_loop
    running_loop = _current_running_loop()
    loop_changed = _arq_pool_loop is not None and (
        _arq_pool_loop.is_closed()
        or (running_loop is not None and _arq_pool_loop is not running_loop)
    )
    if _arq_pool is None or _arq_pool_url != settings.redis_url or loop_changed:
        redis_settings = _parse_redis_url(settings.redis_url)
        _arq_pool = await create_pool(redis_settings)
        _arq_pool_url = settings.redis_url
        _arq_pool_loop = running_loop
    return _arq_pool


async def close_arq_pool() -> None:
    """Close the shared arq Redis pool during shutdown."""
    global _arq_pool, _arq_pool_url, _arq_pool_loop
    if _arq_pool is not None:
        pool = _arq_pool
        loop = _arq_pool_loop
        _arq_pool = None
        _arq_pool_url = None
        _arq_pool_loop = None
        if loop is not None and loop.is_closed():
            return
        try:
            await pool.aclose()
        except RuntimeError:
            pass


async def dispatch_step(
    redis: Any,
    step_execution_id: str,
    execution_id: str,
    tenant_id: str,
    defer_by: int | float | None = None,
) -> None:
    """Enqueue a step execution job to the arq queue using a shared Redis pool.

    Args:
        redis: Redis client instance (unused directly; kept for interface consistency).
        step_execution_id: UUID of the step execution to process.
        execution_id: UUID of the parent execution.
        tenant_id: UUID of the tenant.
        defer_by: Optional delay in seconds before worker executes the job.
    """
    pool = await _get_arq_pool()
    enqueue_kwargs: dict[str, Any] = {}
    if defer_by is not None and defer_by > 0:
        enqueue_kwargs["_defer_by"] = timedelta(seconds=defer_by)
    job = await pool.enqueue_job(
        "execute_step",
        step_execution_id,
        execution_id,
        tenant_id,
        **enqueue_kwargs,
    )
    logger.info(
        "step_dispatched",
        step_execution_id=step_execution_id,
        execution_id=execution_id,
        job_id=job.job_id if job else None,
        defer_by=defer_by,
    )


async def dispatch_workflow(
    workflow_id: str,
    tenant_id: str,
    trigger_data: dict[str, Any],
    replayed_from: str | None = None,
) -> str | None:
    """Enqueue a full workflow execution job on the arq queue."""
    pool = await _get_arq_pool()
    job = await pool.enqueue_job(
        "execute_workflow",
        workflow_id,
        tenant_id,
        trigger_data,
        replayed_from,
    )
    job_id = job.job_id if job else None
    logger.info(
        "workflow_dispatched",
        workflow_id=workflow_id,
        tenant_id=tenant_id,
        job_id=job_id,
    )
    return job_id

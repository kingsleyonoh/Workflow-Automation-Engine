"""Execution orchestrator for workflow runs.

Creates execution and step execution records, walks the DAG in
topological order, manages state transitions, retry backoff,
cancellation checks, structured execution logs, SSE event publishing,
execution timeouts, and context merging.
"""

import asyncio
import json
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models import Execution, StepExecution, Workflow
from src.engine.context import get_step_input, merge_step_output
from src.engine.logging import record_execution_log
from src.engine.models import StepType
from src.engine.parser import parse_workflow_definition
from src.engine.state import transition_execution, transition_step
from src.lib.logger import get_logger
from src.lib.utils import AppError

logger = get_logger(__name__)

MAX_RETRY_BACKOFF_SECONDS = 60


async def publish_execution_event(
    execution_id: uuid.UUID,
    event_type: str,
    data: dict[str, Any] | None = None,
) -> None:
    """Publish a best-effort SSE event to the execution's Redis pub/sub channel.

    Failures are logged and suppressed so a transient Redis outage never
    aborts workflow execution.
    """
    try:
        from src.db.redis import get_redis

        redis = get_redis()
        payload: dict[str, Any] = {
            "type": event_type,
            "execution_id": str(execution_id),
        }
        if data:
            payload.update(data)
        await redis.publish(f"execution:{execution_id}:events", json.dumps(payload))
    except Exception:
        logger.debug(
            "sse_publish_skipped",
            execution_id=str(execution_id),
            event_type=event_type,
        )


def _compute_effective_timeout(parsed: Any) -> float:
    """Compute effective execution timeout without clipping valid long steps.

    Preserves configured per-step HTTP/delay timeouts (e.g. up to 600s for
    long-running Klevar Docs compliance crons) while still bounding total
    execution time.
    """
    max_step_timeout = 0.0
    for step_def in parsed.steps:
        cfg = step_def.config or {}
        if step_def.type == StepType.HTTP:
            raw_t = cfg.get("timeout_seconds")
            if isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool):
                max_step_timeout = max(max_step_timeout, float(raw_t))
        elif step_def.type == StepType.DELAY:
            raw_s = cfg.get("seconds")
            if isinstance(raw_s, (int, float)) and not isinstance(raw_s, bool):
                max_step_timeout = max(max_step_timeout, float(raw_s))

    base = float(settings.execution_timeout_seconds)
    # Give at least a small buffer above the largest explicitly configured step
    return max(base, max_step_timeout + 30.0)


async def start_execution(
    session: AsyncSession,
    workflow: Workflow,
    trigger_data: dict[str, Any],
    tenant_id: uuid.UUID,
    replayed_from: uuid.UUID | None = None,
    depth: int = 0,
    sub_workflow_calls: list[int] | None = None,
) -> Execution:
    """Start a new workflow execution.

    Creates the execution record, step execution records, and
    runs the workflow DAG to completion.

    Args:
        session: Async SQLAlchemy session.
        workflow: The workflow ORM model to execute.
        trigger_data: Trigger payload data.
        tenant_id: The tenant owning this execution.
        replayed_from: Optional UUID of execution being replayed.
        depth: Sub-workflow nesting depth (0 = top-level).
        sub_workflow_calls: Shared mutable single-element counter capping
            total nested sub-workflow invocations per root execution.

    Returns:
        The completed (or failed) Execution instance.
    """
    parsed = parse_workflow_definition(
        {
            "name": workflow.name,
            "trigger_type": workflow.trigger_type,
            "steps": workflow.steps,
        }
    )

    # Create execution record
    execution = Execution(
        tenant_id=tenant_id,
        workflow_id=workflow.id,
        status="pending",
        trigger_data=trigger_data,
        context={"trigger": trigger_data, "steps": {}},
        replayed_from=replayed_from,
    )
    session.add(execution)
    await session.flush()

    # Transition to running
    await transition_execution(session, execution.id, "running")
    await record_execution_log(
        session=session,
        tenant_id=tenant_id,
        execution_id=execution.id,
        level="info",
        message=f"Execution started for workflow '{workflow.name}'.",
        data={"workflow_id": str(workflow.id), "step_count": len(parsed.steps)},
    )
    await publish_execution_event(
        execution.id,
        "execution_running",
        {"status": "running", "workflow_id": str(workflow.id)},
    )

    # Create step execution records
    step_map: dict[str, StepExecution] = {}
    for step_def in parsed.steps:
        retry_config = step_def.retry
        max_attempts = retry_config.max_attempts if retry_config else 3

        step_exec = StepExecution(
            tenant_id=tenant_id,
            execution_id=execution.id,
            step_id=step_def.id,
            step_type=step_def.type.value,
            status="pending",
            max_attempts=max_attempts,
        )
        session.add(step_exec)
        step_map[step_def.id] = step_exec

    await session.flush()

    # Store metadata in execution context for sub_workflow access
    ctx = execution.context or {}
    ctx["_depth"] = depth
    ctx["_tenant_id"] = str(tenant_id)
    execution.context = ctx
    session.add(execution)
    await session.flush()

    call_counter = sub_workflow_calls if sub_workflow_calls is not None else [0]
    effective_timeout = _compute_effective_timeout(parsed)

    # Execute DAG within bounded execution timeout
    try:
        async with asyncio.timeout(effective_timeout):
            await _execute_dag(
                session,
                execution,
                parsed,
                step_map,
                sub_workflow_calls=call_counter,
            )
    except TimeoutError:
        timeout_error = f"Execution timed out after {int(effective_timeout)}s."
        for step_exec in step_map.values():
            await session.refresh(step_exec)
            if step_exec.status == "running":
                await transition_step(
                    session,
                    step_exec.id,
                    "failed",
                    error=timeout_error,
                )
        await session.refresh(execution)
        if execution.status == "running":
            await transition_execution(session, execution.id, "failed")
            execution.error = timeout_error
            session.add(execution)
            await session.flush()
        await record_execution_log(
            session=session,
            tenant_id=tenant_id,
            execution_id=execution.id,
            level="error",
            message=timeout_error,
        )
        await publish_execution_event(
            execution.id,
            "execution_failed",
            {"status": "failed", "error": execution.error},
        )

    await session.refresh(execution)
    return execution


async def _execute_dag(
    session: AsyncSession,
    execution: Execution,
    parsed: Any,
    step_map: dict[str, StepExecution],
    sub_workflow_calls: list[int] | None = None,
) -> None:
    """Walk the DAG in topological order, executing each step.

    Args:
        session: Async SQLAlchemy session.
        execution: The execution being run.
        parsed: Parsed WorkflowDefinition.
        step_map: Map of step_id -> StepExecution ORM instance.
        sub_workflow_calls: Shared counter for nested sub-workflow calls.
    """
    step_defs = {s.id: s for s in parsed.steps}
    order = _topological_sort(parsed.steps)
    skipped_steps: set[str] = set()
    call_counter = sub_workflow_calls if sub_workflow_calls is not None else [0]

    for idx, step_id in enumerate(order):
        step_def = step_defs[step_id]
        step_exec = step_map[step_id]

        # Check if execution was cancelled externally between steps
        await session.refresh(execution)
        if execution.status == "cancelled":
            for remaining_id in order[idx:]:
                rem_exec = step_map[remaining_id]
                if rem_exec.status in ("pending", "queued", "running"):
                    await transition_step(session, rem_exec.id, "skipped")
            await record_execution_log(
                session=session,
                tenant_id=execution.tenant_id,
                execution_id=execution.id,
                level="warn",
                message="Execution cancelled; remaining steps skipped.",
            )
            await publish_execution_event(
                execution.id,
                "execution_cancelled",
                {"status": "cancelled"},
            )
            return

        if step_id in skipped_steps:
            await transition_step(session, step_exec.id, "skipped")
            await record_execution_log(
                session=session,
                tenant_id=execution.tenant_id,
                execution_id=execution.id,
                step_id=step_id,
                level="info",
                message=f"Step '{step_id}' skipped by condition branch.",
            )
            await publish_execution_event(
                execution.id,
                "step_skipped",
                {"step_id": step_id, "status": "skipped"},
            )
            continue

        # Execute the step with retry logic
        success = await _execute_step_with_retry(
            session,
            execution,
            step_def,
            step_exec,
            sub_workflow_calls=call_counter,
        )

        if not success:
            # Step exhausted retries -- transition cleanly so completed_at
            # and duration_ms are recorded
            error_message = f"Step '{step_id}' failed after exhausting retries."
            await transition_execution(session, execution.id, "failed")
            execution.error = error_message
            session.add(execution)
            await session.flush()
            await record_execution_log(
                session=session,
                tenant_id=execution.tenant_id,
                execution_id=execution.id,
                step_id=step_id,
                level="error",
                message=error_message,
            )
            await publish_execution_event(
                execution.id,
                "execution_failed",
                {"status": "failed", "step_id": step_id, "error": error_message},
            )
            return

        # Handle condition step branching
        if step_def.type == StepType.CONDITION:
            newly_skipped = _resolve_condition_branches(
                session, execution, step_def, step_exec
            )
            skipped_steps.update(newly_skipped)

    # All steps completed/skipped -- mark execution completed
    await transition_execution(session, execution.id, "completed")
    await record_execution_log(
        session=session,
        tenant_id=execution.tenant_id,
        execution_id=execution.id,
        level="info",
        message="Execution completed successfully.",
    )
    await publish_execution_event(
        execution.id,
        "execution_completed",
        {"status": "completed"},
    )


async def _execute_step_with_retry(
    session: AsyncSession,
    execution: Execution,
    step_def: Any,
    step_exec: StepExecution,
    sub_workflow_calls: list[int] | None = None,
) -> bool:
    """Execute a step with retry and exponential backoff logic.

    Args:
        session: Async SQLAlchemy session.
        execution: The parent execution.
        step_def: Step definition from the parser.
        step_exec: StepExecution ORM instance.
        sub_workflow_calls: Shared counter for nested sub-workflow calls.

    Returns:
        True if the step completed successfully, False if it
        exhausted retries.
    """
    max_attempts = step_exec.max_attempts
    base_delay = step_def.retry.delay_seconds if step_def.retry else 0
    attempt = 0

    while attempt < max_attempts:
        attempt += 1
        step_exec.attempt = attempt
        session.add(step_exec)
        await session.flush()

        # Transition to queued then running
        if step_exec.status in ("pending", "failed"):
            await transition_step(session, step_exec.id, "queued")
        await transition_step(session, step_exec.id, "running")
        await publish_execution_event(
            execution.id,
            "step_running",
            {"step_id": step_def.id, "status": "running", "attempt": attempt},
        )

        try:
            # Get step input from context
            await session.refresh(execution)
            context = execution.context or {}
            step_input = get_step_input(context, step_def.id, step_def.config)

            # Inject session and metadata for sub_workflow steps
            # (underscore-prefixed keys are stripped by evaluate_expression)
            step_input["_session"] = session
            step_input["_depth"] = context.get("_depth", 0)
            step_input["_tenant_id"] = context.get("_tenant_id", "")
            step_input["_sub_workflow_calls"] = (
                sub_workflow_calls if sub_workflow_calls is not None else [0]
            )

            # Execute the step
            output = await _run_step(step_def, step_input)

            # Success -- transition to completed and merge output
            await transition_step(session, step_exec.id, "completed")
            step_exec.output_data = output
            session.add(step_exec)
            await session.flush()

            await merge_step_output(session, execution.id, step_def.id, output)
            await record_execution_log(
                session=session,
                tenant_id=execution.tenant_id,
                execution_id=execution.id,
                step_id=step_def.id,
                level="info",
                message=f"Step '{step_def.id}' completed on attempt {attempt}.",
                data={"attempt": attempt, "step_type": step_def.type.value},
            )
            await publish_execution_event(
                execution.id,
                "step_completed",
                {"step_id": step_def.id, "status": "completed", "attempt": attempt},
            )
            return True

        except (AppError, Exception) as exc:
            error_msg = str(exc)
            await transition_step(session, step_exec.id, "failed", error=error_msg)
            await publish_execution_event(
                execution.id,
                "step_failed",
                {
                    "step_id": step_def.id,
                    "status": "failed",
                    "attempt": attempt,
                    "error": error_msg,
                },
            )

            if attempt >= max_attempts:
                await record_execution_log(
                    session=session,
                    tenant_id=execution.tenant_id,
                    execution_id=execution.id,
                    step_id=step_def.id,
                    level="error",
                    message=(
                        f"Step '{step_def.id}' failed after {attempt} attempt(s): "
                        f"{error_msg}"
                    ),
                    data={"attempt": attempt, "max_attempts": max_attempts},
                )
                logger.warning(
                    "step_retries_exhausted",
                    step_id=step_def.id,
                    execution_id=str(execution.id),
                    attempts=attempt,
                    error=error_msg,
                )
                return False

            backoff = (
                min(base_delay * (2 ** (attempt - 1)), MAX_RETRY_BACKOFF_SECONDS)
                if base_delay > 0
                else 0
            )
            await record_execution_log(
                session=session,
                tenant_id=execution.tenant_id,
                execution_id=execution.id,
                step_id=step_def.id,
                level="warn",
                message=(
                    f"Step '{step_def.id}' failed on attempt {attempt}/{max_attempts}; "
                    f"retrying in {backoff}s."
                ),
                data={
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                    "backoff_seconds": backoff,
                },
            )
            logger.info(
                "step_retry",
                step_id=step_def.id,
                execution_id=str(execution.id),
                attempt=attempt,
                max_attempts=max_attempts,
                backoff_seconds=backoff,
            )
            if backoff > 0:
                await asyncio.sleep(backoff)

    return False


async def _run_step(step_def: Any, context: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a step to the appropriate executor.

    Uses the step registry from src.queue.tasks to map StepType
    to executor classes. Falls back to empty output for unknown types.

    Args:
        step_def: Step definition from the parser.
        context: Step input context.

    Returns:
        Step output dict.

    Raises:
        AppError: On step execution failure.
    """
    from src.queue.tasks import STEP_REGISTRY

    executor_class = STEP_REGISTRY.get(step_def.type)
    if executor_class is not None:
        executor = executor_class()
        return await executor.execute(step_def.config, context)

    # For unsupported step types, return empty output
    logger.warning(
        "unsupported_step_type",
        step_type=step_def.type.value,
        step_id=step_def.id,
    )
    return {}


def _resolve_condition_branches(
    session: AsyncSession,
    execution: Execution,
    step_def: Any,
    step_exec: StepExecution,
) -> set[str]:
    """Determine which branch steps to skip based on condition result.

    Args:
        session: Async SQLAlchemy session.
        execution: The parent execution.
        step_def: Condition step definition.
        step_exec: Condition StepExecution instance.

    Returns:
        Set of step IDs that should be skipped.
    """
    output = step_exec.output_data or {}

    # ConditionExecutor returns { result: bool, branch: "true"|"false" }
    result_value = output.get("result", False)

    # Handle both bool (from ConditionExecutor) and string (legacy)
    if isinstance(result_value, bool):
        is_truthy = result_value
    else:
        result_str = str(result_value)
        is_truthy = bool(result_str) and result_str.lower() not in (
            "false",
            "0",
            "none",
            "",
        )

    true_branch = step_def.config.get("true_branch", [])
    false_branch = step_def.config.get("false_branch", [])

    if is_truthy:
        return set(false_branch)
    else:
        return set(true_branch)


def _topological_sort(steps: list[Any]) -> list[str]:
    """Sort steps in topological order (respecting depends_on).

    Args:
        steps: List of StepDefinition models.

    Returns:
        List of step IDs in execution order.
    """
    from collections import defaultdict, deque

    graph: dict[str, list[str]] = defaultdict(list)
    in_degree: dict[str, int] = {}

    for step in steps:
        in_degree.setdefault(step.id, 0)
        for dep in step.depends_on:
            graph[dep].append(step.id)
            in_degree[step.id] = in_degree.get(step.id, 0) + 1

    queue: deque[str] = deque()
    for step_id, degree in in_degree.items():
        if degree == 0:
            queue.append(step_id)

    result: list[str] = []
    while queue:
        node = queue.popleft()
        result.append(node)
        for child in graph.get(node, []):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)

    return result

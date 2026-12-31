"""Integration regression tests for Phase 2 orchestrator and ARQ hardening.

Verifies against real PostgreSQL and Redis:
- Failed executions record completed_at and duration_ms via transition_execution
- Exponential retry backoff honors RetryConfig.delay_seconds
- Structured ExecutionLog rows are written during execution lifecycle
- Real SSE pub/sub events are published on execution:{id}:events
- Execution timeout cleanly transitions execution to failed
- ARQ execute_step resolves real workflow step config and enforces tenant scoping
- ARQ execute_workflow executes a workflow end-to-end
"""

import json
import os
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.db.models import Execution, ExecutionLog, StepExecution, Tenant, Workflow
from src.engine.orchestrator import start_execution
from src.lib.utils import AppError
from src.queue.tasks import execute_step, execute_workflow

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:devpass@localhost:5435/workflows_test",
)


@pytest.fixture
async def test_session_factory(_run_migrations):
    """Create a real async session factory for ARQ worker task tests."""
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    yield factory
    await engine.dispose()


async def _make_tenant_and_workflow(
    db_session: AsyncSession,
    steps: list[dict],
    suffix: str,
) -> tuple[Tenant, Workflow]:
    tenant = Tenant(
        name=f"P2 Tenant {suffix}",
        api_key_hash="hash_placeholder",
        api_key_prefix=f"wae_live_p2_{suffix}",
    )
    db_session.add(tenant)
    await db_session.flush()

    workflow = Workflow(
        tenant_id=tenant.id,
        name=f"P2 Flow {suffix}",
        trigger_type="manual",
        steps=steps,
        is_active=True,
    )
    db_session.add(workflow)
    await db_session.flush()
    return tenant, workflow


class TestOrchestratorPhase2Reliability:
    """Real DB + Redis tests for Phase 2 orchestrator improvements."""

    async def test_failed_execution_sets_completed_at_and_duration(self, db_session):
        tenant, workflow = await _make_tenant_and_workflow(
            db_session,
            steps=[
                {
                    "id": "boom",
                    "type": "transform",
                    "config": {"expression": "{{ missing_var }}"},
                    "retry": {"max_attempts": 1, "delay_seconds": 0},
                }
            ],
            suffix="ts01",
        )

        execution = await start_execution(
            db_session, workflow, {"payload": {}}, tenant.id
        )
        await db_session.refresh(execution)

        assert execution.status == "failed"
        assert execution.completed_at is not None
        assert execution.duration_ms is not None
        assert execution.duration_ms >= 0

    async def test_retry_exponential_backoff_invokes_sleep(self, db_session):
        tenant, workflow = await _make_tenant_and_workflow(
            db_session,
            steps=[
                {
                    "id": "flaky",
                    "type": "transform",
                    "config": {"expression": "{{ missing_var }}"},
                    "retry": {"max_attempts": 3, "delay_seconds": 1},
                }
            ],
            suffix="bo01",
        )

        with patch(
            "src.engine.orchestrator.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep:
            execution = await start_execution(
                db_session, workflow, {"payload": {}}, tenant.id
            )

        assert execution.status == "failed"
        # Attempt 1 -> sleep(1), Attempt 2 -> sleep(2), Attempt 3 -> exhausted
        assert [c.args[0] for c in mock_sleep.await_args_list] == [1, 2]

    async def test_execution_logs_recorded_for_completed_run(self, db_session):
        tenant, workflow = await _make_tenant_and_workflow(
            db_session,
            steps=[
                {
                    "id": "step_a",
                    "type": "transform",
                    "config": {"expression": "hello {{ trigger.payload.who }}"},
                }
            ],
            suffix="lg01",
        )

        execution = await start_execution(
            db_session, workflow, {"payload": {"who": "world"}}, tenant.id
        )

        res = await db_session.execute(
            select(ExecutionLog)
            .where(ExecutionLog.execution_id == execution.id)
            .order_by(ExecutionLog.created_at.asc())
        )
        logs = list(res.scalars().all())
        assert len(logs) >= 3
        messages = [entry.message for entry in logs]
        assert any("started" in m.lower() for m in messages)
        assert any("step_a" in m for m in messages)
        assert any("completed" in m.lower() for m in messages)

    async def test_sse_events_published_to_redis_channel(
        self, db_session, redis_client
    ):
        tenant, workflow = await _make_tenant_and_workflow(
            db_session,
            steps=[
                {
                    "id": "step_1",
                    "type": "transform",
                    "config": {"expression": "ok"},
                }
            ],
            suffix="ss01",
        )

        pubsub = redis_client.pubsub()
        await pubsub.psubscribe("execution:*:events")
        # Drain subscribe confirmation
        await pubsub.get_message(timeout=1.0)

        try:
            with patch("src.db.redis.get_redis", return_value=redis_client):
                execution = await start_execution(
                    db_session, workflow, {"payload": {}}, tenant.id
                )

            events: list[dict] = []
            for _ in range(10):
                msg = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=0.5
                )
                if msg and msg["type"] == "pmessage":
                    parsed = json.loads(msg["data"])
                    if parsed.get("execution_id") == str(execution.id):
                        events.append(parsed)
                elif events:
                    break
        finally:
            await pubsub.punsubscribe("execution:*:events")
            await pubsub.aclose()

        event_types = [e["type"] for e in events]
        assert "execution_running" in event_types
        assert "step_running" in event_types
        assert "step_completed" in event_types
        assert "execution_completed" in event_types

    async def test_execution_timeout_marks_execution_failed(self, db_session):
        tenant, workflow = await _make_tenant_and_workflow(
            db_session,
            steps=[
                {
                    "id": "slow",
                    "type": "delay",
                    "config": {"seconds": 0.5},
                }
            ],
            suffix="to01",
        )

        with patch(
            "src.engine.orchestrator._compute_effective_timeout",
            return_value=0.05,
        ):
            execution = await start_execution(
                db_session, workflow, {"payload": {}}, tenant.id
            )

        await db_session.refresh(execution)
        assert execution.status == "failed"
        assert execution.completed_at is not None
        assert "timed out" in (execution.error or "").lower()

        step_res = await db_session.execute(
            select(StepExecution).where(StepExecution.execution_id == execution.id)
        )
        steps = list(step_res.scalars().all())
        assert len(steps) == 1
        assert steps[0].status == "failed"
        assert steps[0].completed_at is not None
        assert "timed out" in (steps[0].error or "").lower()


class TestArqTasksPhase2:
    """Real DB tests for execute_step and execute_workflow ARQ tasks."""

    async def test_execute_step_uses_workflow_step_config_and_enforces_tenant(
        self, test_session_factory
    ):
        async with test_session_factory() as session:
            tenant = Tenant(
                name="ARQ Step Tenant",
                api_key_hash="hash_placeholder",
                api_key_prefix="wae_live_arqstep1",
            )
            other_tenant = Tenant(
                name="Other ARQ Tenant",
                api_key_hash="hash_placeholder",
                api_key_prefix="wae_live_arqstep2",
            )
            session.add_all([tenant, other_tenant])
            await session.flush()

            wf = Workflow(
                tenant_id=tenant.id,
                name="ARQ Step Flow",
                trigger_type="manual",
                steps=[
                    {
                        "id": "greet",
                        "type": "transform",
                        "config": {"expression": "Hi {{ trigger.data.name }}"},
                    }
                ],
                is_active=True,
            )
            session.add(wf)
            await session.flush()

            ex = Execution(
                tenant_id=tenant.id,
                workflow_id=wf.id,
                status="running",
                trigger_data={"data": {"name": "Kingsley"}},
                context={"trigger": {"data": {"name": "Kingsley"}}, "steps": {}},
            )
            session.add(ex)
            await session.flush()

            se = StepExecution(
                tenant_id=tenant.id,
                execution_id=ex.id,
                step_id="greet",
                step_type="transform",
                status="pending",
                input_data={},
            )
            session.add(se)
            await session.commit()

        ctx = {"db_session_factory": test_session_factory}

        try:
            # Cross-tenant invocation must fail with 404
            with pytest.raises(AppError) as exc_info:
                await execute_step(ctx, str(se.id), str(ex.id), str(other_tenant.id))
            assert exc_info.value.status_code == 404

            # Valid tenant invocation resolves real workflow step config
            output = await execute_step(ctx, str(se.id), str(ex.id), str(tenant.id))
            assert output["result"] == "Hi Kingsley"

            async with test_session_factory() as session:
                refreshed = await session.get(StepExecution, se.id)
                assert refreshed is not None
                assert refreshed.status == "completed"
                assert refreshed.output_data == {"result": "Hi Kingsley"}
        finally:
            async with test_session_factory() as session:
                await session.execute(
                    delete(Tenant).where(Tenant.id.in_([tenant.id, other_tenant.id]))
                )
                await session.commit()

    async def test_execute_workflow_runs_dag_in_worker(self, test_session_factory):
        async with test_session_factory() as session:
            tenant = Tenant(
                name="ARQ Workflow Tenant",
                api_key_hash="hash_placeholder",
                api_key_prefix="wae_live_arqwf001",
            )
            session.add(tenant)
            await session.flush()

            wf = Workflow(
                tenant_id=tenant.id,
                name="ARQ Async Flow",
                trigger_type="manual",
                steps=[
                    {
                        "id": "s1",
                        "type": "transform",
                        "config": {"expression": "{{ trigger.data.msg | upper }}"},
                    }
                ],
                is_active=True,
            )
            session.add(wf)
            await session.commit()

        ctx = {"db_session_factory": test_session_factory}
        try:
            exec_id_str = await execute_workflow(
                ctx,
                str(wf.id),
                str(tenant.id),
                {"source": "manual", "data": {"msg": "ok"}},
            )
            async with test_session_factory() as session:
                res = await session.execute(
                    select(Execution).where(Execution.id == exec_id_str)
                )
                ex = res.scalar_one()
                assert ex.status == "completed"
                assert ex.context["steps"]["s1"]["output"]["result"] == "OK"
        finally:
            async with test_session_factory() as session:
                await session.execute(delete(Tenant).where(Tenant.id == tenant.id))
                await session.commit()

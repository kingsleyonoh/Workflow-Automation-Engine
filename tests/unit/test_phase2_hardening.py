"""Unit regression tests for Backbone Audit Phase 2 hardening.

Covers:
- Jinja2 sandbox DoS bounds (template length, range, repetition, output size)
- HTTP step transport error URL query scrubbing and finite timeout checks
- Sub-workflow internal context stripping and total invocation cap
- Webhook timestamped HMAC replay protection and webhook replay overrides
- Global ASGI body size limit middleware (Content-Length + chunked streaming)
- Bearer + X-API-Key auth compatibility and tenant key rotation endpoint
- Dynamic cron scheduler CRUD wiring, cron_expression validation, and Redis lock
"""

import hashlib
import hmac
import os
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.db.models import Tenant
from src.lib.utils import AppError

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:devpass@localhost:5435/workflows_test",
)


@pytest.fixture
async def test_session_factory(_run_migrations):
    """Create a session factory connected to the test database."""
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    yield factory
    await engine.dispose()


@pytest.fixture
def patched_app(test_session_factory, redis_client):
    """FastAPI app wired to test DB and Redis."""
    with (
        patch(
            "src.api.middleware.auth.async_session_factory",
            test_session_factory,
        ),
        patch(
            "src.api.tenants.async_session_factory",
            test_session_factory,
        ),
        patch(
            "src.api.workflows.async_session_factory",
            test_session_factory,
        ),
        patch(
            "src.api.middleware.rate_limit.get_redis",
            return_value=redis_client,
        ),
    ):
        from src.main import app

        yield app


class TestJinja2DoSHardening:
    """Verify Jinja2 expression evaluator bounds CPU/memory DoS vectors."""

    def test_oversized_template_rejected(self):
        from src.lib.expressions import MAX_TEMPLATE_LENGTH, evaluate_expression

        huge_template = "a" * (MAX_TEMPLATE_LENGTH + 1)
        with pytest.raises(AppError) as exc_info:
            evaluate_expression(huge_template, {})
        assert exc_info.value.code == "EXPRESSION_ERROR"

    def test_excessive_range_loop_blocked(self):
        from src.lib.expressions import evaluate_expression

        tpl = "{% for i in range(100000) %}x{% endfor %}"
        with pytest.raises(AppError) as exc_info:
            evaluate_expression(tpl, {})
        assert exc_info.value.code == "EXPRESSION_ERROR"

    def test_small_range_loop_still_allowed(self):
        from src.lib.expressions import evaluate_expression

        tpl = "{% for i in range(3) %}{{ i }}{% endfor %}"
        assert evaluate_expression(tpl, {}) == "012"

    def test_excessive_string_repetition_blocked(self):
        from src.lib.expressions import evaluate_expression

        with pytest.raises(AppError) as exc_info:
            evaluate_expression("{{ 'a' * 2000000 }}", {})
        assert exc_info.value.code == "EXPRESSION_ERROR"

    def test_small_string_repetition_still_allowed(self):
        from src.lib.expressions import evaluate_expression

        assert evaluate_expression("{{ 'ab' * 3 }}", {}) == "ababab"

    def test_oversized_rendered_output_rejected(self):
        from src.lib.expressions import evaluate_expression

        big = "x" * 600_000
        with pytest.raises(AppError) as exc_info:
            evaluate_expression("{{ a }}{{ b }}", {"a": big, "b": big})
        assert exc_info.value.code == "EXPRESSION_ERROR"


class TestHttpErrorSecretScrubbing:
    """Verify HTTP step transport errors never leak URL query parameters."""

    async def test_timeout_error_strips_query_token(self):
        from src.steps.http import HttpExecutor

        executor = HttpExecutor()
        secret_url = "https://api.example.com/hook?api_key=super_secret_token_999"

        async def _fake_resolve(hostname: str) -> list[str]:
            return ["93.184.216.34"]

        with (
            patch("src.lib.ssrf.resolve_host_ips", side_effect=_fake_resolve),
            respx.mock,
        ):
            respx.get(secret_url).mock(
                side_effect=httpx.ReadTimeout(f"Timed out reading {secret_url}")
            )
            with pytest.raises(AppError) as exc_info:
                await executor.execute({"url": secret_url, "timeout_seconds": 1}, {})

        assert exc_info.value.code == "HTTP_STEP_TIMEOUT"
        assert "super_secret_token_999" not in exc_info.value.message
        assert "https://api.example.com/hook" in exc_info.value.message

    async def test_connect_error_strips_query_token(self):
        from src.steps.http import HttpExecutor

        executor = HttpExecutor()
        secret_url = "https://api.example.com/hook?token=secret_value_abc"

        async def _fake_resolve(hostname: str) -> list[str]:
            return ["93.184.216.34"]

        with (
            patch("src.lib.ssrf.resolve_host_ips", side_effect=_fake_resolve),
            respx.mock,
        ):
            respx.get(secret_url).mock(
                side_effect=httpx.ConnectError(f"Failed connecting to {secret_url}")
            )
            with pytest.raises(AppError) as exc_info:
                await executor.execute({"url": secret_url}, {})

        assert exc_info.value.code == "HTTP_STEP_ERROR"
        assert "secret_value_abc" not in exc_info.value.message

    async def test_nan_timeout_rejected(self):
        from src.steps.http import HttpExecutor

        executor = HttpExecutor()
        with pytest.raises(AppError) as exc_info:
            await executor.execute(
                {"url": "https://api.example.com/x", "timeout_seconds": float("nan")},
                {},
            )
        assert exc_info.value.code == "STEP_CONFIG_ERROR"


class TestSubWorkflowHardening:
    """Verify sub-workflow strips internal keys and caps total invocations."""

    async def test_strips_internal_underscore_keys_from_child_context(self):
        from src.steps.sub_workflow import SubWorkflowExecutor

        executor = SubWorkflowExecutor()
        workflow_id = uuid.uuid4()
        tenant_id = uuid.uuid4()

        mock_wf = MagicMock()
        mock_wf.id = workflow_id
        mock_wf.tenant_id = tenant_id
        mock_wf.is_active = True

        mock_session = AsyncMock()
        mock_res = MagicMock()
        mock_res.scalar_one_or_none.return_value = mock_wf
        mock_session.execute.return_value = mock_res

        mock_exec = MagicMock()
        mock_exec.status = "completed"
        mock_exec.context = {
            "steps": {"s1": {"output": {"ok": True}}},
            "trigger": {"data": {}},
            "_depth": 1,
            "_tenant_id": str(tenant_id),
        }

        context = {
            "_depth": 0,
            "_tenant_id": str(tenant_id),
            "_session": mock_session,
            "_sub_workflow_calls": [0],
            "steps": {},
            "trigger": {},
        }

        with patch(
            "src.engine.orchestrator.start_execution",
            new_callable=AsyncMock,
            return_value=mock_exec,
        ):
            result = await executor.execute(
                {"workflow_id": str(workflow_id)},
                context,
            )

        assert "_depth" not in result["context"]
        assert "_tenant_id" not in result["context"]
        assert result["context"]["steps"]["s1"]["output"]["ok"] is True

    async def test_total_sub_workflow_calls_cap_enforced(self):
        from src.config import settings
        from src.steps.sub_workflow import SubWorkflowExecutor

        executor = SubWorkflowExecutor()
        context = {
            "_depth": 0,
            "_tenant_id": str(uuid.uuid4()),
            "_session": AsyncMock(),
            "_sub_workflow_calls": [settings.max_sub_workflow_calls],
        }

        with pytest.raises(AppError) as exc_info:
            await executor.execute({"workflow_id": str(uuid.uuid4())}, context)
        assert exc_info.value.code == "MAX_SUB_WORKFLOW_CALLS_EXCEEDED"


class TestWebhookReplayAndTimestampHMAC:
    """Verify optional timestamped HMAC protection and webhook replay overrides."""

    def test_valid_timestamped_hmac_accepted(self):
        from src.triggers.webhook import validate_hmac_signature

        secret = "top_secret"
        body = b'{"event":"invoice.paid"}'
        ts = str(int(time.time()))
        sig = (
            "sha256="
            + hmac.new(
                secret.encode(), f"{ts}.".encode() + body, hashlib.sha256
            ).hexdigest()
        )
        validate_hmac_signature(secret, body, sig, timestamp_header=ts)

    def test_stale_timestamp_rejected(self):
        from src.triggers.webhook import validate_hmac_signature

        secret = "top_secret"
        body = b'{"event":"invoice.paid"}'
        stale_ts = str(int(time.time()) - 900)
        sig = (
            "sha256="
            + hmac.new(
                secret.encode(), f"{stale_ts}.".encode() + body, hashlib.sha256
            ).hexdigest()
        )
        with pytest.raises(AppError) as exc_info:
            validate_hmac_signature(secret, body, sig, timestamp_header=stale_ts)
        assert exc_info.value.code == "INVALID_SIGNATURE"
        assert exc_info.value.status_code == 401

    def test_missing_timestamp_rejected_when_required(self):
        from src.triggers.webhook import validate_hmac_signature

        secret = "top_secret"
        body = b"{}"
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        with pytest.raises(AppError) as exc_info:
            validate_hmac_signature(secret, body, sig, require_timestamp=True)
        assert exc_info.value.code == "INVALID_SIGNATURE"

    async def test_replay_override_merges_into_webhook_payload(self):
        from src.replay.service import replay_execution

        orig_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        wf_id = uuid.uuid4()

        mock_exec = MagicMock()
        mock_exec.id = orig_id
        mock_exec.tenant_id = tenant_id
        mock_exec.workflow_id = wf_id
        mock_exec.trigger_data = {
            "payload": {"event": "push", "branch": "main"},
            "headers": {"content-type": "application/json"},
        }

        mock_wf = MagicMock()
        mock_wf.id = wf_id
        mock_wf.is_active = True

        mock_session = AsyncMock()
        res_ex = MagicMock()
        res_ex.scalar_one_or_none.return_value = mock_exec
        res_wf = MagicMock()
        res_wf.scalar_one_or_none.return_value = mock_wf
        mock_session.execute.side_effect = [res_ex, res_wf]

        with patch(
            "src.replay.service.start_execution",
            new_callable=AsyncMock,
            return_value=MagicMock(id=uuid.uuid4()),
        ) as mock_start:
            await replay_execution(
                session=mock_session,
                execution_id=orig_id,
                tenant_id=tenant_id,
                override_data={"branch": "release", "retry": True},
            )

        trigger = mock_start.call_args.kwargs["trigger_data"]
        assert trigger["payload"]["event"] == "push"
        assert trigger["payload"]["branch"] == "release"
        assert trigger["payload"]["retry"] is True
        assert "data" not in trigger


class TestGlobalBodySizeLimitAndAuth:
    """Verify global payload size limit, Bearer auth, and API key rotation."""

    async def test_oversized_body_on_workflows_route_returns_413(self, patched_app):
        oversized = b"x" * (1_048_576 + 10)
        async with AsyncClient(
            transport=ASGITransport(app=patched_app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/workflows",
                content=oversized,
                headers={"Content-Type": "application/json"},
            )
        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    async def test_invalid_content_length_returns_400(self, patched_app):
        async with AsyncClient(
            transport=ASGITransport(app=patched_app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/workflows",
                content=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": "not-a-number",
                },
            )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_CONTENT_LENGTH"

    async def test_bearer_auth_and_key_rotation(
        self, patched_app, test_session_factory
    ):
        from src.tenants.service import register_tenant

        async with test_session_factory() as session:
            reg = await register_tenant(name="Rotation Tenant", session=session)
            await session.commit()

        try:
            async with AsyncClient(
                transport=ASGITransport(app=patched_app), base_url="http://test"
            ) as client:
                # Bearer auth works alongside X-API-Key
                me_bearer = await client.get(
                    "/api/tenants/me",
                    headers={"Authorization": f"Bearer {reg.api_key}"},
                )
                assert me_bearer.status_code == 200
                assert me_bearer.json()["id"] == str(reg.id)

                # Rotate key via authenticated endpoint
                rot_resp = await client.post(
                    "/api/tenants/me/rotate-key",
                    headers={"X-API-Key": reg.api_key},
                )
                assert rot_resp.status_code == 200
                new_key = rot_resp.json()["api_key"]
                assert new_key.startswith("wae_live_")
                assert new_key != reg.api_key

                # Old key is immediately rejected
                old_resp = await client.get(
                    "/api/tenants/me",
                    headers={"X-API-Key": reg.api_key},
                )
                assert old_resp.status_code == 401

                # New key works with both X-API-Key and Bearer
                new_x = await client.get(
                    "/api/tenants/me",
                    headers={"X-API-Key": new_key},
                )
                assert new_x.status_code == 200
                new_bearer = await client.get(
                    "/api/tenants/me",
                    headers={"Authorization": f"Bearer {new_key}"},
                )
                assert new_bearer.status_code == 200
        finally:
            async with test_session_factory() as session:
                await session.execute(delete(Tenant).where(Tenant.id == reg.id))
                await session.commit()


class TestDynamicCronWiringAndLock:
    """Verify cron_expression validation, dynamic CRUD hooks, and Redis lock."""

    async def test_invalid_cron_expression_rejected_on_create(
        self, patched_app, test_session_factory
    ):
        from src.tenants.service import register_tenant

        async with test_session_factory() as session:
            reg = await register_tenant(name="Cron Validation Tenant", session=session)
            await session.commit()

        try:
            async with AsyncClient(
                transport=ASGITransport(app=patched_app), base_url="http://test"
            ) as client:
                resp = await client.post(
                    "/api/workflows",
                    json={
                        "name": "Bad Cron",
                        "trigger_type": "cron",
                        "trigger_config": {"cron_expression": "not-a-cron"},
                        "steps": [
                            {
                                "id": "s1",
                                "type": "transform",
                                "config": {"expression": "ok"},
                            }
                        ],
                    },
                    headers={"X-API-Key": reg.api_key},
                )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "INVALID_CRON_EXPRESSION"
        finally:
            async with test_session_factory() as session:
                await session.execute(delete(Tenant).where(Tenant.id == reg.id))
                await session.commit()

    async def test_crud_calls_add_and_remove_cron_job(
        self, patched_app, test_session_factory
    ):
        from src.tenants.service import register_tenant

        async with test_session_factory() as session:
            reg = await register_tenant(name="Cron Hooks Tenant", session=session)
            await session.commit()

        try:
            with (
                patch(
                    "src.api.workflows.add_cron_job", new_callable=AsyncMock
                ) as mock_add,
                patch(
                    "src.api.workflows.remove_cron_job", new_callable=AsyncMock
                ) as mock_remove,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=patched_app), base_url="http://test"
                ) as client:
                    create_resp = await client.post(
                        "/api/workflows",
                        json={
                            "name": "Dynamic Cron",
                            "trigger_type": "cron",
                            "trigger_config": {"cron_expression": "*/10 * * * *"},
                            "steps": [
                                {
                                    "id": "s1",
                                    "type": "transform",
                                    "config": {"expression": "ok"},
                                }
                            ],
                        },
                        headers={"X-API-Key": reg.api_key},
                    )
                    assert create_resp.status_code == 201
                    wf_id = create_resp.json()["id"]
                    mock_add.assert_awaited_once()

                    # Deactivating removes cron job
                    upd_resp = await client.put(
                        f"/api/workflows/{wf_id}",
                        json={"is_active": False},
                        headers={"X-API-Key": reg.api_key},
                    )
                    assert upd_resp.status_code == 200
                    mock_remove.assert_awaited_with(wf_id)

                    # Deleting removes cron job
                    del_resp = await client.delete(
                        f"/api/workflows/{wf_id}",
                        headers={"X-API-Key": reg.api_key},
                    )
                    assert del_resp.status_code == 200
                    assert mock_remove.await_count == 2
        finally:
            async with test_session_factory() as session:
                await session.execute(delete(Tenant).where(Tenant.id == reg.id))
                await session.commit()

    async def test_cron_lock_skips_overlapping_execution(self, redis_client):
        from src.triggers.cron import _execute_cron_workflow

        wf_id = str(uuid.uuid4())
        tenant_id = str(uuid.uuid4())
        await redis_client.set(f"cron:lock:{wf_id}", "other-replica", ex=30)

        with (
            patch("src.db.redis.get_redis", return_value=redis_client),
            patch(
                "src.engine.orchestrator.start_execution", new_callable=AsyncMock
            ) as mock_start,
        ):
            await _execute_cron_workflow(wf_id, tenant_id)

        mock_start.assert_not_awaited()

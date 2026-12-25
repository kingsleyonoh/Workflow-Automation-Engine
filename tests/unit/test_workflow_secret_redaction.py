"""Unit tests verifying HTTP step secret headers are redacted in workflow API responses."""

import os
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.workflow_models import REDACTED_VALUE, sanitize_steps_for_response
from src.db.models import Tenant, Workflow

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:devpass@localhost:5435/workflows_test",
)


def test_sanitize_steps_redacts_sensitive_headers_without_mutating_input():
    original_steps = [
        {
            "id": "call_api",
            "type": "http",
            "config": {
                "url": "https://api.example.com/v1/data",
                "method": "POST",
                "headers": {
                    "Authorization": "Bearer super-secret-token",
                    "X-API-Key": "sk_live_12345",
                    "X-Custom-Secret": "shhh",
                    "Cookie": "session=abc",
                    "Content-Type": "application/json",
                    "X-Trace-Id": "trace-42",
                },
            },
        }
    ]

    sanitized = sanitize_steps_for_response(original_steps)
    sanitized_headers = sanitized[0]["config"]["headers"]

    assert sanitized_headers["Authorization"] == REDACTED_VALUE
    assert sanitized_headers["X-API-Key"] == REDACTED_VALUE
    assert sanitized_headers["X-Custom-Secret"] == REDACTED_VALUE
    assert sanitized_headers["Cookie"] == REDACTED_VALUE
    assert sanitized_headers["Content-Type"] == "application/json"
    assert sanitized_headers["X-Trace-Id"] == "trace-42"

    # Original input must not be mutated
    assert (
        original_steps[0]["config"]["headers"]["Authorization"]
        == "Bearer super-secret-token"
    )


@pytest.fixture
async def test_session_factory(_run_migrations):
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    yield factory
    await engine.dispose()


@pytest.fixture
def patched_app(test_session_factory, redis_client):
    with (
        patch(
            "src.api.middleware.auth.async_session_factory",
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


async def test_workflow_api_redacts_secret_http_headers_but_preserves_db_value(
    patched_app, test_session_factory
):
    from src.tenants.service import register_tenant

    async with test_session_factory() as session:
        reg = await register_tenant(name="Redaction Test Tenant", session=session)
        await session.commit()

    try:
        steps = [
            {
                "id": "notify",
                "type": "http",
                "config": {
                    "url": "https://api.example.com/notify",
                    "method": "POST",
                    "headers": {
                        "Authorization": "Bearer live-prod-secret",
                        "X-API-Key": "secret-key-999",
                        "Content-Type": "application/json",
                    },
                },
            }
        ]

        async with AsyncClient(
            transport=ASGITransport(app=patched_app), base_url="http://test"
        ) as client:
            create_resp = await client.post(
                "/api/workflows",
                json={
                    "name": "Secret Header Flow",
                    "trigger_type": "manual",
                    "steps": steps,
                },
                headers={"X-API-Key": reg.api_key},
            )
            assert create_resp.status_code == 201
            created = create_resp.json()
            assert created["steps"][0]["config"]["headers"]["Authorization"] == REDACTED_VALUE
            assert created["steps"][0]["config"]["headers"]["X-API-Key"] == REDACTED_VALUE
            assert created["steps"][0]["config"]["headers"]["Content-Type"] == "application/json"

            wf_id = created["id"]
            get_resp = await client.get(
                f"/api/workflows/{wf_id}", headers={"X-API-Key": reg.api_key}
            )
            assert get_resp.status_code == 200
            assert get_resp.json()["steps"][0]["config"]["headers"]["Authorization"] == REDACTED_VALUE

            list_resp = await client.get(
                "/api/workflows", headers={"X-API-Key": reg.api_key}
            )
            assert list_resp.status_code == 200
            assert list_resp.json()["workflows"][0]["steps"][0]["config"]["headers"]["Authorization"] == REDACTED_VALUE

        # Confirm the DB still stores the real header value for runtime execution
        async with test_session_factory() as session:
            result = await session.execute(select(Workflow).where(Workflow.id == wf_id))
            wf_row = result.scalar_one()
            assert wf_row.steps[0]["config"]["headers"]["Authorization"] == "Bearer live-prod-secret"
    finally:
        async with test_session_factory() as session:
            await session.execute(delete(Tenant).where(Tenant.id == reg.id))
            await session.commit()

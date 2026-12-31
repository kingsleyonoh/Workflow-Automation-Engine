"""Prove bootstrap and session boundaries with non-owner connections."""

import os
import secrets
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.config import settings
from src.db.models import Workflow
from src.lib.utils import AppError
from src.tenants.service import register_tenant, validate_api_key
from src.triggers.webhook import lookup_workflow_by_path

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("WORKFLOW_DISPOSABLE_CLUSTER") != "1",
        reason="requires disposable cluster",
    ),
]


@pytest.fixture(scope="session", autouse=True)
def _guard_disposable_cluster():
    # The opt-in integration job owns a disposable cluster. Never create
    # roles in an existing development cluster.
    url = make_url(settings.test_database_url)
    assert url.host in {"127.0.0.1", "localhost"} and url.port and url.port > 10000
    assert make_url(settings.database_url) == url
    redis_url = make_url(settings.redis_url)
    assert redis_url.host == "127.0.0.1" and redis_url.port and redis_url.port > 10000


async def test_restricted_entry_points(migrated_db, monkeypatch):
    from src.db import postgres
    from src.db.tenant_scope import bind_tenant, verify_runtime
    from src.queue.jobs import cleanup_stale_executions
    from src.triggers import cron

    url = make_url(settings.test_database_url)
    password = secrets.token_hex(24)
    async with migrated_db.acquire() as admin:
        await admin.execute(f"CREATE ROLE workflow_runtime LOGIN PASSWORD '{password}'")
        await admin.execute(Path("scripts/tenant-runtime.sql").read_text())
    engine = create_async_engine(
        url.set(username="workflow_runtime", password=password),
        pool_size=1,
        max_overflow=0,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "tenant_rls_enabled", True)
    monkeypatch.setattr(postgres, "async_session_factory", sessions)
    from httpx import ASGITransport, AsyncClient

    from src.api import tenants, webhooks, workflows
    from src.api.middleware import auth
    from src.db.models import Execution
    from src.db.redis import close_redis
    from src.main import app
    from src.queue.tasks import execute_workflow

    for module in (auth, tenants, workflows, webhooks):
        monkeypatch.setattr(module, "async_session_factory", sessions)
    keys = []
    try:
        async with async_sessionmaker(postgres.engine)() as privileged:
            with pytest.raises(RuntimeError, match="prerequisites"):
                await verify_runtime(privileged)
        await postgres.engine.dispose()
        async with sessions() as s:
            await verify_runtime(s)
        async with migrated_db.acquire() as admin:
            assert not await admin.fetchval(
                "SELECT rolcanlogin FROM pg_roles WHERE rolname='app_user'"
            )
        for name in ("first", "second"):
            async with sessions() as s:
                tenant = await register_tenant(name, s)
                keys.append(tenant)
                s.add(
                    Workflow(
                        tenant_id=tenant.id,
                        name=name,
                        trigger_type="cron",
                        trigger_config={"cron_expression": "17 3 * * *"},
                        steps=[
                            {
                                "id": "copy",
                                "type": "transform",
                                "config": {"expression": "{{ 2 + 2 }}"},
                            }
                        ],
                    )
                )
                s.add(
                    Workflow(
                        tenant_id=tenant.id,
                        name=name + "-hook",
                        trigger_type="webhook",
                        webhook_path="path-" + name,
                        steps=[
                            {
                                "id": "copy",
                                "type": "transform",
                                "config": {"expression": "{{ 2 + 2 }}"},
                            }
                        ],
                    )
                )
                await s.commit()
                assert len((await s.scalars(select(Workflow))).all()) == 2
                await s.rollback()
                assert len((await s.scalars(select(Workflow))).all()) == 2
        for tenant in keys:
            async with sessions() as s:
                assert (await validate_api_key(tenant.api_key, s)).id == tenant.id
            async with sessions() as s:
                assert not (await s.scalars(select(Workflow))).all()
                await s.rollback()
                await bind_tenant(s, tenant.id)
                assert set((await s.scalars(select(Workflow.tenant_id))).all()) == {
                    tenant.id
                }
                with pytest.raises(RuntimeError):
                    await bind_tenant(s, uuid.uuid4())
            async with sessions() as s:
                assert (
                    await lookup_workflow_by_path(s, "path-" + tenant.name)
                ).tenant_id == tenant.id
        async with sessions() as s:
            with pytest.raises(AppError) as exc:
                await validate_api_key("invalid-prefix-0000000000000", s)
            assert exc.value.status_code == 401
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            ids = []
            for tenant in keys:
                headers = {"X-API-Key": tenant.api_key}
                profile = await http.get("/api/tenants/me", headers=headers)
                assert profile.status_code == 200
                assert profile.json()["id"] == str(tenant.id)
                response = await http.get("/api/workflows", headers=headers)
                assert response.status_code == 200
                rows = response.json()["workflows"]
                assert {row["name"] for row in rows} == {
                    tenant.name,
                    tenant.name + "-hook",
                }
                ids.append(
                    next(row["id"] for row in rows if row["name"] == tenant.name)
                )
            assert (
                await http.get(
                    "/api/workflows/" + ids[0], headers={"X-API-Key": keys[1].api_key}
                )
            ).status_code == 404
            assert (
                await http.get("/api/tenants/me", headers={"X-API-Key": "invalid"})
            ).status_code == 401
            assert (
                await http.post("/webhooks/path-first", json={"synthetic": True})
            ).status_code == 202
            created = await http.post(
                "/api/workflows",
                headers=headers,
                json={
                    "name": "temporary",
                    "trigger_type": "manual",
                    "steps": [
                        {
                            "id": "copy",
                            "type": "transform",
                            "config": {"expression": "{{ 1 }}"},
                        }
                    ],
                },
            )
            assert created.status_code == 201
            path = "/api/workflows/" + created.json()["id"]
            foreign = {"X-API-Key": keys[0].api_key}
            assert (
                await http.put(path, headers=foreign, json={"name": "no"})
            ).status_code == 404
            assert (await http.delete(path, headers=foreign)).status_code == 404
            assert (
                await http.put(path, headers=headers, json={"name": "updated"})
            ).status_code == 200
            assert (await http.get(path, headers=headers)).json()["name"] == "updated"
            assert (await http.delete(path, headers=headers)).status_code == 200
            assert (await http.get(path, headers=headers)).status_code == 404
            rotated = await http.post("/api/tenants/me/rotate-key", headers=headers)
            assert rotated.status_code == 200
            assert (
                await http.get("/api/tenants/me", headers=headers)
            ).status_code == 401
            current = {"X-API-Key": rotated.json()["api_key"]}
            assert (
                await http.get("/api/tenants/me", headers=current)
            ).status_code == 200
        scheduler = await cron.start_scheduler()
        try:
            assert {job.args[1] for job in scheduler.get_jobs()} == {
                str(k.id) for k in keys
            }
        finally:
            await cron.stop_scheduler()
        # Run a real offline transformation once. The wrong tenant must
        # not be able to trigger the other tenant's scheduled workflow.
        await cron._execute_cron_workflow(ids[0], str(keys[1].id))
        await cron._execute_cron_workflow(ids[0], str(keys[0].id))
        await execute_workflow(
            {"db_session_factory": sessions}, ids[1], str(keys[1].id), {}
        )
        for tenant, workflow_id in zip(keys, ids, strict=True):
            async with sessions() as s:
                await bind_tenant(s, tenant.id)
                runs = list(
                    (
                        await s.scalars(
                            select(Execution).where(
                                Execution.workflow_id == uuid.UUID(workflow_id)
                            )
                        )
                    ).all()
                )
                assert [(r.tenant_id, r.status) for r in runs] == [
                    (tenant.id, "completed")
                ]
        assert await cleanup_stale_executions({"db_session_factory": sessions}) == 0
        async with sessions() as s:
            assert not await s.scalar(
                text(
                    "SELECT rolsuper OR rolbypassrls FROM pg_roles "
                    "WHERE rolname=current_user"
                )
            )
    finally:
        await close_redis()
        await engine.dispose()

"""Prove bootstrap and session boundaries with non-owner connections."""

import asyncio
import os
import secrets
import signal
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
    from arq.worker import create_worker
    from httpx import ASGITransport, AsyncClient

    from src.api import tenants, webhooks, workflows
    from src.api.middleware import auth
    from src.db.models import Execution
    from src.db.redis import close_redis
    from src.main import app
    from src.queue.tasks import dispatch_workflow
    from src.queue.worker import WorkerSettings
    from src.tenants.seed import seed_sample_workflows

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
        async with sessions() as s:
            sample = await register_tenant("seed", s)
            await s.commit()
        async with sessions() as s:
            assert await seed_sample_workflows(s, sample.id) == 1
            await s.commit()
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
            schedule = {
                "trigger_type": "cron",
                "trigger_config": {"cron_expression": "5 1 * * *"},
            }
            with monkeypatch.context() as patch:
                patch.setattr(settings, "max_cron_workflows", 2)
                assert (
                    await http.put(path, headers=headers, json=schedule)
                ).status_code == 409
                assert (await http.get(path, headers=headers)).json()[
                    "trigger_type"
                ] == "manual"
                extra = {**schedule, "name": "excess", "steps": rows[0]["steps"]}
                assert (
                    await http.post("/api/workflows", headers=headers, json=extra)
                ).status_code == 409
                assert (
                    await http.put(
                        "/api/workflows/" + ids[1],
                        headers=headers,
                        json={"description": "still active"},
                    )
                ).status_code == 200
                patch.setattr(settings, "max_cron_workflows", 3)
                assert (
                    await http.put(path, headers=headers, json=schedule)
                ).status_code == 200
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
            # Give two tenants separate physical connections to race for
            # the final slot. The earlier pool-reuse checks stay single-slot.
            racing = create_async_engine(
                engine.url,
                pool_size=2,
                max_overflow=0,
            )
            try:
                with monkeypatch.context() as patch:
                    patch.setattr(settings, "max_cron_workflows", 3)
                    patch.setattr(
                        workflows,
                        "async_session_factory",
                        async_sessionmaker(racing, expire_on_commit=False),
                    )
                    attempts = await asyncio.gather(
                        http.post("/api/workflows", headers=foreign, json=extra),
                        http.post("/api/workflows", headers=current, json=extra),
                    )
                    assert sorted(r.status_code for r in attempts) == [201, 409]
                    index = next(
                        i for i, r in enumerate(attempts) if r.status_code == 201
                    )
                    created_path = "/api/workflows/" + attempts[index].json()["id"]
                    assert (
                        await http.delete(
                            created_path, headers=[foreign, current][index]
                        )
                    ).status_code == 200
            finally:
                await racing.dispose()
            await _check_schedule_replacement(
                http, monkeypatch, sessions, current, foreign, keys[0].id, ids, extra
            )
            retired_id, backfilled = await _check_schedule_backfill(
                http, monkeypatch, current, foreign, ids, extra
            )
        scheduler = await cron.start_scheduler()
        try:
            assert {job.args[1] for job in scheduler.get_jobs()} == {
                str(k.id) for k in keys
            }
        finally:
            await cron.stop_scheduler()
        with monkeypatch.context() as patch:
            patch.setattr(settings, "max_cron_workflows", 1)
            scheduler = await cron.start_scheduler()
            try:
                async with sessions() as s:
                    await bind_tenant(s, keys[1].id)
                    excess = await s.get(Workflow, uuid.UUID(ids[1]))
                    await cron.add_cron_job(excess)
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    for target, owner in ((ids[1], current), (ids[0], foreign)):
                        changed = await client.put(
                            "/api/workflows/" + target,
                            headers=owner,
                            json={"description": "capacity check"},
                        )
                        assert changed.status_code == 200
                assert [job.args[0] for job in scheduler.get_jobs()] == [ids[0]]
            finally:
                await cron.stop_scheduler()
        # Run a real offline transformation once. The wrong tenant must
        # not be able to trigger the other tenant's scheduled workflow.
        await cron._execute_cron_workflow(ids[0], str(keys[1].id))
        await cron._execute_cron_workflow(ids[0], str(keys[0].id))
        monkeypatch.setattr(settings, "async_execution_enabled", True)
        assert await dispatch_workflow(
            ids[1], str(keys[1].id), cron.build_trigger_data()
        )
        worker = create_worker(
            WorkerSettings, burst=True, handle_signals=False, cron_jobs=[]
        )
        try:
            await worker.async_run()
            assert worker.jobs_complete == 2 and worker.jobs_failed == 0
        finally:
            # arq passes this value to its own cleanup callback. Windows
            # has no SIGUSR1. No OS signal is sent or handler installed.
            with monkeypatch.context() as patch:
                if not hasattr(signal, "SIGUSR1"):
                    patch.setattr(signal, "SIGUSR1", signal.SIGTERM, raising=False)
                await worker.close()
        async with sessions() as s:
            await bind_tenant(s, keys[1].id)
            retired_runs = list(
                await s.scalars(
                    select(Execution.status).where(
                        Execution.workflow_id == uuid.UUID(retired_id)
                    )
                )
            )
            assert (backfilled, retired_runs) == (True, [])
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


async def _check_schedule_replacement(
    http, monkeypatch, sessions, retiring_headers, new_headers, tenant_id, ids, schedule
):
    """Delay scheduler removal until a replacement has committed at capacity."""
    from src.api import workflows
    from src.db.models import Execution
    from src.db.tenant_scope import bind_tenant
    from src.triggers import cron

    base = "/api/workflows"
    schedule = {**schedule, "trigger_config": {"cron_expression": "1 1 29 2 *"}}
    with monkeypatch.context() as patch:
        patch.setattr(settings, "max_cron_workflows", len(ids) + 1)
        scheduler = await cron.start_scheduler()
        try:
            for deleting in (False, True):
                old = await http.post(base, headers=retiring_headers, json=schedule)
                assert old.status_code == 201
                old_id = old.json()["id"]
                old_path = f"{base}/{old_id}"
                assert scheduler.get_job(f"cron_{old_id}")
                if deleting:
                    inactive = await http.post(
                        base, headers=new_headers, json={**schedule, "is_active": False}
                    )
                    assert inactive.status_code == 201
                    pending_path = f"{base}/{inactive.json()['id']}"
                reached = asyncio.Event()
                resume = asyncio.Event()

                async def delay_removal(workflow_id):
                    if workflow_id == old_id:
                        reached.set()
                        await resume.wait()
                    await cron.remove_cron_job(workflow_id)

                with monkeypatch.context() as racing:
                    racing.setattr(workflows, "remove_cron_job", delay_removal)
                    retire = asyncio.create_task(
                        http.delete(old_path, headers=retiring_headers)
                        if deleting
                        else http.put(
                            old_path,
                            headers=retiring_headers,
                            json={"is_active": False},
                        )
                    )
                    try:
                        await asyncio.wait_for(reached.wait(), timeout=10)
                        if deleting:
                            new = await http.put(
                                pending_path,
                                headers=new_headers,
                                json={"is_active": True},
                            )
                            assert new.status_code == 200
                        else:
                            new = await http.post(
                                base, headers=new_headers, json=schedule
                            )
                            assert new.status_code == 201
                    finally:
                        resume.set()
                        assert (await retire).status_code == 200

                new_id = new.json()["id"]
                assert {job.args[0] for job in scheduler.get_jobs()} == {*ids, new_id}
                job = scheduler.get_job(f"cron_{new_id}")
                await job.func(*job.args)
                async with sessions() as session:
                    await bind_tenant(session, tenant_id)
                    statuses = await session.scalars(
                        select(Execution.status).where(
                            Execution.workflow_id == uuid.UUID(new_id)
                        )
                    )
                    assert list(statuses) == ["completed"]
                assert (
                    await http.delete(f"{base}/{new_id}", headers=new_headers)
                ).status_code == 200
                if not deleting:
                    assert (
                        await http.delete(old_path, headers=retiring_headers)
                    ).status_code == 200
        finally:
            await cron.stop_scheduler()


async def _check_schedule_backfill(
    http, monkeypatch, old_headers, headers, ids, schedule
):
    """Complete a reserved schedule while a retiring job is still in memory."""
    from src.api import workflows
    from src.triggers import cron

    base = "/api/workflows"
    schedule = {**schedule, "trigger_config": {"cron_expression": "1 1 29 2 *"}}

    async def create(owner, config):
        response = await http.post(base, headers=owner, json=config)
        assert response.status_code == 201
        return response.json()["id"]

    with monkeypatch.context() as patch:
        patch.setattr(settings, "max_cron_workflows", len(ids) + 2)
        scheduler = await cron.start_scheduler()
        try:
            pending = await create(headers, {**schedule, "trigger_config": {}})
            old = await create(old_headers, schedule)
            retiring = scheduler.get_job(f"cron_{old}")
            assert retiring and not scheduler.get_job(f"cron_{pending}")
            replacements = []

            async def before_removal(workflow_id):
                assert workflow_id == old
                replacements.append(await create(headers, schedule))
                assert len(scheduler.get_jobs()) == settings.max_cron_workflows
                response = await http.put(
                    f"{base}/{pending}",
                    headers=headers,
                    json={"trigger_config": schedule["trigger_config"]},
                )
                assert response.status_code == 200
                # A stale direct tick and a delayed queue delivery must both
                # see that the retirement has already committed.
                await retiring.func(*retiring.args)
                with monkeypatch.context() as queued:
                    queued.setattr(settings, "async_execution_enabled", True)
                    await retiring.func(*retiring.args)
                await cron.remove_cron_job(old)

            with monkeypatch.context() as handoff:
                handoff.setattr(workflows, "remove_cron_job", before_removal)
                result = await http.put(
                    f"{base}/{old}",
                    headers=old_headers,
                    json={"trigger_type": "manual"},
                )
                assert result.status_code == 200
            actual = {job.args[0] for job in scheduler.get_jobs()}
            for job_id in (pending, *replacements):
                assert (
                    await http.delete(f"{base}/{job_id}", headers=headers)
                ).status_code == 200
            return old, actual == {*ids, pending, *replacements}
        finally:
            await cron.stop_scheduler()

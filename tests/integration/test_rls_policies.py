"""Integration tests for Row-Level Security (RLS) policies.

Tests verify that RLS is enabled on all tables and that setting
app.current_tenant_id restricts row visibility per tenant.
Runs against the real local PostgreSQL test database.
"""

import uuid

import pytest

pytestmark = pytest.mark.integration


async def _create_tenant(conn, name: str = "Test Tenant") -> uuid.UUID:
    """Helper: insert a tenant and return its id."""
    tenant_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tenants (id, name, api_key_hash, api_key_prefix) "
        "VALUES ($1, $2, $3, $4)",
        tenant_id,
        name,
        f"hash_{tenant_id.hex[:8]}",
        f"pre_{tenant_id.hex[:8]}",
    )
    return tenant_id


async def _create_workflow(conn, tenant_id: uuid.UUID) -> uuid.UUID:
    """Helper: insert a workflow and return its id."""
    wf_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO workflows (id, tenant_id, name, trigger_type, steps) "
        "VALUES ($1, $2, $3, $4, $5)",
        wf_id,
        tenant_id,
        "Test Workflow",
        "webhook",
        "[]",
    )
    return wf_id


async def _create_execution(
    conn, tenant_id: uuid.UUID, workflow_id: uuid.UUID
) -> uuid.UUID:
    """Helper: insert an execution and return its id."""
    exec_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO executions (id, tenant_id, workflow_id) VALUES ($1, $2, $3)",
        exec_id,
        tenant_id,
        workflow_id,
    )
    return exec_id


class TestRLSEnabled:
    """Tests that RLS is enabled on all tables."""

    async def test_rls_enabled_on_tenants(self, migrated_db):
        """RLS is enabled on the tenants table."""
        async with migrated_db.acquire() as conn:
            result = await conn.fetchval(
                "SELECT rowsecurity FROM pg_tables "
                "WHERE tablename = 'tenants' AND schemaname = 'public'"
            )
        assert result is True

    async def test_rls_enabled_on_workflows(self, migrated_db):
        """RLS is enabled on the workflows table."""
        async with migrated_db.acquire() as conn:
            result = await conn.fetchval(
                "SELECT rowsecurity FROM pg_tables "
                "WHERE tablename = 'workflows' AND schemaname = 'public'"
            )
        assert result is True

    async def test_rls_enabled_on_executions(self, migrated_db):
        """RLS is enabled on the executions table."""
        async with migrated_db.acquire() as conn:
            result = await conn.fetchval(
                "SELECT rowsecurity FROM pg_tables "
                "WHERE tablename = 'executions' AND schemaname = 'public'"
            )
        assert result is True

    async def test_rls_enabled_on_step_executions(self, migrated_db):
        """RLS is enabled on the step_executions table."""
        async with migrated_db.acquire() as conn:
            result = await conn.fetchval(
                "SELECT rowsecurity FROM pg_tables "
                "WHERE tablename = 'step_executions' AND schemaname = 'public'"
            )
        assert result is True

    async def test_rls_enabled_on_execution_logs(self, migrated_db):
        """RLS is enabled on the execution_logs table."""
        async with migrated_db.acquire() as conn:
            result = await conn.fetchval(
                "SELECT rowsecurity FROM pg_tables "
                "WHERE tablename = 'execution_logs' AND schemaname = 'public'"
            )
        assert result is True

    async def test_rls_enabled_on_webhook_deliveries(self, migrated_db):
        """RLS is enabled on the webhook_deliveries table."""
        async with migrated_db.acquire() as conn:
            result = await conn.fetchval(
                "SELECT rowsecurity FROM pg_tables "
                "WHERE tablename = 'webhook_deliveries' AND schemaname = 'public'"
            )
        assert result is True


class TestRLSPoliciesExist:
    """Tests that RLS policies are created on all tables."""

    async def test_policy_exists_on_tenants(self, migrated_db):
        """An RLS policy exists on the tenants table."""
        async with migrated_db.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM pg_policies "
                "WHERE tablename = 'tenants' AND schemaname = 'public'"
            )
        assert count > 0

    async def test_policy_exists_on_workflows(self, migrated_db):
        """An RLS policy exists on the workflows table."""
        async with migrated_db.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM pg_policies "
                "WHERE tablename = 'workflows' AND schemaname = 'public'"
            )
        assert count > 0

    async def test_policy_exists_on_executions(self, migrated_db):
        """An RLS policy exists on the executions table."""
        async with migrated_db.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM pg_policies "
                "WHERE tablename = 'executions' AND schemaname = 'public'"
            )
        assert count > 0

    async def test_policy_exists_on_step_executions(self, migrated_db):
        """An RLS policy exists on the step_executions table."""
        async with migrated_db.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM pg_policies "
                "WHERE tablename = 'step_executions' AND schemaname = 'public'"
            )
        assert count > 0

    async def test_policy_exists_on_execution_logs(self, migrated_db):
        """An RLS policy exists on the execution_logs table."""
        async with migrated_db.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM pg_policies "
                "WHERE tablename = 'execution_logs' AND schemaname = 'public'"
            )
        assert count > 0

    async def test_policy_exists_on_webhook_deliveries(self, migrated_db):
        """An RLS policy exists on the webhook_deliveries table."""
        async with migrated_db.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM pg_policies "
                "WHERE tablename = 'webhook_deliveries' AND schemaname = 'public'"
            )
        assert count > 0


class TestRLSTenantIsolation:
    """Tests that RLS policies enforce tenant isolation.

    NOTE: RLS policies don't apply to superusers (like the postgres user).
    We need a non-superuser role to test isolation. The migration creates
    an 'app_user' role for this purpose.
    """

    async def test_rls_tenants_isolates_by_tenant_id(self, migrated_db):
        """Tenants table RLS restricts SELECT to matching tenant."""
        async with migrated_db.acquire() as conn:
            tenant_a = await _create_tenant(conn, "Tenant A")
            tenant_b = await _create_tenant(conn, "Tenant B")

            async with conn.transaction():
                await conn.execute("SET LOCAL ROLE app_user")
                await conn.execute(f"SET LOCAL app.current_tenant_id = '{tenant_a}'")
                rows = await conn.fetch("SELECT id FROM tenants")
            tenant_ids = {r["id"] for r in rows}
            assert tenant_a in tenant_ids
            assert tenant_b not in tenant_ids

    async def test_rls_workflows_isolates_by_tenant_id(self, migrated_db):
        """Workflows table RLS restricts SELECT to matching tenant."""
        async with migrated_db.acquire() as conn:
            tenant_a = await _create_tenant(conn, "Tenant A")
            tenant_b = await _create_tenant(conn, "Tenant B")
            wf_a = await _create_workflow(conn, tenant_a)
            wf_b = await _create_workflow(conn, tenant_b)

            async with conn.transaction():
                await conn.execute("SET LOCAL ROLE app_user")
                await conn.execute(f"SET LOCAL app.current_tenant_id = '{tenant_a}'")
                rows = await conn.fetch("SELECT id FROM workflows")
            workflow_ids = {r["id"] for r in rows}
            assert wf_a in workflow_ids
            assert wf_b not in workflow_ids

    async def test_rls_executions_isolates_by_tenant_id(self, migrated_db):
        """Executions table RLS restricts SELECT to matching tenant."""
        async with migrated_db.acquire() as conn:
            tenant_a = await _create_tenant(conn, "Tenant A")
            tenant_b = await _create_tenant(conn, "Tenant B")
            wf_a = await _create_workflow(conn, tenant_a)
            wf_b = await _create_workflow(conn, tenant_b)
            exec_a = await _create_execution(conn, tenant_a, wf_a)
            exec_b = await _create_execution(conn, tenant_b, wf_b)

            async with conn.transaction():
                await conn.execute("SET LOCAL ROLE app_user")
                await conn.execute(f"SET LOCAL app.current_tenant_id = '{tenant_a}'")
                rows = await conn.fetch("SELECT id FROM executions")
            exec_ids = {r["id"] for r in rows}
            assert exec_a in exec_ids
            assert exec_b not in exec_ids

"""Bind a tenant to a single application session, never to a pooled connection."""

from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from src.config import settings

_SET = text("SELECT set_config('app.current_tenant_id', :tenant, true)")


def _begin(session: Session, tx: SessionTransaction, connection: Connection) -> None:
    if not tx.nested:
        connection.execute(_SET, {"tenant": str(session.info["workflow_tenant"])})


async def bind_tenant(session: AsyncSession, tenant: UUID) -> None:
    if not settings.tenant_rls_enabled:
        return
    if not isinstance(tenant, UUID):
        raise ValueError("Tenant must be a UUID")
    existing = session.info.get("workflow_tenant")
    if existing is not None:
        if existing != tenant:
            raise RuntimeError("Cannot change tenant on an existing session")
        return
    session.info["workflow_tenant"] = tenant
    event.listen(session.sync_session, "after_begin", _begin)
    # Bootstrap queries can already have opened a transaction.
    if session.in_transaction():
        await session.execute(_SET, {"tenant": str(tenant)})


async def directory_ids(session: AsyncSession) -> list[UUID]:
    rows = await session.scalars(text("SELECT workflow_directory.tenant_ids()"))
    return list(rows)


async def verify_runtime(session: AsyncSession) -> None:
    """Reject a mismatched or privileged login before accepting workload."""
    safe = await session.scalar(
        text("""
        SELECT current_user = session_user AND current_user = 'workflow_runtime'
          AND NOT (rolsuper OR rolbypassrls OR rolcreaterole
                   OR rolcreatedb OR rolreplication)
          AND NOT EXISTS (SELECT 1 FROM pg_database
                          WHERE datname = current_database() AND datdba = r.oid)
          AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
          AND (SELECT count(*) = 6 FROM pg_class c
               WHERE c.relnamespace = 'public'::regnamespace
                 AND c.relname IN ('tenants','workflows','executions','step_executions',
                                   'execution_logs','webhook_deliveries')
                 AND c.relrowsecurity AND c.relowner <> r.oid)
          AND has_function_privilege('workflow_directory.by_prefix(text)', 'EXECUTE')
          AND has_function_privilege('workflow_directory.by_path(text)', 'EXECUTE')
          AND has_function_privilege(
              'workflow_directory.cron_slots(integer)', 'EXECUTE')
          AND has_function_privilege('workflow_directory.tenant_ids()', 'EXECUTE')
        FROM pg_roles r WHERE rolname = current_user
    """)
    )
    if not safe:
        raise RuntimeError("Workflow tenant isolation prerequisites are missing")

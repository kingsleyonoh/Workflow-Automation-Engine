# Workflow database isolation

The new path is opt-in. Keep the current API and worker settings until a staged rehearsal has verified both processes on the intended schema. Do not automatically apply this SQL on boot.

## Trust boundary

A dedicated PostgreSQL login named `workflow_runtime` serves the API and worker. It must have no administrative privileges, database or table ownership, inherited roles, or access to other service databases. Restrict connection privileges at the database boundary and check existing grants and PUBLIC defaults separately. No credentials belong in the repository.

The application is trusted to select a tenant. Transaction-local row security protects against accidentally omitted query filters. A compromised database login could set its own session variable. Do not expose SQL execution, the database login, or the job queue to users. Authentication still checks the entire key and account status. A prefix lookup returns only a candidate ID. The webhook lookup resolves an ID and the existing application signature and activation checks still run. The scheduler and cleanup processes enumerate tenant IDs, then open a new scoped session per tenant. The service can see those IDs. The directory owner cannot log in and has column-level read grants for routing only.

## Rehearsal and release

1. Preserve the current image digest, database backup, ACLs, policies and protected API and worker settings. Inspect grants on the legacy role. Fresh installs now create that legacy role without login. Changing the historical migration does not modify any existing installation.
2. In a dedicated PostgreSQL 16 cluster, provision the restricted login through the operator's credential store. Review `scripts/tenant-runtime.sql` before applying it as the database operator. It creates a cluster-wide directory role once and rejects unexpected ownership or policies. Do not reuse an unrelated role or run this script on a shared development database.
3. Test the same candidate image in isolation before using it for production. Use disposable PostgreSQL and Redis with identical application and test database URLs on high loopback ports. Run `tests/integration/test_runtime_scope.py` alone with `WORKFLOW_DISPOSABLE_CLUSTER=1`. This test creates roles, installs policies and uses synthetic data. Dispose of the entire cluster afterwards.
4. Configure both API and worker with the restricted login and `TENANT_RLS_ENABLED=true`. Keep schema migrations under a different identity. Verify API-key login, denied tenant crossover, key rotation, webhook isolation, queue processing, scheduler ownership, active schedule IDs and one execution per due time. Do not attach the rehearsal to a live queue.
5. On cutover, drain active tasks and avoid overlapping schedulers. Check that the new processes load every expected schedule and no unrelated tenant data. Recheck the next natural execution without replaying customer work. Stop on any missed schedule, extra execution or unresolved permission error.

## Rollback

Stop new consumers before restoring the prior API and worker together. Use a verified, still-valid prior connection and image pair with the old feature setting. Do not restore revoked secrets. Leave the additive directory objects in place until all dependencies are accounted for. To revert the database changes, restore the reviewed pre-change policies and grants and retire the new directory functions, policies and roles under the database operator. Do not downgrade unrelated application migrations or restore an old database over newer writes.

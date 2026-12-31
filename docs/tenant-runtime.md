# Workflow database isolation

The new path is opt-in. Keep the current API and worker settings until a staged rehearsal has verified both processes on the intended schema. Do not automatically apply this SQL on boot.

## Trust boundary

A dedicated PostgreSQL login named `workflow_runtime` serves the API and worker. It must have no administrative privileges, database or table ownership, inherited roles, or access to other service databases. Restrict connection privileges at the database boundary and check existing grants and PUBLIC defaults separately. No credentials belong in the repository.

The application is trusted to select a tenant. Transaction-local row security protects against accidentally omitted query filters. A compromised database login could set its own session variable. Do not expose SQL execution, the database login, or the job queue to users. Authentication still checks the entire key and account status. A prefix lookup returns only a candidate ID. The webhook lookup resolves an ID and the existing application signature and activation checks still run. The scheduler and cleanup processes enumerate tenant IDs, then open a new scoped session per tenant. The service can see those IDs. The directory owner cannot log in and has column-level read grants for routing only.

## Preflight

- Check the cluster for existing roles named `workflow_runtime` and `workflow_directory_reader`. Isolate staging from production. The directory role is created once. Stop on a collision, including a retry after a successful commit. The operator must be able to create and assume that role, change table policies and grant privileges. Verify current database ownership, PUBLIC defaults, cross-database access and legacy role membership independently.
- Count active cron definitions globally, including any missing an expression. Check all their expressions and IDs before moving. Keep the configured capacity consistent across API replicas. The restricted API serializes new schedule activations under PostgreSQL READ COMMITTED and returns HTTP 409 at capacity. It permits existing schedules to be edited and deactivated. Active definitions reserve a slot even before an expression is supplied. Edits check slot ownership using the same tenant and workflow ordering as startup. An admitted schedule takes its database slot even if the outgoing scheduler entry is still being removed. During this handoff the in-memory list can briefly exceed capacity. Check the final schedule IDs after pending changes finish. Out-of-band writes, older builds and lowering the cap can still leave excess jobs. On startup the oldest active definitions get slots first, with UUID as the tie-breaker. An overflow logs `cron_capacity_exceeded`. Excess jobs stay in the database and will miss runs. Restore sufficient capacity and restart the scheduler before proceeding. Never accept overflow in a rollout.
- Exercise a replacement at capacity and supply a missing expression during the same handoff. Confirm both callbacks are present after the retiring entry leaves. Change a scheduled workflow to manual and test a delayed tick both directly and through the queue. Both paths recheck active state, trigger type and the presence of an expression before starting the workflow. This does not cancel a run that already began. The worker leaves explicit replays and ordinary manual executions alone.
- Compare webhook latency under the same synthetic workload. Restricted requests perform a fresh routing lookup and a tenant-scoped read on each delivery. Keep the existing signature checks and avoid sharing cached workflow data across tenants.
- Use a separate short-lived migration process with the candidate image pinned by digest. Keep operator and migration credentials out of both service containers. Run any pending Alembic migrations first, then apply the reviewed one-time grants and check schema compatibility before switching either consumer. The legacy `scripts/deploy.sh` migrates inside the application, so its Python 3 preflight refuses restricted settings. It targets `docker-compose.prod.yml`. The shared VPS stack in `docker-compose.vps.yml` is separate and still needs a coordinated rollout plan.

## Database connection preflight

Run this read-only check from the intended Workflow database after provisioning the restricted role and before handing its credentials to either service. Require one row with both values true. A missing role returns no rows. The second check includes connectable template and maintenance databases and considers inherited grants and PUBLIC privileges.

```sql
SELECT has_database_privilege(r.oid, current_database(), 'CONNECT') AS can_connect_here,
       NOT EXISTS (
           SELECT 1 FROM pg_database d
           WHERE d.datallowconn AND d.datname <> current_database()
             AND has_database_privilege(r.oid, d.oid, 'CONNECT')
       ) AS denied_elsewhere
FROM pg_roles r WHERE r.rolname = 'workflow_runtime';
```

Repeat the check after changing cluster grants or creating another database. A direct revoke from one role cannot cancel a grant inherited through PUBLIC. Before changing shared defaults, inventory existing service and recovery logins, save database ACLs, preserve the explicit access each consumer requires, and test both allowed and denied connections on an isolated restore. Keep the previous service configuration available until the new login is verified.

## Rehearsal and release

1. Preserve the current image digest, database backup, ACLs, policies and protected API and worker settings. Inspect grants on the legacy role. Fresh installs now create that legacy role without login. Changing the historical migration does not modify any existing installation.
2. In a dedicated PostgreSQL 16 cluster, provision the restricted login through the operator's credential store. Review `scripts/tenant-runtime.sql` before applying it as the database operator. It creates a cluster-wide directory role once and rejects unexpected ownership or policies. Do not reuse an unrelated role or run this script on a shared development database.
3. Test the same candidate image in isolation before using it for production. Use disposable PostgreSQL and Redis with identical application and test database URLs on high loopback ports. Run `tests/integration/test_runtime_scope.py` alone with `WORKFLOW_DISPOSABLE_CLUSTER=1`. This test creates roles, installs policies and uses synthetic data. Dispose of the entire cluster afterwards.
4. Configure both API and worker with the restricted login and `TENANT_RLS_ENABLED=true`. Keep schema migrations under a different identity. Verify API-key login, denied tenant crossover, key rotation, webhook isolation, queue processing, scheduler ownership, active schedule IDs and one execution per due time. Do not attach the rehearsal to a live queue.
5. On cutover, drain active tasks and avoid overlapping schedulers. Check that the new processes load every expected schedule and no unrelated tenant data. Recheck the next natural execution without replaying customer work. Stop on any missed schedule, extra execution or unresolved permission error.

## Rollback

Stop new consumers before restoring the prior API and worker together. Use a verified, still-valid prior connection and image pair with the old feature setting. Do not restore revoked secrets. Leave the additive directory objects in place until all dependencies are accounted for. To revert the database changes, restore the reviewed pre-change policies and grants and retire the new directory functions, policies and roles under the database operator. Do not downgrade unrelated application migrations or restore an old database over newer writes.

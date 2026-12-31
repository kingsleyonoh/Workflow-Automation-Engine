-- One-time operator migration. The dedicated login must be provisioned
-- separately on the intended Workflow database. Never run as the app.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';
DO $guard$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'workflow_runtime'
    AND rolcanlogin AND NOT (rolsuper OR rolbypassrls OR rolcreaterole
                             OR rolcreatedb OR rolreplication))
    OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member = 'workflow_runtime'::regrole)
    OR EXISTS (SELECT 1 FROM pg_database WHERE datname=current_database()
               AND datdba='workflow_runtime'::regrole)
  THEN RAISE EXCEPTION 'Provision a dedicated restricted workflow_runtime first';
  END IF;
END $guard$;

CREATE ROLE workflow_directory_reader NOLOGIN NOINHERIT NOBYPASSRLS;
CREATE SCHEMA workflow_directory AUTHORIZATION workflow_directory_reader;
REVOKE ALL ON SCHEMA workflow_directory FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO workflow_runtime, workflow_directory_reader;
GRANT USAGE ON SCHEMA workflow_directory TO workflow_runtime;
GRANT SELECT (id, api_key_prefix) ON public.tenants TO workflow_directory_reader;
GRANT SELECT (tenant_id, webhook_path, is_active, trigger_type, created_at, id) ON public.workflows TO workflow_directory_reader;

-- Preserve row checks for every write. Treat both never-set and reset
-- transaction-local settings as unbound, including pooled connections.
DO $policies$
DECLARE
  tab text;
  tenant_column text;
BEGIN
  FOREACH tab IN ARRAY ARRAY['tenants','workflows','executions','step_executions',
                             'execution_logs','webhook_deliveries']
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid=format('public.%I',tab)::regclass
                   AND relrowsecurity AND relowner <> 'workflow_runtime'::regrole)
    THEN RAISE EXCEPTION 'Unsafe table ownership or missing RLS on %', tab; END IF;
    tenant_column := CASE WHEN tab='tenants' THEN 'id' ELSE 'tenant_id' END;
    EXECUTE format(
      $sql$ALTER POLICY tenant_isolation_policy ON public.%I
        USING (%I = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
        WITH CHECK (%I = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)$sql$,
      tab, tenant_column, tenant_column);
    IF EXISTS (SELECT 1 FROM pg_policy
               WHERE polrelid=format('public.%I',tab)::regclass
                 AND polname <> 'tenant_isolation_policy')
    THEN RAISE EXCEPTION 'Review unexpected policy on %', tab; END IF;
    EXECUTE format('GRANT SELECT, INSERT, UPDATE ON public.%I TO workflow_runtime', tab);
  END LOOP;
END $policies$;

GRANT DELETE ON public.workflows, public.execution_logs,
                public.webhook_deliveries TO workflow_runtime;

CREATE POLICY directory_tenants ON public.tenants FOR SELECT
  TO workflow_directory_reader USING (true);
CREATE POLICY directory_webhooks ON public.workflows FOR SELECT
  TO workflow_directory_reader USING (true);

SET LOCAL ROLE workflow_directory_reader;
CREATE FUNCTION workflow_directory.by_prefix(prefix text) RETURNS uuid
LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$ SELECT id FROM public.tenants WHERE api_key_prefix = $1 $$;
CREATE FUNCTION workflow_directory.by_path(path text) RETURNS uuid
LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$ SELECT tenant_id FROM public.workflows WHERE webhook_path = $1 $$;
CREATE FUNCTION workflow_directory.tenant_ids() RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$ SELECT id FROM public.tenants ORDER BY id $$;
-- One tenant ID per active schedule, in stable admission order. No job content.
CREATE FUNCTION workflow_directory.cron_slots(capacity integer) RETURNS SETOF uuid
LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$ SELECT tenant_id FROM public.workflows
      WHERE trigger_type = 'cron' AND is_active
      ORDER BY created_at, id LIMIT capacity $$;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA workflow_directory FROM PUBLIC;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA workflow_directory TO workflow_runtime;
RESET ROLE;
COMMIT;

\set ON_ERROR_STOP on
\if :{?allow_existing_public_grants}
\else
\set allow_existing_public_grants false
\endif

-- Run as a PostgreSQL administrator connected to the target SmartPlant database.
-- Supply password variables using psql -v; never put passwords in this file.
BEGIN;
SELECT format('CREATE ROLE smartplant_migrator LOGIN PASSWORD %L', :'migration_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smartplant_migrator')
\gexec
SELECT format('CREATE ROLE smartplant_api LOGIN PASSWORD %L', :'api_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smartplant_api')
\gexec
SELECT format('CREATE ROLE smartplant_worker LOGIN PASSWORD %L', :'worker_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smartplant_worker')
\gexec

ALTER ROLE smartplant_migrator LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
ALTER ROLE smartplant_api LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
ALTER ROLE smartplant_worker LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;

CREATE TEMP TABLE _smartplant_role_setup_state ON COMMIT DROP AS
SELECT pg_has_role(current_user, 'smartplant_migrator', 'MEMBER') AS had_migrator_membership,
       :'allow_existing_public_grants'::boolean AS allow_existing_public_grants;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles r
        WHERE r.rolname <> 'smartplant_api'
          AND pg_has_role('smartplant_api', r.rolname, 'MEMBER')
    ) OR EXISTS (
        SELECT 1 FROM pg_roles r
        WHERE r.rolname <> 'smartplant_worker'
          AND pg_has_role('smartplant_worker', r.rolname, 'MEMBER')
    ) OR EXISTS (
        SELECT 1 FROM pg_roles r
        WHERE r.rolname <> 'smartplant_migrator'
          AND pg_has_role('smartplant_migrator', r.rolname, 'MEMBER')
    ) THEN
        RAISE EXCEPTION 'SmartPlant roles must not inherit or SET ROLE to any other database role';
    END IF;
END
$$;

-- Do not silently break existing consumers that rely on grants to PUBLIC.
DO $$
DECLARE
    public_object_grants text;
    public_schema_grants text;
    allow_public_grants boolean;
BEGIN
    SELECT allow_existing_public_grants
    INTO STRICT allow_public_grants
    FROM _smartplant_role_setup_state;

    SELECT string_agg(format('%I.%I (%s)', n.nspname, c.relname, acl.privilege_type), ', ')
    INTO public_object_grants
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN LATERAL aclexplode(c.relacl) AS acl
    WHERE n.nspname = 'public'
      AND c.relkind IN ('r', 'p', 'S', 'v', 'm', 'f')
      AND acl.grantee = 0
      AND NOT EXISTS (
          SELECT 1 FROM pg_depend extension_member
          WHERE extension_member.classid = 'pg_class'::regclass
            AND extension_member.objid = c.oid
            AND extension_member.refclassid = 'pg_extension'::regclass
            AND extension_member.deptype = 'e'
      );

    SELECT string_agg(format('%I (%s)', n.nspname, acl.privilege_type), ', ')
    INTO public_schema_grants
    FROM pg_namespace n
    CROSS JOIN LATERAL aclexplode(n.nspacl) AS acl
    WHERE n.nspname = 'public'
      AND acl.grantee = 0
      AND acl.privilege_type = 'CREATE';

    IF public_schema_grants IS NOT NULL THEN
        RAISE EXCEPTION
            'PUBLIC CREATE exists on the public schema (%). Review and revoke it before running role provisioning.',
            public_schema_grants;
    END IF;
    IF public_object_grants IS NOT NULL AND NOT allow_public_grants THEN
        RAISE EXCEPTION
            'PUBLIC grants exist on non-extension public relations (%). Review consumers, then rerun with allow_existing_public_grants=true only if retaining them is intended.',
            public_object_grants;
    ELSIF public_object_grants IS NOT NULL THEN
        RAISE NOTICE 'Retaining reviewed PUBLIC grants on non-extension public relations: %', public_object_grants;
    END IF;
END
$$;

SELECT format('GRANT CONNECT ON DATABASE %I TO smartplant_migrator, smartplant_api, smartplant_worker', current_database())
\gexec
SELECT format('GRANT smartplant_migrator TO %I', current_user)
WHERE NOT (SELECT had_migrator_membership FROM _smartplant_role_setup_state)
\gexec
GRANT USAGE, CREATE ON SCHEMA public TO smartplant_migrator;
GRANT USAGE ON SCHEMA public TO smartplant_api, smartplant_worker;

-- Transfer existing application objects on upgrade from the legacy postgres owner.
SELECT format('ALTER TABLE %I.%I OWNER TO smartplant_migrator', schemaname, tablename)
FROM pg_tables t
WHERE schemaname = 'public'
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend extension_member
      WHERE extension_member.classid = 'pg_class'::regclass
        AND extension_member.objid = (
            SELECT c.oid FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = t.schemaname AND c.relname = t.tablename
        )
        AND extension_member.refclassid = 'pg_extension'::regclass
        AND extension_member.deptype = 'e'
  )
\gexec
SELECT format('ALTER SEQUENCE %I.%I OWNER TO smartplant_migrator', n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind = 'S'
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend extension_member
      WHERE extension_member.classid = 'pg_class'::regclass
        AND extension_member.objid = c.oid
        AND extension_member.refclassid = 'pg_extension'::regclass
        AND extension_member.deptype = 'e'
  )
\gexec

SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE %I.%I TO smartplant_api, smartplant_worker', n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend extension_member
      WHERE extension_member.classid = 'pg_class'::regclass
        AND extension_member.objid = c.oid
        AND extension_member.refclassid = 'pg_extension'::regclass
        AND extension_member.deptype = 'e'
  )
\gexec
SELECT format('GRANT USAGE, SELECT ON SEQUENCE %I.%I TO smartplant_api, smartplant_worker', n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind = 'S'
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend extension_member
      WHERE extension_member.classid = 'pg_class'::regclass
        AND extension_member.objid = c.oid
        AND extension_member.refclassid = 'pg_extension'::regclass
        AND extension_member.deptype = 'e'
  )
\gexec
ALTER DEFAULT PRIVILEGES FOR ROLE smartplant_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO smartplant_api, smartplant_worker;
ALTER DEFAULT PRIVILEGES FOR ROLE smartplant_migrator IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO smartplant_api, smartplant_worker;
ALTER DEFAULT PRIVILEGES FOR ROLE smartplant_migrator IN SCHEMA public
    REVOKE UPDATE ON SEQUENCES FROM smartplant_api, smartplant_worker;
SELECT format('REVOKE smartplant_migrator FROM %I', current_user)
WHERE NOT (SELECT had_migrator_membership FROM _smartplant_role_setup_state)
\gexec
COMMIT;

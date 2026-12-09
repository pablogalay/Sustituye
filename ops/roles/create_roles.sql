-- Phase 1C.0a - PostgreSQL roles of Sustituye (design v3, 6.2).
--
-- Run as the BOOTSTRAP SUPERUSER, connected to the application database, once per
-- cluster/database (idempotent: re-running it changes nothing and re-asserts attributes):
--
--     psql -v ON_ERROR_STOP=1 -d substitutions -f ops/roles/create_roles.sql
--
-- It contains NO passwords. Set them afterwards, interactively, with psql's \password
-- (it never echoes nor logs the password):
--
--     \password sustituye_migrator
--     \password sustituye_app
--     \password sustituye_diag
--     \password sustituye_backup
--
-- Then: transfer ownership to sustituye_migrator (ops/roles/generate_ownership_transfer.py),
-- migrate with sustituye_migrator, and apply ops/roles/grants_1c0.sql with sustituye_migrator.
--
-- Roles:
--   sustituye_migrator  Alembic only (one-off container). Owner of schema public and of every
--                       table, sequence and function. CREATE + TEMPORARY on the database
--                       (btree_gist is a trusted extension; migration 010 uses temp tables).
--   sustituye_app       FastAPI. Not superuser, owns nothing, inherits nothing, no DDL.
--                       Object privileges: ops/roles/grants_1c0.sql.
--   sustituye_diag      Read-only diagnostics (preflight, history_check). No access to
--                       password hashes nor e-mail addresses (column privileges, grants file).
--   sustituye_backup    pg_dump. Member of pg_read_all_data (reads everything, writes nothing).

\set ON_ERROR_STOP on

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sustituye_migrator') THEN
        CREATE ROLE sustituye_migrator LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sustituye_app') THEN
        CREATE ROLE sustituye_app LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sustituye_diag') THEN
        CREATE ROLE sustituye_diag LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sustituye_backup') THEN
        CREATE ROLE sustituye_backup LOGIN;
    END IF;
END $$;

-- Attributes are (re)asserted every time, so a role created by hand is corrected.
ALTER ROLE sustituye_migrator LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS NOREPLICATION INHERIT;
ALTER ROLE sustituye_app      LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS NOREPLICATION NOINHERIT;
ALTER ROLE sustituye_diag     LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS NOREPLICATION NOINHERIT CONNECTION LIMIT 2;
ALTER ROLE sustituye_backup   LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS NOREPLICATION INHERIT;

-- Diagnostics: read-only by default and bounded. NOT a barrier (a session can change them):
-- the barrier is having no write privilege at all (grants_1c0.sql).
ALTER ROLE sustituye_diag SET default_transaction_read_only = on;
ALTER ROLE sustituye_diag SET statement_timeout = '60s';

-- Backups: read everything (PostgreSQL 14+ predefined role). No write privilege.
GRANT pg_read_all_data TO sustituye_backup;

-- The application role must not be a member of any role (startup check 2).
DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT g.rolname FROM pg_auth_members m
             JOIN pg_roles g ON g.oid = m.roleid JOIN pg_roles u ON u.oid = m.member
             WHERE u.rolname = 'sustituye_app'
    LOOP
        EXECUTE format('REVOKE %I FROM sustituye_app', r.rolname);
    END LOOP;
END $$;

-- Database level, for the database this script is run in.
DO $$
BEGIN
    -- Nobody creates schemas nor temporary objects by default (TEMPORARY is granted to
    -- PUBLIC by PostgreSQL): a temporary function could shadow another through search_path.
    EXECUTE format('REVOKE CREATE, TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO sustituye_migrator, sustituye_app, sustituye_diag, sustituye_backup', current_database());
    EXECUTE format('GRANT CREATE, TEMPORARY ON DATABASE %I TO sustituye_migrator', current_database());
END $$;

-- PostgreSQL 15+ no longer grants CREATE on public to PUBLIC in new databases; databases
-- created by older versions (or upgraded) may still have it.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

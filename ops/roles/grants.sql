-- Object privileges of the DEFINITIVE model (design v3, 6.3; Phase 1C.2, scheduler_runs of revision 016 and
-- school_closures of 017).
--
-- Run as sustituye_migrator (owner of every object) after EVERY migration and every
-- restore. Idempotent and self-correcting: it first revokes everything the application and
-- diagnostics roles hold on the objects of schema public, then grants the minimum.
--
--     psql -v ON_ERROR_STOP=1 -U sustituye_migrator -d substitutions -f ops/roles/grants.sql
--
-- It replaces ops/roles/grants_1c0.sql (Phase 1C.0a). Withdrawn from sustituye_app, and why:
--   * absences.substitute_teacher_id, hallway_posts.teacher_id and weight: a projection of
--     the live assignment, written only by the trigger of duty_assignments (015, SECURITY
--     DEFINER). A direct write is refused (42501).
--   * INSERT, UPDATE, DELETE on assignment_statistics: frozen (D-08); the load is v_teacher_load.
--   * DELETE on absences and hallway_posts: they are cancelled, never erased.
--
-- What sustituye_app NEVER gets: ownership, DDL (no CREATE on the schema nor the database, no
-- TEMPORARY), TRUNCATE, TRIGGER, REFERENCES, DELETE on anything with history, nor UPDATE of
-- the provenance columns (source, created_operation_id, generated_operation_id, generated_at,
-- academic_year_id, external_ref). Provenance is fixed by the INSERT.
--
-- POST /backup/import and POST /admin/reset-year (DELETE on every table, setval on the
-- sequences) get nothing: both refuse BEFORE writing as soon as an academic year exists, and
-- migration 010 always creates one.

\set ON_ERROR_STOP on

BEGIN;

-- 0. Start from nothing (self-correcting).
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM sustituye_app, sustituye_diag;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM sustituye_app, sustituye_diag;
-- Functions with the privileges of their owner: for nobody (they run as triggers). 015 already
-- revokes it; a dump restored without privileges gives PUBLIC its default EXECUTE back.
DO $$
DECLARE f regprocedure;
BEGIN
    FOR f IN SELECT p.oid::regprocedure FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.prosecdef
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, sustituye_app, sustituye_diag', f);
    END LOOP;
END $$;
DO $$
DECLARE r record;
BEGIN
    -- Column privileges survive a table-level REVOKE ALL: drop them explicitly.
    FOR r IN SELECT DISTINCT table_name, grantee FROM information_schema.column_privileges
             WHERE table_schema = 'public' AND grantee IN ('sustituye_app', 'sustituye_diag')
    LOOP
        EXECUTE format('REVOKE ALL (%s) ON public.%I FROM %I',
                       (SELECT string_agg(quote_ident(column_name), ', ') FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = r.table_name), r.table_name, r.grantee);
    END LOOP;
END $$;

GRANT USAGE ON SCHEMA public TO sustituye_app, sustituye_diag;

-- 1. Application role -------------------------------------------------------------------

-- Reads: every table and view (includes alembic_version, read by the startup check).
GRANT SELECT ON ALL TABLES IN SCHEMA public TO sustituye_app;

-- Teachers, groups and classrooms. DELETE /teachers answers 409 when the teacher has history
-- (RESTRICT foreign keys); assignment_statistics goes by its ON DELETE CASCADE.
GRANT INSERT, UPDATE, DELETE ON teachers TO sustituye_app;
GRANT INSERT, UPDATE ON class_groups, classrooms TO sustituye_app;

-- Sessions: protected by the trigger of migration 013 (AUD-01) once they have history.
GRANT UPDATE ON timeslots TO sustituye_app;

-- Availability: PUT /availability deletes and re-inserts a teacher's rows.
GRANT INSERT, UPDATE, DELETE ON availability TO sustituye_app;

-- Absences: by columns. The projected column and academic_year_id are written by triggers;
-- source, created_operation_id, external_ref and replaces_absence_id only by the INSERT.
GRANT INSERT (date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, observations, created_at,
              status, source, external_ref, created_operation_id, replaces_absence_id) ON absences TO sustituye_app;
GRANT UPDATE (date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, observations,
              status, cancelled_operation_id) ON absences TO sustituye_app;

-- Corridor posts: created once per session; who holds them is in duty_assignments.
GRANT INSERT (date, timeslot_id, post, status, source, generated_operation_id, generated_at) ON hallway_posts TO sustituye_app;
GRANT UPDATE (status) ON hallway_posts TO sustituye_app;

-- Permanent history: append only, except the transitions of an assignment, which its guard
-- trigger decides, and the opening and closing of academic years (later phase).
GRANT INSERT ON operations, record_changes, load_adjustments TO sustituye_app;
GRANT INSERT, UPDATE ON duty_assignments TO sustituye_app;
GRANT UPDATE ON academic_years TO sustituye_app;

-- Notification audit trail, and idempotency keys (claim, complete, 30-day cleanup).
GRANT INSERT ON email_logs TO sustituye_app;
GRANT INSERT, UPDATE, DELETE ON idempotency_keys TO sustituye_app;

-- Executions of the scheduled jobs (016): opened RUNNING, closed by the same job.
GRANT INSERT, UPDATE ON scheduler_runs TO sustituye_app;

-- Days without class (017): created, and withdrawn once; never edited nor deleted.
GRANT INSERT (date, reason, created_operation_id), UPDATE (cancelled_operation_id) ON school_closures TO sustituye_app;

-- Sequences: nextval (USAGE) and last_value for the version 2 export (SELECT, T9). Never
-- UPDATE: no setval.
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO sustituye_app;

-- 2. Diagnostics role: read everything except personal data -------------------------------
DO $$
DECLARE r record; hidden text[];
BEGIN
    FOR r IN SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm')
             AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
    LOOP
        hidden := CASE r.relname
            WHEN 'teachers' THEN ARRAY['password_hash', 'email']
            WHEN 'email_logs' THEN ARRAY['recipient_email', 'error_message']
            ELSE ARRAY[]::text[] END;
        IF cardinality(hidden) = 0 THEN
            EXECUTE format('GRANT SELECT ON public.%I TO sustituye_diag', r.relname);
        ELSE
            EXECUTE format('GRANT SELECT (%s) ON public.%I TO sustituye_diag',
                           (SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position)
                            FROM information_schema.columns
                            WHERE table_schema = 'public' AND table_name = r.relname AND column_name <> ALL (hidden)),
                           r.relname);
        END IF;
    END LOOP;
END $$;

-- 3. Backup role: nothing per object (pg_read_all_data, create_roles.sql).

COMMIT;

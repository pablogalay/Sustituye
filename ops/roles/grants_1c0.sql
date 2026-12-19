-- Phase 1C.0a - TRANSITIONAL object privileges (approved 2026-12-08).
--
-- Run as sustituye_migrator (owner of every object) after EVERY migration and every
-- restore. Idempotent and self-correcting: it first revokes everything the application and
-- diagnostics roles hold on the objects of schema public, then grants the minimum.
--
--     psql -v ON_ERROR_STOP=1 -U sustituye_migrator -d substitutions -f ops/roles/grants_1c0.sql
--
-- TRANSITIONAL: these are the privileges the CURRENT code (before Phase 1C.2) needs. It
-- still writes the old columns (absences.substitute_teacher_id, hallway_posts.teacher_id and
-- weight) and assignment_statistics, and deleting a teacher deletes its availability,
-- statistics and corridor posts. Phase 1C.2 replaces this file with the final model of
-- design 6.3 (projection written only by SECURITY DEFINER functions, assignment_statistics
-- read-only, no DELETE on absences/hallway_posts) and adds startup check 5.
--
-- What sustituye_app NEVER gets here: ownership, DDL (no CREATE on the schema nor the
-- database, no TEMPORARY), TRUNCATE, TRIGGER, REFERENCES, any write on the history tables
-- (operations, record_changes, duty_assignments, load_adjustments, academic_years), write on
-- timeslots, or the history/provenance columns of absences and hallway_posts.
--
-- Deliberately NOT granted although some code path would use it:
--   * POST /backup/import and POST /admin/reset-year (DELETE on every table, setval on the
--     sequences): both refuse BEFORE writing as soon as an academic year exists, and
--     migration 010 always creates one; the API only starts at revision 012. Dead paths.
--   * DELETE on idempotency_keys: the 30-day cleanup task (D-10b) arrives in a later phase.

\set ON_ERROR_STOP on

BEGIN;

-- 0. Start from nothing (self-correcting).
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM sustituye_app, sustituye_diag;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM sustituye_app, sustituye_diag;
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

-- Reads: every table (includes alembic_version, read by the startup check).
GRANT SELECT ON ALL TABLES IN SCHEMA public TO sustituye_app;

-- Teachers: create/edit (POST/PUT /teachers) and delete (DELETE /teachers answers 409 when
-- the teacher has history: the RESTRICT foreign keys and triggers decide).
GRANT INSERT, UPDATE, DELETE ON teachers TO sustituye_app;

-- Groups and classrooms are created on the fly by the absence forms; never updated.
GRANT INSERT ON class_groups, classrooms TO sustituye_app;

-- Availability: PUT /availability deletes and re-inserts a teacher's rows; DELETE /teachers
-- deletes them. UPDATE (duty_type) is granted ONLY because assign_substitute() locks the
-- candidate rows with SELECT ... JOIN availability ... FOR UPDATE (app/services/assignment.py),
-- and PostgreSQL requires UPDATE on at least one column of every table a row lock covers.
-- The code never updates availability.
GRANT INSERT, DELETE ON availability TO sustituye_app;
GRANT UPDATE (duty_type) ON availability TO sustituye_app;

-- Old load counters, still written by the current assignment engine and deleted with a
-- teacher. Frozen (SELECT only) in Phase 1C.2 (D-08).
GRANT INSERT, UPDATE, DELETE ON assignment_statistics TO sustituye_app;

-- Absences: only the columns the current code writes. academic_year_id, status, source,
-- external_ref, created_operation_id, cancelled_operation_id and updated_at are written by
-- triggers (no privilege needed) or not yet by the application. DELETE: the current
-- DELETE /absences; the history trigger refuses LEGACY rows.
GRANT INSERT (date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, observations,
              substitute_teacher_id, created_at) ON absences TO sustituye_app;
GRANT UPDATE (date, timeslot_id, class_group_id, classroom_id, task_left, observations, substitute_teacher_id)
    ON absences TO sustituye_app;
GRANT DELETE ON absences TO sustituye_app;

-- Corridor posts: created per session, staffed by updating teacher_id/weight. DELETE only
-- for DELETE /teachers (the trigger refuses deleting a post; without the privilege the
-- endpoint would answer 500 instead of 409). Not: source, generated_operation_id,
-- generated_at, academic_year_id, status.
GRANT INSERT (date, timeslot_id, post, teacher_id, weight) ON hallway_posts TO sustituye_app;
GRANT UPDATE (teacher_id, weight) ON hallway_posts TO sustituye_app;
GRANT DELETE ON hallway_posts TO sustituye_app;

-- Notification audit trail.
GRANT INSERT ON email_logs TO sustituye_app;

-- Idempotency (migration 012): claim (INSERT) and complete (UPDATE).
GRANT INSERT, UPDATE ON idempotency_keys TO sustituye_app;

-- Sequences of the tables it inserts into: nextval only.
DO $$
DECLARE t text; s text;
BEGIN
    FOREACH t IN ARRAY ARRAY['teachers', 'class_groups', 'classrooms', 'availability', 'absences',
                             'hallway_posts', 'email_logs', 'idempotency_keys']
    LOOP
        s := pg_get_serial_sequence(format('public.%I', t), 'id');
        IF s IS NULL THEN RAISE EXCEPTION 'grants_1c0: table % has no serial id sequence', t; END IF;
        EXECUTE format('GRANT USAGE ON SEQUENCE %s TO sustituye_app', s);
    END LOOP;
END $$;

-- Sequences of the tables it does NOT insert into: solo lectura de last_value para la
-- exportación v2 (T9); sin USAGE ni UPDATE: no puede nextval ni setval.
-- (timeslots_id_seq, academic_years_id_seq, operations_id_seq, record_changes_id_seq,
-- duty_assignments_id_seq, load_adjustments_id_seq; read through the pg_sequences view.)
DO $$
DECLARE t text; s text;
BEGIN
    FOREACH t IN ARRAY ARRAY['timeslots', 'academic_years', 'operations', 'record_changes',
                             'duty_assignments', 'load_adjustments']
    LOOP
        s := pg_get_serial_sequence(format('public.%I', t), 'id');
        IF s IS NULL THEN RAISE EXCEPTION 'grants_1c0: table % has no serial id sequence', t; END IF;
        EXECUTE format('GRANT SELECT ON SEQUENCE %s TO sustituye_app', s);
    END LOOP;
END $$;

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

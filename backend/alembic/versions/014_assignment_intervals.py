"""assignment intervals: session times on duty assignments (Phase 1C.1)

Design v3.1, sections 1.5 and 3.6. It does not edit migrations 009 to 013: the functions they
created are replaced from here with CREATE OR REPLACE, and the downgrade puts back their
previous text, taken from the files of those migrations (never retyped), and their
``search_path`` setting (AUD-07, 013).

1. duty_assignments.session_start / session_end (time). A BEFORE INSERT trigger copies them
   from the assignment's timeslot and ignores whatever the client sends.
2. Backfill of the existing rows WITHOUT disabling any trigger: the transition guard of 009
   (as 013 left it) is replaced first by a version that admits ONE update of those two
   columns from NULL to exactly the times of the row's session, with nothing else changed.
   Afterwards both columns are NOT NULL and part of the guard's identity tuple (immutable).
   The timeslot of a referenced row cannot change (AUD-01, 013), so the copy stays true.
3. D-14 (013): the closing rule reads the assignment's own session_end instead of looking
   the session up in timeslots, as 013 announced.
4. ex_duty_assignments_real_time (design 1.5, 3.1 "new against new"): no teacher holds two
   occupying (ASSIGNED/COMPLETED) assignments whose real intervals overlap,
   tsrange(session_date + session_start, session_date + session_end, '[)'), so consecutive
   sessions do not collide. LEGACY rows are left out of it on purpose: the double activities
   kept as history overlap, and ADD CONSTRAINT validates the existing rows. Deferred to the
   COMMIT, like ex_duty_assignments_teacher_session (009), which stays unchanged.

Pending trigger events: the backfill UPDATE queues the deferred re-checks of
ex_duty_assignments_teacher_session, and PostgreSQL refuses ALTER TABLE on a table with
pending events in the same transaction (Alembic runs every migration in one). As 010 does,
that constraint is checked at once (IMMEDIATE) and set back to DEFERRED before altering it.

Privileges: none. ops/roles/grants_1c0.sql grants sustituye_diag SELECT on the whole table
and sustituye_backup reads through pg_read_all_data, so the new columns are covered;
sustituye_app keeps no write privilege on duty_assignments (R-05).

Downgrade: always possible. The columns are copies of timeslots; nothing is lost and the
next upgrade rebuilds them identically.

Revision ID: 014_assignment_intervals
Revises: 013_guard_hardening
Create Date: 2026-12-28
"""
import importlib.util
from pathlib import Path

from alembic import op

revision = '014_assignment_intervals'
down_revision = '013_guard_hardening'
branch_labels = None
depends_on = None

PIN = 'SET search_path = pg_catalog, public'


def _migration(file_name: str):
    """The module of an earlier migration file, loaded by path (its name starts with a digit)."""
    path = Path(__file__).with_name(file_name)
    spec = importlib.util.spec_from_file_location(f'_sustituye_{path.stem}', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _replace_once(source: str, old: str, new: str) -> str:
    if source.count(old) != 1:
        raise RuntimeError(f'014_assignment_intervals: expected exactly one occurrence of {old[:60]!r} in the original function text')
    return source.replace(old, new)


_M013 = _migration('013_guard_hardening.py')

# ------------------------------------------------------------------ the transition guard
# 013's text, exactly as 013 created it: the downgrade target.
GUARD_013 = _M013.guard_sql(_M013.GUARD_DECLARE, _M013.GUARD_RULES)

GUARD_FILL = r"""    -- 014: until its session times are filled, a row admits only the one-time fill (NULL -> the
    -- times of its session in timeslots) with nothing else changed. They are NOT NULL afterwards.
    IF OLD.session_start IS NULL OR OLD.session_end IS NULL THEN
        SELECT t.start_time, t.end_time INTO slot_start, slot_end FROM public.timeslots t WHERE t.id = OLD.timeslot_id;
        filled := NEW;
        filled.session_start := OLD.session_start;
        filled.session_end := OLD.session_end;
        IF filled IS NOT DISTINCT FROM OLD AND NEW.session_start IS NOT DISTINCT FROM slot_start AND NEW.session_end IS NOT DISTINCT FROM slot_end THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'duty assignment %: only the one-time fill of session_start/session_end with the times of session % is allowed', OLD.id, OLD.timeslot_id
            USING ERRCODE = 'restrict_violation';
    END IF;

    -- UPDATE
"""


def _guard_014(guard_013: str) -> str:
    text = guard_013
    text = _replace_once(text, ' session_ends_at timestamptz;',
                         ' session_ends_at timestamptz; filled duty_assignments%ROWTYPE; slot_start time; slot_end time;')
    text = _replace_once(text, '    -- UPDATE\n', GUARD_FILL)
    text = _replace_once(text, 'NEW.opened_operation_id, NEW.assigned_at, NEW.replaces_assignment_id)',
                         'NEW.opened_operation_id, NEW.assigned_at, NEW.replaces_assignment_id,\n        NEW.session_start, NEW.session_end)')
    text = _replace_once(text, 'OLD.opened_operation_id, OLD.assigned_at, OLD.replaces_assignment_id)',
                         'OLD.opened_operation_id, OLD.assigned_at, OLD.replaces_assignment_id,\n        OLD.session_start, OLD.session_end)')
    text = _replace_once(text, '        -- 013 (D-14): by the clock, not by the status. 014 adds duty_assignments.session_end and must use it here.\n',
                         '        -- 013 (D-14): by the clock, not by the status; 014: from the assignment\'s own session_end.\n')
    text = _replace_once(text, """            SELECT (OLD.session_date + t.end_time) AT TIME ZONE 'Europe/Madrid' INTO session_ends_at
              FROM public.timeslots t WHERE t.id = OLD.timeslot_id;
""", """            session_ends_at := (OLD.session_date + OLD.session_end) AT TIME ZONE 'Europe/Madrid';
""")
    return text


GUARD_014 = _guard_014(GUARD_013)

# ------------------------------------------------------------------ session times
SESSION_TIMES_SQL = r"""
ALTER TABLE duty_assignments ADD COLUMN session_start time, ADD COLUMN session_end time;

-- Whatever the client sends, the times are those of the assignment's session.
CREATE FUNCTION public.duty_assignment_session_times() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    SELECT t.start_time, t.end_time INTO NEW.session_start, NEW.session_end FROM public.timeslots t WHERE t.id = NEW.timeslot_id;
    RETURN NEW;
END $$;

CREATE TRIGGER trg_duty_assignments_session_times BEFORE INSERT ON duty_assignments
    FOR EACH ROW EXECUTE FUNCTION public.duty_assignment_session_times();
"""

FILL_SQL = r"""
UPDATE duty_assignments d SET session_start = t.start_time, session_end = t.end_time FROM timeslots t WHERE t.id = d.timeslot_id;
SET CONSTRAINTS ex_duty_assignments_teacher_session IMMEDIATE;
SET CONSTRAINTS ex_duty_assignments_teacher_session DEFERRED;
ALTER TABLE duty_assignments ALTER COLUMN session_start SET NOT NULL, ALTER COLUMN session_end SET NOT NULL;
"""

REAL_TIME_SQL = r"""
ALTER TABLE duty_assignments ADD CONSTRAINT ex_duty_assignments_real_time EXCLUDE USING gist
    (teacher_id WITH =, tsrange(session_date + session_start, session_date + session_end, '[)') WITH &&)
    WHERE (status IN ('ASSIGNED','COMPLETED') AND mode <> 'LEGACY') DEFERRABLE INITIALLY DEFERRED;
"""

DROP_REAL_TIME_SQL = 'ALTER TABLE duty_assignments DROP CONSTRAINT ex_duty_assignments_real_time;'

DROP_SESSION_TIMES_SQL = r"""
DROP TRIGGER trg_duty_assignments_session_times ON duty_assignments;
DROP FUNCTION public.duty_assignment_session_times();
ALTER TABLE duty_assignments DROP COLUMN session_end, DROP COLUMN session_start;
"""


def upgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute('SET CONSTRAINTS ex_duty_assignments_teacher_session IMMEDIATE')  # no event left by an earlier migration of this run
    op.execute('SET CONSTRAINTS ex_duty_assignments_teacher_session DEFERRED')
    op.execute(SESSION_TIMES_SQL)
    op.execute(GUARD_014)
    op.execute(f'ALTER FUNCTION public.history_guard_assignment() {PIN}')  # CREATE OR REPLACE drops the setting
    op.execute(FILL_SQL)
    op.execute(REAL_TIME_SQL)


def downgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute(DROP_REAL_TIME_SQL)
    op.execute(GUARD_013)
    op.execute(f'ALTER FUNCTION public.history_guard_assignment() {PIN}')
    op.execute(DROP_SESSION_TIMES_SQL)

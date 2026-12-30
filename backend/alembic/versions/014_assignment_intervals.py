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
5. duty_assignment_real_time_check() (design 3.6): deferred constraint trigger AFTER INSERT.
   At COMMIT it re-reads the row by id (never NEW, 3.2); if it no longer occupies, nothing to
   check. Otherwise it takes the date lock of 011 (temporal_lock_date, the key of
   lock_sessions) and looks, with real overlap of [session_start, session_end), for (a) other
   occupying assignments of the teacher, LEGACY included, and (b) absences of the teacher that
   are not cancelled. A conflict raises temporal_raise_conflict: 23P01, constraint
   ex_teacher_real_time, already answered as 409 by the API. INSERT only: no transition turns
   a non-occupying row into an occupying one and the commitment columns are immutable (009).
6. Branch ABSENT of temporal_check_absence (011, design 3.1): an absence that is new, moved
   or reactivated is also checked against the occupying assignments of duty_assignments
   (LEGACY included), after the check of 011 on the old columns, which is kept: until 1C.2
   the application still writes only those columns (decision DT-03 of report 028).
   temporal_assignment_conflicts() is the search shared by 5 and 6.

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


_M011 = _migration('011_temporal_guards.py')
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

# ------------------------------------------------------------------ branch ABSENT of 011
def _function_of_011(name: str) -> str:
    """The CREATE FUNCTION statement of 011 for ``name``, verbatim, as CREATE OR REPLACE."""
    start = _M011.UPGRADE_SQL.index(f'CREATE FUNCTION public.{name}()')
    end = _M011.UPGRADE_SQL.index('END $$;', start) + len('END $$;')
    return 'CREATE OR REPLACE' + _M011.UPGRADE_SQL[start + len('CREATE'):end] + '\n'


# 011's text, the downgrade target (013 only added the search_path setting, put back too).
CHECK_ABSENCE_011 = _function_of_011('temporal_check_absence')

ABSENT_011 = """        IF FOUND THEN PERFORM public.temporal_raise_conflict(cur.absent_teacher_id, cur.date, 'absence', cur.id, c.kind, c.record_id, c.timeslot_id); END IF;
    END IF;
    RETURN NULL;
"""

ABSENT_014 = """        IF FOUND THEN PERFORM public.temporal_raise_conflict(cur.absent_teacher_id, cur.date, 'absence', cur.id, c.kind, c.record_id, c.timeslot_id); END IF;
        -- 014 (design 3.1): also the occupying assignments of duty_assignments, LEGACY included.
        SELECT * INTO c FROM public.temporal_assignment_conflicts(cur.absent_teacher_id, cur.date,
            (SELECT t.start_time FROM public.timeslots t WHERE t.id = cur.timeslot_id),
            (SELECT t.end_time FROM public.timeslots t WHERE t.id = cur.timeslot_id), NULL, false) LIMIT 1;
        IF FOUND THEN PERFORM public.temporal_raise_conflict(cur.absent_teacher_id, cur.date, 'absence', cur.id, c.kind, c.record_id, c.timeslot_id); END IF;
    END IF;
    RETURN NULL;
"""

CHECK_ABSENCE_014 = _replace_once(CHECK_ABSENCE_011, ABSENT_011, ABSENT_014)

# ------------------------------------------------------------------ real-time search and trigger 3.6
REAL_TIME_CHECK_SQL = r"""
-- Occupying assignments (LEGACY included) of a teacher on a date whose real interval overlaps
-- [p_start, p_end), except p_assignment; with p_absences, also the teacher's absences that are
-- not cancelled, by the real interval of their session. STABLE: it sees the snapshot of the
-- statement that calls it, taken after the date lock by the plpgsql callers (3.2).
CREATE FUNCTION public.temporal_assignment_conflicts(p_teacher integer, p_date date, p_start time, p_end time,
                                                     p_assignment integer, p_absences boolean)
RETURNS TABLE (kind text, record_id integer, timeslot_id integer)
    LANGUAGE sql STABLE SET search_path = pg_catalog, public AS $$
    SELECT 'ASSIGNMENT', d.id, d.timeslot_id FROM public.duty_assignments d
     WHERE d.teacher_id = p_teacher AND d.session_date = p_date AND d.status IN ('ASSIGNED','COMPLETED')
       AND d.session_start < p_end AND p_start < d.session_end AND d.id IS DISTINCT FROM p_assignment
    UNION ALL
    SELECT 'ABSENT', a.id, a.timeslot_id FROM public.absences a JOIN public.timeslots t ON t.id = a.timeslot_id
     WHERE p_absences AND a.absent_teacher_id = p_teacher AND a.date = p_date AND a.status IS DISTINCT FROM 'CANCELLED'
       AND t.start_time < p_end AND p_start < t.end_time
$$;

CREATE FUNCTION public.duty_assignment_real_time_check() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE cur public.duty_assignments%ROWTYPE; c record;
BEGIN
    -- Deferred: decide on the row as it is now, never on NEW (design 3.2).
    SELECT * INTO cur FROM public.duty_assignments WHERE id = NEW.id;
    IF NOT FOUND OR cur.status NOT IN ('ASSIGNED','COMPLETED') THEN RETURN NULL; END IF;
    PERFORM public.temporal_lock_date(cur.session_date);
    SELECT * INTO c FROM public.temporal_assignment_conflicts(cur.teacher_id, cur.session_date, cur.session_start, cur.session_end, cur.id, true) LIMIT 1;
    IF FOUND THEN
        PERFORM public.temporal_raise_conflict(cur.teacher_id, cur.session_date, 'assignment', cur.id, c.kind, c.record_id, c.timeslot_id);
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER trg_duty_assignments_real_time AFTER INSERT ON duty_assignments
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.duty_assignment_real_time_check();
"""

DROP_REAL_TIME_CHECK_SQL = r"""
DROP TRIGGER trg_duty_assignments_real_time ON duty_assignments;
DROP FUNCTION public.duty_assignment_real_time_check();
DROP FUNCTION public.temporal_assignment_conflicts(integer, date, time, time, integer, boolean);
"""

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
    op.execute(REAL_TIME_CHECK_SQL)
    op.execute(CHECK_ABSENCE_014)
    op.execute(f'ALTER FUNCTION public.temporal_check_absence() {PIN}')


def downgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute(CHECK_ABSENCE_011)
    op.execute(f'ALTER FUNCTION public.temporal_check_absence() {PIN}')
    op.execute(DROP_REAL_TIME_CHECK_SQL)
    op.execute(DROP_REAL_TIME_SQL)
    op.execute(GUARD_013)
    op.execute(f'ALTER FUNCTION public.history_guard_assignment() {PIN}')
    op.execute(DROP_SESSION_TIMES_SQL)

"""temporal guards: real school sessions and real-time teacher exclusivity (Phase 1B.1)

Protection added before Phase 1C. It does NOT read nor change any existing row: records
stored before it with an incompatible date/session (kept as LEGACY history) are only
re-checked when a later write changes their date, session or teacher.

1. timeslots: ``start_time < end_time`` and no two sessions of the same weekday overlap
   (half-open ``[start, end)``, so consecutive sessions 09:20/09:20 are fine). With it, on
   consistent data "same date and overlapping time" is the same as "same date and same
   timeslot", which is what the existing per-timeslot constraints assume.
2. absences / hallway_posts, BEFORE INSERT OR UPDATE OF date, timeslot_id: the date must
   be a weekday and fall on the timeslot's weekday. ERRCODE check_violation, constraint
   name ``ck_session_weekday``.
3. absences / hallway_posts, deferred constraint triggers (checked at COMMIT): the teacher
   written in the row (substitute, corridor holder, or absent teacher) has no other
   activity, nor absence, on that date whose session overlaps in real time. Absences
   overlap only with activities (two absences of the same teacher are not a conflict).
   Cancelled needs (status CANCELLED) are ignored; reactivating one re-checks it. ERRCODE exclusion_violation,
   constraint name ``ex_teacher_real_time``.

   Concurrency: before checking, the trigger takes the transaction-scoped advisory lock of
   the DATE (same key as app.services.locking.date_lock_key). Two transactions writing the
   same date are serialised at that point and, under READ COMMITTED (the default and the
   application's level), the second one's check runs with a snapshot taken after the first
   committed, so it sees the first one's rows. Under REPEATABLE READ the snapshot would be
   older, so the check refuses to run at that level; SERIALIZABLE is safe (SSI). The
   application takes the same date locks at the start of every write flow, so its flows
   are serialised earlier and never deadlock with the trigger. Deferred, so a flow may
   release and reassign inside one transaction (cascades) before the check.

Not covered here: duty_assignments (written from Phase 1C on) keeps
ex_duty_assignments_teacher_session, keyed by timeslot_id. With (1) and (2) that is
equivalent to real time for new data, but not against LEGACY rows stored with an
incompatible session; Phase 1C must extend the real-time check to it.

Every function is created in schema public explicitly, so a session search_path (such as
the rehearsal clock override) never decides where they live.

Revision ID: 011_temporal_guards
Revises: 010_history_backfill
Create Date: 2026-12-07
"""
from alembic import op

revision = '011_temporal_guards'
down_revision = '010_history_backfill'
branch_labels = None
depends_on = None

# Must match app.services.locking.DATE_LOCK_BASE (key = base + Python date.toordinal()).
DATE_LOCK_BASE = 7_311_000_000_000

UPGRADE_SQL = f"""
ALTER TABLE timeslots ADD CONSTRAINT ck_timeslots_interval CHECK (start_time < end_time);
ALTER TABLE timeslots ADD CONSTRAINT ex_timeslots_no_overlap EXCLUDE USING gist
    (weekday WITH =, tsrange(DATE '2000-01-03' + start_time, DATE '2000-01-03' + end_time, '[)') WITH &&);

-- English weekday name of a date, independent of lc_time (to_char 'Day' is not).
CREATE FUNCTION public.temporal_weekday_name(d date) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT (ARRAY['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'])[extract(isodow FROM d)::int]
$$;

CREATE FUNCTION public.temporal_check_session() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE slot_day text;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.date IS NOT DISTINCT FROM OLD.date AND NEW.timeslot_id IS NOT DISTINCT FROM OLD.timeslot_id THEN
        RETURN NEW;
    END IF;
    IF extract(isodow FROM NEW.date) > 5 THEN
        RAISE EXCEPTION '% %: date % is a % and there are no school sessions at weekends', TG_TABLE_NAME, NEW.id, NEW.date, public.temporal_weekday_name(NEW.date)
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_session_weekday';
    END IF;
    SELECT weekday INTO slot_day FROM public.timeslots WHERE id = NEW.timeslot_id;
    IF slot_day IS DISTINCT FROM public.temporal_weekday_name(NEW.date) THEN
        RAISE EXCEPTION '% %: date % is a % but session % belongs to %', TG_TABLE_NAME, NEW.id, NEW.date,
            public.temporal_weekday_name(NEW.date), NEW.timeslot_id, coalesce(slot_day, '(no session)')
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_session_weekday';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER trg_absences_session_weekday BEFORE INSERT OR UPDATE OF date, timeslot_id ON absences
    FOR EACH ROW EXECUTE FUNCTION public.temporal_check_session();
CREATE TRIGGER trg_hallway_posts_session_weekday BEFORE INSERT OR UPDATE OF date, timeslot_id ON hallway_posts
    FOR EACH ROW EXECUTE FUNCTION public.temporal_check_session();

-- Activities and absences of a teacher on a date whose session overlaps p_timeslot in real
-- time, excluding the row being checked. p_kind: SUBSTITUTION | HALLWAY | ABSENT.
CREATE FUNCTION public.temporal_teacher_conflicts(p_teacher integer, p_date date, p_timeslot integer, p_kind text, p_id integer)
RETURNS TABLE (kind text, record_id integer, timeslot_id integer) LANGUAGE sql STABLE AS $$
    WITH me AS (SELECT start_time, end_time FROM public.timeslots WHERE id = p_timeslot),
         overlapping AS (SELECT t.id FROM public.timeslots t, me WHERE t.start_time < me.end_time AND me.start_time < t.end_time)
    SELECT 'SUBSTITUTION', a.id, a.timeslot_id FROM public.absences a
     WHERE a.substitute_teacher_id = p_teacher AND a.date = p_date AND a.timeslot_id IN (SELECT id FROM overlapping)
       AND a.status IS DISTINCT FROM 'CANCELLED' AND NOT (p_kind = 'SUBSTITUTION' AND a.id = p_id)
    UNION ALL
    SELECT 'HALLWAY', h.id, h.timeslot_id FROM public.hallway_posts h
     WHERE h.teacher_id = p_teacher AND h.date = p_date AND h.timeslot_id IN (SELECT id FROM overlapping)
       AND h.status IS DISTINCT FROM 'CANCELLED' AND NOT (p_kind = 'HALLWAY' AND h.id = p_id)
    UNION ALL
    SELECT 'ABSENT', a.id, a.timeslot_id FROM public.absences a
     WHERE p_kind <> 'ABSENT' AND a.absent_teacher_id = p_teacher AND a.date = p_date AND a.timeslot_id IN (SELECT id FROM overlapping)
       AND a.status IS DISTINCT FROM 'CANCELLED'
$$;

CREATE FUNCTION public.temporal_lock_date(d date) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('transaction_isolation') = 'repeatable read' THEN
        RAISE EXCEPTION 'real-time exclusivity cannot be verified under REPEATABLE READ (its snapshot predates concurrent commits); use READ COMMITTED or SERIALIZABLE'
            USING ERRCODE = 'feature_not_supported';
    END IF;
    PERFORM pg_advisory_xact_lock({DATE_LOCK_BASE} + (d - DATE '0001-01-01') + 1);
END $$;

CREATE FUNCTION public.temporal_raise_conflict(p_teacher integer, p_date date, p_what text, p_id integer,
                                               c_kind text, c_id integer, c_slot integer) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'teacher % on %: % % overlaps in real time with % % (session %)', p_teacher, p_date, p_what, p_id, c_kind, c_id, c_slot
        USING ERRCODE = 'exclusion_violation', CONSTRAINT = 'ex_teacher_real_time';
END $$;

CREATE FUNCTION public.temporal_check_absence() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE cur public.absences%ROWTYPE; c record; moved boolean;
BEGIN
    -- Deferred: the row may have changed again (or been deleted) since this event.
    SELECT * INTO cur FROM public.absences WHERE id = NEW.id;
    IF NOT FOUND OR cur.status = 'CANCELLED' THEN RETURN NULL; END IF;
    -- Re-checked only when something that defines the commitment changed: a new row, a
    -- new date/session, or a need reactivated after being cancelled. Untouched LEGACY
    -- rows are never re-validated.
    IF TG_OP = 'INSERT' THEN moved := true;
    ELSE moved := cur.date IS DISTINCT FROM OLD.date OR cur.timeslot_id IS DISTINCT FROM OLD.timeslot_id
                  OR (OLD.status = 'CANCELLED' AND cur.status IS DISTINCT FROM 'CANCELLED');
    END IF;
    IF cur.substitute_teacher_id IS NOT NULL AND (moved OR cur.substitute_teacher_id IS DISTINCT FROM OLD.substitute_teacher_id) THEN
        PERFORM public.temporal_lock_date(cur.date);
        SELECT * INTO c FROM public.temporal_teacher_conflicts(cur.substitute_teacher_id, cur.date, cur.timeslot_id, 'SUBSTITUTION', cur.id) LIMIT 1;
        IF FOUND THEN PERFORM public.temporal_raise_conflict(cur.substitute_teacher_id, cur.date, 'substitution of absence', cur.id, c.kind, c.record_id, c.timeslot_id); END IF;
    END IF;
    IF moved OR cur.absent_teacher_id IS DISTINCT FROM OLD.absent_teacher_id THEN
        PERFORM public.temporal_lock_date(cur.date);
        SELECT * INTO c FROM public.temporal_teacher_conflicts(cur.absent_teacher_id, cur.date, cur.timeslot_id, 'ABSENT', cur.id) LIMIT 1;
        IF FOUND THEN PERFORM public.temporal_raise_conflict(cur.absent_teacher_id, cur.date, 'absence', cur.id, c.kind, c.record_id, c.timeslot_id); END IF;
    END IF;
    RETURN NULL;
END $$;

CREATE FUNCTION public.temporal_check_hallway_post() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE cur public.hallway_posts%ROWTYPE; c record; changed boolean;
BEGIN
    SELECT * INTO cur FROM public.hallway_posts WHERE id = NEW.id;
    IF NOT FOUND OR cur.status = 'CANCELLED' OR cur.teacher_id IS NULL THEN RETURN NULL; END IF;
    IF TG_OP = 'INSERT' THEN changed := true;
    ELSE changed := cur.teacher_id IS DISTINCT FROM OLD.teacher_id OR cur.date IS DISTINCT FROM OLD.date
                    OR cur.timeslot_id IS DISTINCT FROM OLD.timeslot_id OR (OLD.status = 'CANCELLED' AND cur.status IS DISTINCT FROM 'CANCELLED');
    END IF;
    IF changed THEN
        PERFORM public.temporal_lock_date(cur.date);
        SELECT * INTO c FROM public.temporal_teacher_conflicts(cur.teacher_id, cur.date, cur.timeslot_id, 'HALLWAY', cur.id) LIMIT 1;
        IF FOUND THEN PERFORM public.temporal_raise_conflict(cur.teacher_id, cur.date, 'corridor post', cur.id, c.kind, c.record_id, c.timeslot_id); END IF;
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER trg_absences_real_time AFTER INSERT OR UPDATE OF date, timeslot_id, substitute_teacher_id, absent_teacher_id, status
    ON absences DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.temporal_check_absence();
CREATE CONSTRAINT TRIGGER trg_hallway_posts_real_time AFTER INSERT OR UPDATE OF date, timeslot_id, teacher_id, status
    ON hallway_posts DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.temporal_check_hallway_post();
"""

DOWNGRADE_SQL = """
DROP TRIGGER trg_hallway_posts_real_time ON hallway_posts;
DROP TRIGGER trg_absences_real_time ON absences;
DROP TRIGGER trg_hallway_posts_session_weekday ON hallway_posts;
DROP TRIGGER trg_absences_session_weekday ON absences;
DROP FUNCTION public.temporal_check_hallway_post();
DROP FUNCTION public.temporal_check_absence();
DROP FUNCTION public.temporal_raise_conflict(integer, date, text, integer, text, integer, integer);
DROP FUNCTION public.temporal_lock_date(date);
DROP FUNCTION public.temporal_teacher_conflicts(integer, date, integer, text, integer);
DROP FUNCTION public.temporal_check_session();
DROP FUNCTION public.temporal_weekday_name(date);
ALTER TABLE timeslots DROP CONSTRAINT ex_timeslots_no_overlap;
ALTER TABLE timeslots DROP CONSTRAINT ck_timeslots_interval;
"""


def upgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute(UPGRADE_SQL)


def downgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute(DOWNGRADE_SQL)

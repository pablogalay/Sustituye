"""guard hardening: sessions, search_path, isolation and closing rules (Phase 1C.0b)

It does NOT change any stored row, and it does not edit migrations 009, 010, 011 or 012:
their functions are altered or replaced from here, and the downgrade leaves every function,
constraint and trigger exactly as 012 left them.

1. AUD-10: ``timeslots.weekday`` only accepts the five English names the application uses
   (app/services/sessions.py WEEKDAYS). Existing rows are checked first: an invalid one
   aborts the migration with its id and value, and nothing is applied.
2. AUD-01 (decision T2): a session that is referenced by any table cannot change its
   weekday, start_time or end_time (SQLSTATE 23S01, constraint name
   ``trg_timeslots_protect_referenced``). 23S01 is our own code: class 23 (integrity
   constraint violation) with a subclass in the range the SQL standard leaves to
   implementations, so drivers still report an integrity error. A session nobody
   references can change, subject to ex_timeslots_no_overlap. Writing the same values is
   not a change.

   Concurrency: neither a row lock nor the foreign keys are enough. A record being inserted
   reads the weekday first (temporal_check_session) and locks the session row afterwards
   (foreign key), so both transactions could commit. A STATEMENT trigger therefore locks the
   referencing tables (SHARE ROW EXCLUSIVE: it waits for writers in progress and makes new
   ones wait, readers are unaffected) before any session row is locked, and only then the
   ROW trigger looks for references. Its queries need a snapshot taken after that wait, so
   the change is refused outside READ COMMITTED. No application route updates sessions.
   A future role allowed to do it will need, besides UPDATE on timeslots, a privilege that
   permits LOCK TABLE on those tables; without it the change fails (closed).
3. AUD-07: every function of schema public that is not part of an extension runs with
   ``search_path = pg_catalog, public``, so an object of the session's search_path can no
   longer impersonate pg_advisory_xact_lock(), now(), etc. The list is explicit.
   idempotency_check_completed (012) already had it and is left alone in both directions.
4. D-09 / design 4.1: temporal_lock_date() refuses SERIALIZABLE as it already refused
   REPEATABLE READ. READ COMMITTED is the only supported level.
5. Design 1.5: closing a LEGACY assignment as RELEASED, CANCELLED or ANNULLED requires an
   ADMIN CORRECTION operation with a reason. COMPLETED keeps the previous rules.
6. D-14: RELEASED and CANCELLED are only possible before the session ends, by the clock and
   not by the status: now() < (session_date + end) AT TIME ZONE 'Europe/Madrid'. now() is
   the start of the transaction. After the end only COMPLETED or ANNULLED remain. The end is
   read from ``timeslots``: duty_assignments.session_end does not exist until 014, which
   must replace this lookup. Rule 2 keeps that value stable while the assignment exists.

Note (AUD-08): the comment in 011 saying that to_char(..., 'Day') depends on lc_time is
wrong; only the TM prefix makes it depend on it. 011 is already applied and is not edited.

Privileges: no table, role or grant changes (ops/roles/grants_1c0.sql stays as it is).

Downgrade: always possible; no row depends on these rules.

Revision ID: 013_guard_hardening
Revises: 012_idempotency_keys
Create Date: 2026-12-16
"""
from alembic import op
from sqlalchemy import text

revision = '013_guard_hardening'
down_revision = '012_idempotency_keys'
branch_labels = None
depends_on = None

WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')

# Functions of 009 and 011, all without search_path until now. Explicit on purpose.
FUNCTIONS_TO_PIN = (
    # 009_history_schema
    'public.history_reject_modification()',
    'public.history_check_record_change_entity()',
    'public.history_need_academic_year()',
    'public.history_touch_absence()',
    'public.history_reject_absence_delete()',
    'public.history_reject_provenance_change()',
    'public.history_reject_truncate()',
    'public.history_reject_hallway_post_delete()',
    'public.history_availability_defaults()',
    'public.history_guard_academic_year()',
    'public.history_reject_assignment_delete()',
    'public.history_guard_assignment()',
    # 011_temporal_guards
    'public.temporal_weekday_name(date)',
    'public.temporal_check_session()',
    'public.temporal_teacher_conflicts(integer, date, integer, text, integer)',
    'public.temporal_lock_date(date)',
    'public.temporal_raise_conflict(integer, date, text, integer, text, integer, integer)',
    'public.temporal_check_absence()',
    'public.temporal_check_hallway_post()',
)

TIMESLOTS_SQL = r"""
ALTER TABLE timeslots ADD CONSTRAINT ck_timeslots_weekday
    CHECK (weekday IN ('Monday','Tuesday','Wednesday','Thursday','Friday'));

-- Runs before any session row is locked (see "Concurrency" above).
CREATE FUNCTION public.timeslots_lock_references() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    IF current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
        RAISE EXCEPTION 'sessions cannot be changed under % (references committed meanwhile would not be seen); use READ COMMITTED',
            upper(current_setting('transaction_isolation')) USING ERRCODE = 'feature_not_supported';
    END IF;
    LOCK TABLE public.absences, public.hallway_posts, public.availability, public.duty_assignments,
               public.load_adjustments, public.assignment_statistics IN SHARE ROW EXCLUSIVE MODE;
    RETURN NULL;
END $$;

CREATE FUNCTION public.timeslots_protect_referenced() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE referenced_by text;
BEGIN
    referenced_by := concat_ws(', ',
        CASE WHEN EXISTS (SELECT 1 FROM public.absences WHERE timeslot_id = OLD.id) THEN 'absences' END,
        CASE WHEN EXISTS (SELECT 1 FROM public.hallway_posts WHERE timeslot_id = OLD.id) THEN 'hallway_posts' END,
        CASE WHEN EXISTS (SELECT 1 FROM public.availability WHERE timeslot_id = OLD.id) THEN 'availability' END,
        CASE WHEN EXISTS (SELECT 1 FROM public.duty_assignments WHERE timeslot_id = OLD.id) THEN 'duty_assignments' END,
        CASE WHEN EXISTS (SELECT 1 FROM public.load_adjustments WHERE timeslot_id = OLD.id) THEN 'load_adjustments' END,
        CASE WHEN EXISTS (SELECT 1 FROM public.assignment_statistics WHERE timeslot_id = OLD.id) THEN 'assignment_statistics' END);
    IF referenced_by <> '' THEN
        RAISE EXCEPTION 'session % is in use (%): its weekday, start_time and end_time cannot change', OLD.id, referenced_by
            USING ERRCODE = '23S01', CONSTRAINT = 'trg_timeslots_protect_referenced', TABLE = 'timeslots',
                  HINT = 'Create a new session instead of changing one that has records.';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER trg_timeslots_lock_references BEFORE UPDATE OF weekday, start_time, end_time ON timeslots
    FOR EACH STATEMENT EXECUTE FUNCTION public.timeslots_lock_references();
CREATE TRIGGER trg_timeslots_protect_referenced BEFORE UPDATE OF weekday, start_time, end_time ON timeslots
    FOR EACH ROW WHEN ((OLD.weekday, OLD.start_time, OLD.end_time) IS DISTINCT FROM (NEW.weekday, NEW.start_time, NEW.end_time))
    EXECUTE FUNCTION public.timeslots_protect_referenced();
"""

DROP_TIMESLOTS_SQL = """
DROP TRIGGER trg_timeslots_protect_referenced ON timeslots;
DROP TRIGGER trg_timeslots_lock_references ON timeslots;
DROP FUNCTION public.timeslots_protect_referenced();
DROP FUNCTION public.timeslots_lock_references();
ALTER TABLE timeslots DROP CONSTRAINT ck_timeslots_weekday;
"""

# 7311000000000 = app.services.locking.DATE_LOCK_BASE, as 011 wrote it in the database.
LOCK_DATE_SQL = r"""
CREATE OR REPLACE FUNCTION public.temporal_lock_date(d date) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
        RAISE EXCEPTION 'real-time exclusivity is not verified under %; use READ COMMITTED', upper(current_setting('transaction_isolation'))
            USING ERRCODE = 'feature_not_supported';
    END IF;
    PERFORM pg_advisory_xact_lock(7311000000000 + (d - DATE '0001-01-01') + 1);
END $$;
"""

LOCK_DATE_SQL_011 = r"""
CREATE OR REPLACE FUNCTION public.temporal_lock_date(d date) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('transaction_isolation') = 'repeatable read' THEN
        RAISE EXCEPTION 'real-time exclusivity cannot be verified under REPEATABLE READ (its snapshot predates concurrent commits); use READ COMMITTED or SERIALIZABLE'
            USING ERRCODE = 'feature_not_supported';
    END IF;
    PERFORM pg_advisory_xact_lock(7311000000000 + (d - DATE '0001-01-01') + 1);
END $$;
"""

# The function of 009, verbatim, plus two markers: empty they give back 009's text
# (downgrade); filled in, the new one (upgrade). Everything else is the same in both.
GUARD_TEMPLATE = r"""
CREATE OR REPLACE FUNCTION public.history_guard_assignment() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE o operations%ROWTYPE; c operations%ROWTYPE; r duty_assignments%ROWTYPE; need_status text; absent integer;@013-DECLARE@
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT * INTO o FROM operations WHERE id = NEW.opened_operation_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'opening operation % does not exist', NEW.opened_operation_id USING ERRCODE = 'foreign_key_violation';
        END IF;
        IF NEW.mode = 'LEGACY' OR o.actor_type = 'LEGACY' THEN
            RAISE EXCEPTION 'LEGACY assignments can only be created by the history migration' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.status <> 'ASSIGNED' THEN
            RAISE EXCEPTION 'a new assignment must start ASSIGNED (got %)', NEW.status USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.mode IN ('MANUAL','CORRECTION') AND o.actor_type <> 'ADMIN' THEN
            RAISE EXCEPTION '% assignments require an ADMIN operation', NEW.mode USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.mode = 'CORRECTION' AND o.kind <> 'CORRECTION' THEN
            RAISE EXCEPTION 'CORRECTION assignments require a CORRECTION operation' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.mode = 'CASCADE' AND NEW.replaces_assignment_id IS NULL THEN
            RAISE EXCEPTION 'a CASCADE assignment must reference the assignment it replaces' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.replaces_assignment_id IS NOT NULL THEN
            SELECT * INTO r FROM duty_assignments WHERE id = NEW.replaces_assignment_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'replaced assignment % does not exist', NEW.replaces_assignment_id USING ERRCODE = 'foreign_key_violation';
            END IF;
            IF r.activity_type <> NEW.activity_type OR r.absence_id IS DISTINCT FROM NEW.absence_id OR r.hallway_post_id IS DISTINCT FROM NEW.hallway_post_id THEN
                RAISE EXCEPTION 'assignment % can only replace an assignment of the same need', NEW.id USING ERRCODE = 'check_violation';
            END IF;
            IF r.status NOT IN ('RELEASED','ANNULLED') THEN
                RAISE EXCEPTION 'replaced assignment % must be RELEASED or ANNULLED first (is %)', r.id, r.status USING ERRCODE = 'check_violation';
            END IF;
        END IF;
        IF NEW.activity_type = 'SUBSTITUTION' THEN
            SELECT status, absent_teacher_id INTO need_status, absent FROM absences WHERE id = NEW.absence_id;
            IF absent = NEW.teacher_id THEN
                RAISE EXCEPTION 'teacher % cannot substitute their own absence', NEW.teacher_id USING ERRCODE = 'check_violation';
            END IF;
        ELSE
            SELECT status INTO need_status FROM hallway_posts WHERE id = NEW.hallway_post_id;
        END IF;
        IF need_status = 'CANCELLED' THEN
            RAISE EXCEPTION 'cannot assign a cancelled need' USING ERRCODE = 'check_violation';
        END IF;
        NEW.assigned_at := COALESCE(NEW.assigned_at, o.occurred_at);
        RETURN NEW;
    END IF;

    -- UPDATE
    IF (NEW.id, NEW.academic_year_id, NEW.activity_type, NEW.absence_id, NEW.hallway_post_id, NEW.session_date, NEW.timeslot_id,
        NEW.teacher_id, NEW.mode, NEW.availability_type, NEW.weight, NEW.opened_operation_id, NEW.assigned_at, NEW.replaces_assignment_id)
       IS DISTINCT FROM
       (OLD.id, OLD.academic_year_id, OLD.activity_type, OLD.absence_id, OLD.hallway_post_id, OLD.session_date, OLD.timeslot_id,
        OLD.teacher_id, OLD.mode, OLD.availability_type, OLD.weight, OLD.opened_operation_id, OLD.assigned_at, OLD.replaces_assignment_id) THEN
        RAISE EXCEPTION 'duty assignment %: identity columns are immutable', OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW IS NOT DISTINCT FROM OLD THEN RETURN NEW; END IF;

    IF OLD.status = 'ASSIGNED' AND NEW.status IN ('RELEASED','CANCELLED','COMPLETED','ANNULLED') THEN
        SELECT * INTO c FROM operations WHERE id = NEW.closed_operation_id;
        IF NOT FOUND OR c.actor_type = 'LEGACY' THEN
            RAISE EXCEPTION 'duty assignment %: closing requires a valid, non-legacy operation', OLD.id USING ERRCODE = 'check_violation';
        END IF;
        SELECT * INTO o FROM operations WHERE id = OLD.opened_operation_id;
        IF c.occurred_at < o.occurred_at THEN
            RAISE EXCEPTION 'duty assignment %: closing operation precedes the opening one', OLD.id USING ERRCODE = 'check_violation';
        END IF;
@013-RULES@        IF NEW.status = 'ANNULLED' AND (c.kind <> 'CORRECTION' OR c.actor_type <> 'ADMIN' OR NEW.annulled_operation_id IS DISTINCT FROM NEW.closed_operation_id) THEN
            RAISE EXCEPTION 'duty assignment %: annulment requires an ADMIN CORRECTION operation', OLD.id USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.confirmed_operation_id IS NOT NULL AND NOT EXISTS (
               SELECT 1 FROM operations WHERE id = NEW.confirmed_operation_id AND actor_type = 'ADMIN' AND kind IN ('COMPLETION_CONFIRM','CORRECTION')) THEN
            RAISE EXCEPTION 'duty assignment %: confirmation requires an ADMIN COMPLETION_CONFIRM operation', OLD.id USING ERRCODE = 'check_violation';
        END IF;
        -- also for LEGACY rows: any closing after the migration happens at a known time
        NEW.closed_at := COALESCE(NEW.closed_at, c.occurred_at);
        RETURN NEW;
    END IF;

    IF OLD.status = 'COMPLETED' AND NEW.status = 'ANNULLED'
       AND (NEW.closed_operation_id, NEW.closed_at, NEW.end_reason, NEW.completion_evidence, NEW.confirmed_operation_id)
           IS NOT DISTINCT FROM (OLD.closed_operation_id, OLD.closed_at, OLD.end_reason, OLD.completion_evidence, OLD.confirmed_operation_id) THEN
        IF NOT EXISTS (SELECT 1 FROM operations WHERE id = NEW.annulled_operation_id AND kind = 'CORRECTION' AND actor_type = 'ADMIN'
                       AND reason IS NOT NULL AND btrim(reason) <> '') THEN
            RAISE EXCEPTION 'duty assignment %: COMPLETED -> ANNULLED requires an ADMIN CORRECTION operation with a reason', OLD.id
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.status = 'COMPLETED' AND NEW.status = 'COMPLETED' AND OLD.confirmed_operation_id IS NULL
       AND NEW.completion_evidence = 'ADMIN_CONFIRMED'
       AND (NEW.closed_operation_id, NEW.closed_at, NEW.end_reason) IS NOT DISTINCT FROM (OLD.closed_operation_id, OLD.closed_at, OLD.end_reason) THEN
        IF NOT EXISTS (SELECT 1 FROM operations WHERE id = NEW.confirmed_operation_id AND actor_type = 'ADMIN' AND kind IN ('COMPLETION_CONFIRM','CORRECTION')) THEN
            RAISE EXCEPTION 'duty assignment %: confirmation requires an ADMIN COMPLETION_CONFIRM operation', OLD.id USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'duty assignment %: transition % -> % (or this change of closing data) is not allowed', OLD.id, OLD.status, NEW.status
        USING ERRCODE = 'check_violation';
END $$;
"""

GUARD_DECLARE = ' session_ends_at timestamptz;'

GUARD_RULES = r"""        -- 013: history recorded before the migration is only undone by an administrator's correction.
        IF OLD.mode = 'LEGACY' AND NEW.status IN ('RELEASED','CANCELLED','ANNULLED')
           AND (c.actor_type <> 'ADMIN' OR c.kind <> 'CORRECTION' OR c.reason IS NULL OR btrim(c.reason) = '') THEN
            RAISE EXCEPTION 'duty assignment %: closing a LEGACY assignment as % requires an ADMIN CORRECTION operation with a reason', OLD.id, NEW.status
                USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_duty_assignments_legacy_closing';
        END IF;
        -- 013 (D-14): by the clock, not by the status. 014 adds duty_assignments.session_end and must use it here.
        IF NEW.status IN ('RELEASED','CANCELLED') THEN
            SELECT (OLD.session_date + t.end_time) AT TIME ZONE 'Europe/Madrid' INTO session_ends_at
              FROM public.timeslots t WHERE t.id = OLD.timeslot_id;
            IF session_ends_at IS NULL OR now() >= session_ends_at THEN
                RAISE EXCEPTION 'duty assignment %: cannot be % once its session has ended (%); only COMPLETED or ANNULLED', OLD.id, NEW.status, session_ends_at
                    USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_duty_assignments_closing_time';
            END IF;
        END IF;
"""


def guard_sql(declare: str = '', rules: str = '') -> str:
    return GUARD_TEMPLATE.replace('@013-DECLARE@', declare).replace('@013-RULES@', rules)


class GuardHardeningMigrationError(RuntimeError):
    pass


def check_weekdays(bind) -> None:
    invalid = bind.execute(text('SELECT id, weekday FROM timeslots WHERE weekday <> ALL (:valid) ORDER BY id'), {'valid': list(WEEKDAYS)}).all()
    if invalid:
        raise GuardHardeningMigrationError(
            f'013_guard_hardening refused: {len(invalid)} row(s) of timeslots have a weekday that is not one of {", ".join(WEEKDAYS)}: '
            + ', '.join(f'id {row.id} = {row.weekday!r}' for row in invalid[:20])
            + '. Nothing was changed. Correct them explicitly and migrate again.')


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql': return
    check_weekdays(bind)
    op.execute(TIMESLOTS_SQL)
    op.execute(LOCK_DATE_SQL)
    op.execute(guard_sql(GUARD_DECLARE, GUARD_RULES))
    # After the replacements: CREATE OR REPLACE drops the settings of the function.
    for function in FUNCTIONS_TO_PIN:
        op.execute(f'ALTER FUNCTION {function} SET search_path = pg_catalog, public')


def downgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    for function in FUNCTIONS_TO_PIN:
        op.execute(f'ALTER FUNCTION {function} RESET search_path')
    op.execute(guard_sql())
    op.execute(LOCK_DATE_SQL_011)
    op.execute(DROP_TIMESLOTS_SQL)

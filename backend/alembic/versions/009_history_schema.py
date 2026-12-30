"""permanent history schema: academic years, operations, record changes, duty assignments,
load adjustments; history columns on absences, hallway posts and availability

Schema only: no existing row is modified here (010_history_backfill classifies the data).
New columns on existing tables are nullable so the backfill can fill them, and the current
services keep working unchanged.

Decisions (see the Phase 1B report):

* hallway_duties is RENAMED to hallway_posts (ALTER TABLE ... RENAME): same rows, ids,
  sequence, indexes and constraints. The ORM class HallwayDuty maps to the new name, so the
  services are unaffected. Nothing outside the backend reads the table by name.
* Its FK to timeslots changes from ON DELETE CASCADE to RESTRICT, and availability's FKs
  to teachers/timeslots too (availability becomes historical data).
* btree_gist is installed for the exclusion constraints that mix "=" on scalar columns
  with partial predicates and DEFERRABLE INITIALLY DEFERRED (a partial UNIQUE index can be
  neither deferrable nor mixed with ranges).
* Trigger context is explicit: every assignment row carries the ids of the operations
  that opened/closed/confirmed/annulled it, and the trigger validates those operations by
  reading them. No session variables (SET LOCAL ...) are involved.
* The duty_assignments transition guard is created DISABLED: 010 backfills the LEGACY rows
  (which the guard deliberately rejects for any later insert) and then enables it.

Revision ID: 009_history_schema
Revises: 008_utc_timestamps
Create Date: 2026-12-06
"""
from alembic import op

revision = '009_history_schema'
down_revision = '008_utc_timestamps'
branch_labels = None
depends_on = None

OCCUPYING = "('ASSIGNED','COMPLETED')"

SCHEMA_SQL = r"""
CREATE EXTENSION IF NOT EXISTS btree_gist;

-- ---------------------------------------------------------------- academic years
CREATE TABLE academic_years (
    id serial PRIMARY KEY,
    code varchar(20) NOT NULL,
    name varchar(80) NOT NULL,
    starts_on date NOT NULL,
    ends_on date NOT NULL,
    status varchar(10) NOT NULL DEFAULT 'PLANNED',
    is_legacy boolean NOT NULL DEFAULT false,
    activated_at timestamptz,
    closed_at timestamptz,
    CONSTRAINT uq_academic_years_code UNIQUE (code),
    CONSTRAINT ck_academic_years_dates CHECK (ends_on > starts_on),
    CONSTRAINT ck_academic_years_status CHECK (status IN ('PLANNED','ACTIVE','CLOSED')),
    CONSTRAINT ck_academic_years_lifecycle CHECK (
           (status = 'PLANNED' AND activated_at IS NULL AND closed_at IS NULL)
        OR (status = 'ACTIVE'  AND activated_at IS NOT NULL AND closed_at IS NULL)
        OR (status = 'CLOSED'  AND closed_at IS NOT NULL)),
    CONSTRAINT ck_academic_years_legacy_not_active CHECK (NOT (is_legacy AND status <> 'CLOSED')),
    -- inclusive ranges: a course ending on 31 Aug and the next starting on 1 Sep do not overlap
    CONSTRAINT ex_academic_years_no_overlap EXCLUDE USING gist (daterange(starts_on, ends_on, '[]') WITH &&)
);
CREATE UNIQUE INDEX uq_academic_years_single_active ON academic_years ((true)) WHERE status = 'ACTIVE';

-- ---------------------------------------------------------------- operations
CREATE TABLE operations (
    id serial PRIMARY KEY,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    kind varchar(40) NOT NULL,
    actor_type varchar(12) NOT NULL,
    actor_teacher_id integer REFERENCES teachers(id) ON DELETE RESTRICT,
    actor_label varchar(255),
    reason text,
    request_id varchar(64),
    CONSTRAINT ck_operations_kind_format CHECK (kind ~ '^[A-Z][A-Z0-9_]{1,39}$'),
    CONSTRAINT ck_operations_actor_type CHECK (actor_type IN ('ADMIN','TEACHER','SYNC','SCHEDULER','SYSTEM','LEGACY')),
    CONSTRAINT ck_operations_teacher_actor CHECK (actor_type <> 'TEACHER' OR actor_teacher_id IS NOT NULL),
    CONSTRAINT ck_operations_legacy_actor CHECK ((kind = 'LEGACY_MIGRATION') = (actor_type = 'LEGACY')),
    CONSTRAINT ck_operations_correction_reason CHECK (kind <> 'CORRECTION' OR (reason IS NOT NULL AND btrim(reason) <> ''))
);
CREATE INDEX ix_operations_occurred_at ON operations (occurred_at);
CREATE INDEX ix_operations_request_id ON operations (request_id) WHERE request_id IS NOT NULL;
CREATE UNIQUE INDEX uq_operations_single_legacy_migration ON operations ((true)) WHERE kind = 'LEGACY_MIGRATION';

-- ---------------------------------------------------------------- record changes
CREATE TABLE record_changes (
    id serial PRIMARY KEY,
    operation_id integer NOT NULL REFERENCES operations(id) ON DELETE RESTRICT,
    entity_type varchar(20) NOT NULL,
    entity_id integer NOT NULL,
    action varchar(10) NOT NULL,
    "before" jsonb,
    "after" jsonb,
    CONSTRAINT ck_record_changes_entity_type CHECK (entity_type IN ('ABSENCE','HALLWAY_POST','ACADEMIC_YEAR','AVAILABILITY')),
    CONSTRAINT ck_record_changes_action CHECK (action IN ('CREATE','UPDATE','CANCEL','CORRECT','CLOSE')),
    CONSTRAINT ck_record_changes_snapshots CHECK (
           (action = 'CREATE'  AND "before" IS NULL     AND "after" IS NOT NULL)
        OR (action <> 'CREATE' AND "before" IS NOT NULL AND "after" IS NOT NULL))
);
CREATE INDEX ix_record_changes_entity ON record_changes (entity_type, entity_id);
CREATE INDEX ix_record_changes_operation ON record_changes (operation_id);

-- ---------------------------------------------------------------- hallway_duties -> hallway_posts
ALTER TABLE hallway_duties RENAME TO hallway_posts;
ALTER SEQUENCE hallway_duties_id_seq RENAME TO hallway_posts_id_seq;
ALTER INDEX hallway_duties_pkey RENAME TO hallway_posts_pkey;
ALTER INDEX ix_hallway_duties_date_timeslot RENAME TO ix_hallway_posts_date_timeslot;
ALTER TABLE hallway_posts
    ADD COLUMN academic_year_id integer REFERENCES academic_years(id) ON DELETE RESTRICT,
    ADD COLUMN status varchar(10) DEFAULT 'ACTIVE',
    ADD COLUMN source varchar(10),
    ADD COLUMN generated_operation_id integer REFERENCES operations(id) ON DELETE RESTRICT,
    ADD COLUMN generated_at timestamptz,
    ADD CONSTRAINT ck_hallway_posts_status CHECK (status IN ('ACTIVE','CANCELLED')),
    ADD CONSTRAINT ck_hallway_posts_source CHECK (source IN ('GENERATED','LEGACY')),
    ADD CONSTRAINT uq_hallway_posts_session_key UNIQUE (id, date, timeslot_id, academic_year_id);

-- ---------------------------------------------------------------- absences
ALTER TABLE absences
    ADD COLUMN academic_year_id integer REFERENCES academic_years(id) ON DELETE RESTRICT,
    ADD COLUMN status varchar(10) DEFAULT 'ACTIVE',
    ADD COLUMN source varchar(10),
    ADD COLUMN external_ref varchar(255),
    ADD COLUMN created_operation_id integer REFERENCES operations(id) ON DELETE RESTRICT,
    ADD COLUMN cancelled_operation_id integer REFERENCES operations(id) ON DELETE RESTRICT,
    ADD COLUMN updated_at timestamptz,
    ADD CONSTRAINT ck_absences_status CHECK (status IN ('ACTIVE','CANCELLED')),
    ADD CONSTRAINT ck_absences_source CHECK (source IN ('MANUAL','SYNC','LEGACY')),
    ADD CONSTRAINT ck_absences_cancellation CHECK (status IS DISTINCT FROM 'CANCELLED' OR cancelled_operation_id IS NOT NULL),
    ADD CONSTRAINT uq_absences_session_key UNIQUE (id, date, timeslot_id, academic_year_id);
CREATE INDEX ix_absences_academic_year ON absences (academic_year_id);
CREATE UNIQUE INDEX uq_absences_external_ref ON absences (source, external_ref) WHERE external_ref IS NOT NULL;

-- ---------------------------------------------------------------- availability
ALTER TABLE availability
    ADD COLUMN academic_year_id integer REFERENCES academic_years(id) ON DELETE RESTRICT,
    ADD COLUMN valid_from date,
    ADD COLUMN valid_to date,
    ADD CONSTRAINT ck_availability_validity CHECK (valid_from IS NULL OR valid_to IS NULL OR valid_to > valid_from),
    -- NULL valid_from is "start unknown"; for overlap purposes it is treated as unbounded,
    -- the conservative choice (two rows with unknown start can never coexist).
    ADD CONSTRAINT ex_availability_no_overlap EXCLUDE USING gist
        (teacher_id WITH =, timeslot_id WITH =, daterange(valid_from, valid_to, '[)') WITH &&);

-- ---------------------------------------------------------------- duty assignments
CREATE TABLE duty_assignments (
    id serial PRIMARY KEY,
    academic_year_id integer NOT NULL REFERENCES academic_years(id) ON DELETE RESTRICT,
    activity_type varchar(12) NOT NULL,
    absence_id integer,
    hallway_post_id integer,
    session_date date NOT NULL,
    timeslot_id integer NOT NULL REFERENCES timeslots(id) ON DELETE RESTRICT,
    teacher_id integer NOT NULL REFERENCES teachers(id) ON DELETE RESTRICT,
    mode varchar(12) NOT NULL,
    availability_type varchar(10),
    weight double precision,
    status varchar(10) NOT NULL DEFAULT 'ASSIGNED',
    end_reason varchar(40),
    completion_evidence varchar(20),
    annulled_reason varchar(40),
    opened_operation_id integer NOT NULL REFERENCES operations(id) ON DELETE RESTRICT,
    closed_operation_id integer REFERENCES operations(id) ON DELETE RESTRICT,
    confirmed_operation_id integer REFERENCES operations(id) ON DELETE RESTRICT,
    annulled_operation_id integer REFERENCES operations(id) ON DELETE RESTRICT,
    assigned_at timestamptz,
    closed_at timestamptz,
    -- NOT DEFERRABLE on purpose: a row can only point to a row that already exists, and the
    -- column is immutable, so a cycle can never be formed.
    replaces_assignment_id integer REFERENCES duty_assignments(id) ON DELETE RESTRICT,
    CONSTRAINT ck_duty_assignments_activity_type CHECK (activity_type IN ('SUBSTITUTION','HALLWAY')),
    CONSTRAINT ck_duty_assignments_need CHECK (
           (activity_type = 'SUBSTITUTION' AND absence_id IS NOT NULL AND hallway_post_id IS NULL)
        OR (activity_type = 'HALLWAY' AND hallway_post_id IS NOT NULL AND absence_id IS NULL)),
    CONSTRAINT ck_duty_assignments_mode CHECK (mode IN ('AUTO','MANUAL','CASCADE','CORRECTION','LEGACY')),
    CONSTRAINT ck_duty_assignments_availability_type CHECK (availability_type IS NULL OR availability_type IN ('GUARD','SUPPORT','NONE')),
    CONSTRAINT ck_duty_assignments_status CHECK (status IN ('ASSIGNED','RELEASED','CANCELLED','COMPLETED','ANNULLED')),
    CONSTRAINT ck_duty_assignments_weight CHECK (weight IS NULL OR (weight > 0 AND weight < 'Infinity'::double precision)),
    CONSTRAINT ck_duty_assignments_evidence CHECK (completion_evidence IS NULL OR completion_evidence IN ('SESSION_ENDED','LEGACY_RECORD','ADMIN_CONFIRMED','UNKNOWN')),
    CONSTRAINT ck_duty_assignments_codes CHECK ((end_reason IS NULL OR end_reason ~ '^[A-Z][A-Z0-9_]*$') AND (annulled_reason IS NULL OR annulled_reason ~ '^[A-Z][A-Z0-9_]*$')),
    -- everything but LEGACY must record when, with which availability and which weight
    CONSTRAINT ck_duty_assignments_known_data CHECK (mode = 'LEGACY' OR (assigned_at IS NOT NULL AND availability_type IS NOT NULL AND weight IS NOT NULL)),
    CONSTRAINT ck_duty_assignments_open CHECK (status <> 'ASSIGNED' OR (closed_operation_id IS NULL AND closed_at IS NULL AND end_reason IS NULL
        AND completion_evidence IS NULL AND confirmed_operation_id IS NULL AND annulled_operation_id IS NULL AND annulled_reason IS NULL)),
    CONSTRAINT ck_duty_assignments_closed CHECK (status = 'ASSIGNED' OR (closed_operation_id IS NOT NULL AND end_reason IS NOT NULL
        AND (mode = 'LEGACY' OR closed_at IS NOT NULL))),
    CONSTRAINT ck_duty_assignments_completed CHECK (status <> 'COMPLETED' OR completion_evidence IS NOT NULL),
    CONSTRAINT ck_duty_assignments_evidence_scope CHECK (completion_evidence IS NULL OR status IN ('COMPLETED','ANNULLED')),
    CONSTRAINT ck_duty_assignments_legacy_evidence CHECK (completion_evidence IS DISTINCT FROM 'LEGACY_RECORD' OR mode = 'LEGACY'),
    CONSTRAINT ck_duty_assignments_confirmed CHECK ((completion_evidence IS NOT DISTINCT FROM 'ADMIN_CONFIRMED') = (confirmed_operation_id IS NOT NULL)),
    CONSTRAINT ck_duty_assignments_annulled CHECK ((status = 'ANNULLED') = (annulled_operation_id IS NOT NULL)
        AND (status = 'ANNULLED') = (annulled_reason IS NOT NULL)),
    CONSTRAINT ck_duty_assignments_times CHECK (closed_at IS NULL OR assigned_at IS NULL OR closed_at >= assigned_at),
    CONSTRAINT ck_duty_assignments_not_self CHECK (replaces_assignment_id IS NULL OR replaces_assignment_id <> id),
    -- the assignment's date, session and course are those of its need (and cannot drift:
    -- the need's date/session/course cannot change while an assignment points to it)
    CONSTRAINT fk_duty_assignments_absence FOREIGN KEY (absence_id, session_date, timeslot_id, academic_year_id)
        REFERENCES absences (id, date, timeslot_id, academic_year_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    CONSTRAINT fk_duty_assignments_hallway_post FOREIGN KEY (hallway_post_id, session_date, timeslot_id, academic_year_id)
        REFERENCES hallway_posts (id, date, timeslot_id, academic_year_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    -- a teacher holds at most one live activity (substitution or corridor) per date and
    -- session. Deferred so a cascade can open the new row before closing the old one
    -- inside the same transaction; checked at COMMIT.
    CONSTRAINT ex_duty_assignments_teacher_session EXCLUDE USING gist
        (teacher_id WITH =, session_date WITH =, timeslot_id WITH =)
        WHERE (status IN ('ASSIGNED','COMPLETED')) DEFERRABLE INITIALLY DEFERRED
);
-- one live assignment per need; a replacement chain is linear (each row replaced once)
CREATE UNIQUE INDEX uq_duty_assignments_absence_live ON duty_assignments (absence_id) WHERE absence_id IS NOT NULL AND status IN ('ASSIGNED','COMPLETED');
CREATE UNIQUE INDEX uq_duty_assignments_hallway_live ON duty_assignments (hallway_post_id) WHERE hallway_post_id IS NOT NULL AND status IN ('ASSIGNED','COMPLETED');
CREATE UNIQUE INDEX uq_duty_assignments_replaces ON duty_assignments (replaces_assignment_id) WHERE replaces_assignment_id IS NOT NULL;
CREATE INDEX ix_duty_assignments_teacher_date ON duty_assignments (teacher_id, session_date);
CREATE INDEX ix_duty_assignments_year_activity ON duty_assignments (academic_year_id, activity_type, status);
CREATE INDEX ix_duty_assignments_session ON duty_assignments (session_date, timeslot_id);

-- ---------------------------------------------------------------- load adjustments
CREATE TABLE load_adjustments (
    id serial PRIMARY KEY,
    academic_year_id integer NOT NULL REFERENCES academic_years(id) ON DELETE RESTRICT,
    teacher_id integer NOT NULL REFERENCES teachers(id) ON DELETE RESTRICT,
    activity_type varchar(12) NOT NULL,
    timeslot_id integer REFERENCES timeslots(id) ON DELETE RESTRICT,
    amount double precision NOT NULL,
    kind varchar(30) NOT NULL,
    operation_id integer NOT NULL REFERENCES operations(id) ON DELETE RESTRICT,
    CONSTRAINT ck_load_adjustments_activity_type CHECK (activity_type IN ('SUBSTITUTION','HALLWAY')),
    CONSTRAINT ck_load_adjustments_kind CHECK (kind IN ('LEGACY_OPENING_BALANCE','MANUAL')),
    CONSTRAINT ck_load_adjustments_timeslot CHECK (activity_type <> 'SUBSTITUTION' OR timeslot_id IS NOT NULL),
    CONSTRAINT ck_load_adjustments_amount CHECK (amount > '-Infinity'::double precision AND amount < 'Infinity'::double precision)
);
CREATE UNIQUE INDEX uq_load_adjustments_opening_balance ON load_adjustments (academic_year_id, teacher_id, activity_type, COALESCE(timeslot_id, 0))
    WHERE kind = 'LEGACY_OPENING_BALANCE';
CREATE INDEX ix_load_adjustments_teacher ON load_adjustments (teacher_id, activity_type, timeslot_id);
"""

FUNCTIONS_SQL = r"""
-- Rejects any UPDATE/DELETE: operations, record_changes and load_adjustments are ledgers.
CREATE FUNCTION history_reject_modification() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
END $$;

-- Polymorphic reference of record_changes: the entity must exist when the transaction
-- commits (deferred constraint trigger, so the change may be written before the entity).
CREATE FUNCTION history_check_record_change_entity() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE found boolean;
BEGIN
    found := CASE NEW.entity_type
        WHEN 'ABSENCE'       THEN EXISTS (SELECT 1 FROM absences       WHERE id = NEW.entity_id)
        WHEN 'HALLWAY_POST'  THEN EXISTS (SELECT 1 FROM hallway_posts  WHERE id = NEW.entity_id)
        WHEN 'ACADEMIC_YEAR' THEN EXISTS (SELECT 1 FROM academic_years WHERE id = NEW.entity_id)
        WHEN 'AVAILABILITY'  THEN EXISTS (SELECT 1 FROM availability   WHERE id = NEW.entity_id)
        ELSE false END;
    IF NOT found THEN
        RAISE EXCEPTION 'record_changes % references missing % %', NEW.id, NEW.entity_type, NEW.entity_id
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    RETURN NULL;
END $$;

-- Absences and corridor posts: derives the academic year from the date when it is not
-- given (or when the date changes and the year is left untouched), forbids rewriting an
-- assigned year without changing the date, checks the date lies inside the year, and
-- forbids moving a record into or out of a CLOSED year.
CREATE FUNCTION history_need_academic_year() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE y academic_years%ROWTYPE; old_status text; new_status text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.academic_year_id IS NULL THEN
            SELECT id INTO NEW.academic_year_id FROM academic_years WHERE NEW.date BETWEEN starts_on AND ends_on;
        END IF;
    ELSE
        IF NEW.date IS DISTINCT FROM OLD.date AND NEW.academic_year_id IS NOT DISTINCT FROM OLD.academic_year_id THEN
            NEW.academic_year_id := (SELECT id FROM academic_years WHERE NEW.date BETWEEN starts_on AND ends_on);
        ELSIF NEW.date IS NOT DISTINCT FROM OLD.date AND OLD.academic_year_id IS NOT NULL
              AND NEW.academic_year_id IS DISTINCT FROM OLD.academic_year_id THEN
            -- the year follows from the date: it cannot be detached or rewritten by hand
            RAISE EXCEPTION '% %: the academic year is derived from the date and cannot be changed directly', TG_TABLE_NAME, OLD.id
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF OLD.academic_year_id IS NOT NULL AND NEW.academic_year_id IS DISTINCT FROM OLD.academic_year_id THEN
            SELECT status INTO old_status FROM academic_years WHERE id = OLD.academic_year_id;
            SELECT status INTO new_status FROM academic_years WHERE id = NEW.academic_year_id;
            IF old_status = 'CLOSED' OR new_status = 'CLOSED' THEN
                RAISE EXCEPTION '% %: cannot move a record into or out of a closed academic year', TG_TABLE_NAME, OLD.id
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END IF;
    END IF;
    IF NEW.academic_year_id IS NOT NULL THEN
        SELECT * INTO y FROM academic_years WHERE id = NEW.academic_year_id;
        IF NEW.date < y.starts_on OR NEW.date > y.ends_on THEN
            RAISE EXCEPTION '% %: date % is outside academic year % (% .. %)', TG_TABLE_NAME, NEW.id, NEW.date, y.code, y.starts_on, y.ends_on
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END $$;

-- Keeps absences.updated_at truthful while the pre-1C code still edits rows in place.
CREATE FUNCTION history_touch_absence() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.date, NEW.timeslot_id, NEW.absent_teacher_id, NEW.class_group_id, NEW.classroom_id, NEW.task_left,
        NEW.observations, NEW.substitute_teacher_id, NEW.status)
       IS DISTINCT FROM
       (OLD.date, OLD.timeslot_id, OLD.absent_teacher_id, OLD.class_group_id, OLD.classroom_id, OLD.task_left,
        OLD.observations, OLD.substitute_teacher_id, OLD.status) THEN
        NEW.updated_at := now();
    END IF;
    RETURN NEW;
END $$;

-- Absences under history management (source set: LEGACY now, MANUAL/SYNC from Phase 1C)
-- are cancelled, never deleted. Rows written by the pre-1C code (source NULL) can still be
-- deleted by the current DELETE /absences until Phase 1C replaces it with a cancellation.
CREATE FUNCTION history_reject_absence_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.source IS NOT NULL THEN
        RAISE EXCEPTION 'absence % belongs to the history (source %) and cannot be deleted; cancel it instead', OLD.id, OLD.source
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN OLD;
END $$;

-- Provenance of a need (source, creating/generating operation) is written once: otherwise
-- turning source LEGACY back into NULL would re-open the physical DELETE of an absence.
CREATE FUNCTION history_reject_provenance_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% %: provenance columns (source, creating operation) cannot be changed once set', TG_TABLE_NAME, OLD.id
        USING ERRCODE = 'restrict_violation';
END $$;

-- TRUNCATE skips row triggers, so it is refused per statement on every table holding
-- history. (The application role must not own the tables: an owner can still disable
-- triggers. See docs/fase-1b-validacion.md, section 3.)
CREATE FUNCTION history_reject_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% holds history and cannot be truncated', TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
END $$;

-- Corridor posts are never physically deleted (no current flow deletes them).
CREATE FUNCTION history_reject_hallway_post_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'hallway post % cannot be deleted; cancel it instead', OLD.id USING ERRCODE = 'restrict_violation';
END $$;

-- Availability inserted after the migration: its start is known (the Madrid date of the
-- insertion) and its academic year is the one containing that date.
CREATE FUNCTION history_availability_defaults() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.valid_from IS NULL THEN NEW.valid_from := (now() AT TIME ZONE 'Europe/Madrid')::date; END IF;
    IF NEW.academic_year_id IS NULL THEN
        SELECT id INTO NEW.academic_year_id FROM academic_years WHERE NEW.valid_from BETWEEN starts_on AND ends_on;
    END IF;
    RETURN NEW;
END $$;

-- Academic years: CLOSED years are frozen (reopening/corrections come in later phases),
-- code and legacy flag are immutable, only PLANNED->ACTIVE->CLOSED is allowed, date
-- changes may not leave any associated record outside the range, and only PLANNED years
-- can be deleted.
CREATE FUNCTION history_guard_academic_year() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.status <> 'PLANNED' THEN
            RAISE EXCEPTION 'academic year % is % and cannot be deleted', OLD.code, OLD.status USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN OLD;
    END IF;
    IF OLD.status = 'CLOSED' THEN
        RAISE EXCEPTION 'academic year % is closed and cannot be modified', OLD.code USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.code IS DISTINCT FROM OLD.code OR NEW.is_legacy IS DISTINCT FROM OLD.is_legacy THEN
        RAISE EXCEPTION 'academic year %: code and is_legacy are immutable', OLD.code USING ERRCODE = 'restrict_violation';
    END IF;
    IF NOT (NEW.status = OLD.status OR (OLD.status = 'PLANNED' AND NEW.status = 'ACTIVE') OR (OLD.status = 'ACTIVE' AND NEW.status = 'CLOSED')) THEN
        RAISE EXCEPTION 'academic year %: transition % -> % is not allowed', OLD.code, OLD.status, NEW.status USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.starts_on, NEW.ends_on) IS DISTINCT FROM (OLD.starts_on, OLD.ends_on) AND (
           EXISTS (SELECT 1 FROM absences      WHERE academic_year_id = OLD.id AND (date < NEW.starts_on OR date > NEW.ends_on))
        OR EXISTS (SELECT 1 FROM hallway_posts WHERE academic_year_id = OLD.id AND (date < NEW.starts_on OR date > NEW.ends_on))) THEN
        RAISE EXCEPTION 'academic year %: new dates would leave associated records outside the year', OLD.code USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

-- duty_assignments: never deleted.
CREATE FUNCTION history_reject_assignment_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'duty assignment % cannot be deleted', OLD.id USING ERRCODE = 'restrict_violation';
END $$;

-- duty_assignments: validates every insert and status transition against the operations
-- recorded on the row itself (explicit context, no session variables).
--   INSERT: starts ASSIGNED; never LEGACY (legacy rows come only from the 010 backfill,
--     which runs before this trigger is enabled); MANUAL/CORRECTION need an ADMIN
--     operation, CORRECTION a CORRECTION operation; CASCADE must replace a row; a replaced
--     row must belong to the same need and already be RELEASED or ANNULLED; the need must
--     be ACTIVE and a substitute cannot be the absent teacher.
--   UPDATE: identity columns are immutable. Allowed transitions:
--     ASSIGNED  -> RELEASED | CANCELLED | COMPLETED  (closing operation, not LEGACY)
--     ASSIGNED  -> ANNULLED                           (CORRECTION by ADMIN, with reason)
--     COMPLETED -> ANNULLED                           (CORRECTION by ADMIN, with reason)
--     COMPLETED -> COMPLETED + ADMIN_CONFIRMED        (confirmation by ADMIN, once)
--   Anything else is rejected.
CREATE FUNCTION history_guard_assignment() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE o operations%ROWTYPE; c operations%ROWTYPE; r duty_assignments%ROWTYPE; need_status text; absent integer;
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
        IF NEW.status = 'ANNULLED' AND (c.kind <> 'CORRECTION' OR c.actor_type <> 'ADMIN' OR NEW.annulled_operation_id IS DISTINCT FROM NEW.closed_operation_id) THEN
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

TRIGGERS_SQL = r"""
CREATE TRIGGER trg_operations_append_only BEFORE UPDATE OR DELETE ON operations
    FOR EACH ROW EXECUTE FUNCTION history_reject_modification();
CREATE TRIGGER trg_record_changes_append_only BEFORE UPDATE OR DELETE ON record_changes
    FOR EACH ROW EXECUTE FUNCTION history_reject_modification();
CREATE TRIGGER trg_load_adjustments_append_only BEFORE UPDATE OR DELETE ON load_adjustments
    FOR EACH ROW EXECUTE FUNCTION history_reject_modification();
CREATE CONSTRAINT TRIGGER trg_record_changes_entity_exists AFTER INSERT ON record_changes
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION history_check_record_change_entity();

CREATE TRIGGER trg_absences_academic_year BEFORE INSERT OR UPDATE ON absences
    FOR EACH ROW EXECUTE FUNCTION history_need_academic_year();
CREATE TRIGGER trg_absences_touch BEFORE UPDATE ON absences
    FOR EACH ROW EXECUTE FUNCTION history_touch_absence();
CREATE TRIGGER trg_absences_no_delete BEFORE DELETE ON absences
    FOR EACH ROW EXECUTE FUNCTION history_reject_absence_delete();

CREATE TRIGGER trg_hallway_posts_academic_year BEFORE INSERT OR UPDATE ON hallway_posts
    FOR EACH ROW EXECUTE FUNCTION history_need_academic_year();
CREATE TRIGGER trg_hallway_posts_no_delete BEFORE DELETE ON hallway_posts
    FOR EACH ROW EXECUTE FUNCTION history_reject_hallway_post_delete();

CREATE TRIGGER trg_absences_provenance BEFORE UPDATE ON absences FOR EACH ROW
    WHEN ((OLD.source IS NOT NULL AND NEW.source IS DISTINCT FROM OLD.source)
       OR (OLD.created_operation_id IS NOT NULL AND NEW.created_operation_id IS DISTINCT FROM OLD.created_operation_id))
    EXECUTE FUNCTION history_reject_provenance_change();
CREATE TRIGGER trg_hallway_posts_provenance BEFORE UPDATE ON hallway_posts FOR EACH ROW
    WHEN ((OLD.source IS NOT NULL AND NEW.source IS DISTINCT FROM OLD.source)
       OR (OLD.generated_operation_id IS NOT NULL AND NEW.generated_operation_id IS DISTINCT FROM OLD.generated_operation_id)
       OR (OLD.generated_at IS NOT NULL AND NEW.generated_at IS DISTINCT FROM OLD.generated_at))
    EXECUTE FUNCTION history_reject_provenance_change();

CREATE TRIGGER trg_availability_defaults BEFORE INSERT ON availability
    FOR EACH ROW EXECUTE FUNCTION history_availability_defaults();

CREATE TRIGGER trg_academic_years_guard BEFORE UPDATE OR DELETE ON academic_years
    FOR EACH ROW EXECUTE FUNCTION history_guard_academic_year();

CREATE TRIGGER trg_duty_assignments_no_delete BEFORE DELETE ON duty_assignments
    FOR EACH ROW EXECUTE FUNCTION history_reject_assignment_delete();
CREATE TRIGGER trg_duty_assignments_guard BEFORE INSERT OR UPDATE ON duty_assignments
    FOR EACH ROW EXECUTE FUNCTION history_guard_assignment();
CREATE TRIGGER trg_operations_no_truncate BEFORE TRUNCATE ON operations FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();
CREATE TRIGGER trg_record_changes_no_truncate BEFORE TRUNCATE ON record_changes FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();
CREATE TRIGGER trg_duty_assignments_no_truncate BEFORE TRUNCATE ON duty_assignments FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();
CREATE TRIGGER trg_load_adjustments_no_truncate BEFORE TRUNCATE ON load_adjustments FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();
CREATE TRIGGER trg_academic_years_no_truncate BEFORE TRUNCATE ON academic_years FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();
CREATE TRIGGER trg_absences_no_truncate BEFORE TRUNCATE ON absences FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();
CREATE TRIGGER trg_hallway_posts_no_truncate BEFORE TRUNCATE ON hallway_posts FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();
CREATE TRIGGER trg_availability_no_truncate BEFORE TRUNCATE ON availability FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();
CREATE TRIGGER trg_assignment_statistics_no_truncate BEFORE TRUNCATE ON assignment_statistics FOR EACH STATEMENT EXECUTE FUNCTION history_reject_truncate();

-- enabled by 010_history_backfill once the LEGACY rows are in place
ALTER TABLE duty_assignments DISABLE TRIGGER trg_duty_assignments_guard;
"""


def _fk_name(table: str, column: str) -> str:
    """Name of the single-column FK on table.column (named by PostgreSQL in 001/005)."""
    return op.get_bind().exec_driver_sql(
        "SELECT c.conname FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
        "WHERE c.contype = 'f' AND c.conrelid = %s::regclass AND array_length(c.conkey, 1) = 1 AND a.attname = %s",
        (table, column)).scalar_one()


def _set_fk_on_delete(table: str, column: str, target: str, action: str) -> None:
    name = _fk_name(table, column)
    op.execute(f'ALTER TABLE {table} DROP CONSTRAINT {name}')
    op.execute(f'ALTER TABLE {table} ADD CONSTRAINT {name} FOREIGN KEY ({column}) REFERENCES {target}(id) ON DELETE {action}')


def upgrade():
    op.execute(SCHEMA_SQL)
    # Deleting a session or a teacher must never silently erase history.
    _set_fk_on_delete('hallway_posts', 'timeslot_id', 'timeslots', 'RESTRICT')
    _set_fk_on_delete('availability', 'teacher_id', 'teachers', 'RESTRICT')
    _set_fk_on_delete('availability', 'timeslot_id', 'timeslots', 'RESTRICT')
    op.execute(FUNCTIONS_SQL)
    op.execute(TRIGGERS_SQL)


def downgrade():
    bind = op.get_bind()
    for table in ('duty_assignments', 'load_adjustments', 'record_changes', 'operations', 'academic_years'):
        if bind.exec_driver_sql(f'SELECT EXISTS (SELECT 1 FROM {table})').scalar():
            raise RuntimeError(f'Refusing to downgrade 009_history_schema: {table} is not empty (downgrade 010 first; '
                               'history written by later phases would be lost)')
    op.execute("""
        DROP TRIGGER trg_absences_academic_year ON absences;
        DROP TRIGGER trg_absences_touch ON absences;
        DROP TRIGGER trg_absences_no_delete ON absences;
        DROP TRIGGER trg_hallway_posts_academic_year ON hallway_posts;
        DROP TRIGGER trg_hallway_posts_no_delete ON hallway_posts;
        DROP TRIGGER trg_availability_defaults ON availability;
        DROP TRIGGER trg_absences_provenance ON absences;
        DROP TRIGGER trg_hallway_posts_provenance ON hallway_posts;
        DROP TRIGGER trg_absences_no_truncate ON absences;
        DROP TRIGGER trg_hallway_posts_no_truncate ON hallway_posts;
        DROP TRIGGER trg_availability_no_truncate ON availability;
        DROP TRIGGER trg_assignment_statistics_no_truncate ON assignment_statistics;
        DROP TABLE duty_assignments;
        DROP TABLE load_adjustments;
        DROP TABLE record_changes;
        ALTER TABLE availability DROP CONSTRAINT ex_availability_no_overlap, DROP CONSTRAINT ck_availability_validity,
            DROP COLUMN academic_year_id, DROP COLUMN valid_from, DROP COLUMN valid_to;
        DROP INDEX uq_absences_external_ref;
        DROP INDEX ix_absences_academic_year;
        ALTER TABLE absences DROP CONSTRAINT uq_absences_session_key, DROP CONSTRAINT ck_absences_cancellation,
            DROP CONSTRAINT ck_absences_source, DROP CONSTRAINT ck_absences_status,
            DROP COLUMN academic_year_id, DROP COLUMN status, DROP COLUMN source, DROP COLUMN external_ref,
            DROP COLUMN created_operation_id, DROP COLUMN cancelled_operation_id, DROP COLUMN updated_at;
        ALTER TABLE hallway_posts DROP CONSTRAINT uq_hallway_posts_session_key, DROP CONSTRAINT ck_hallway_posts_source,
            DROP CONSTRAINT ck_hallway_posts_status, DROP COLUMN academic_year_id, DROP COLUMN status, DROP COLUMN source,
            DROP COLUMN generated_operation_id, DROP COLUMN generated_at;
        DROP TABLE operations;
        DROP TABLE academic_years;
        DROP FUNCTION history_reject_modification(), history_check_record_change_entity(), history_need_academic_year(),
            history_touch_absence(), history_reject_absence_delete(), history_reject_hallway_post_delete(),
            history_availability_defaults(), history_guard_academic_year(), history_reject_assignment_delete(),
            history_guard_assignment(), history_reject_provenance_change(), history_reject_truncate();
        ALTER INDEX ix_hallway_posts_date_timeslot RENAME TO ix_hallway_duties_date_timeslot;
        ALTER INDEX hallway_posts_pkey RENAME TO hallway_duties_pkey;
        ALTER SEQUENCE hallway_posts_id_seq RENAME TO hallway_duties_id_seq;
        ALTER TABLE hallway_posts RENAME TO hallway_duties;
    """)
    _set_fk_on_delete('hallway_duties', 'timeslot_id', 'timeslots', 'CASCADE')
    _set_fk_on_delete('availability', 'teacher_id', 'teachers', 'CASCADE')
    _set_fk_on_delete('availability', 'timeslot_id', 'timeslots', 'CASCADE')
    # btree_gist is left installed: other objects may depend on it and it is harmless.

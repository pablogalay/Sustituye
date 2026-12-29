from datetime import date, datetime, time
from sqlalchemy import CHAR, DDL, JSON, BigInteger, Boolean, CheckConstraint, Date, DateTime, FetchedValue, Float, ForeignKey, Index, Integer, SmallInteger, String, Text, Time, UniqueConstraint, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .core.clock import now_utc
from .database import Base
class Teacher(Base):
    __tablename__='teachers'
    # Multiplies how much each guard duty (substitution or hallway) counts towards this
    # teacher's load-balancing counters. A part-time teacher set above 1 (e.g. 1.5) racks
    # up "load" faster per duty, so the lowest-counter selection picks them less often.
    id: Mapped[int]=mapped_column(primary_key=True); first_name: Mapped[str]=mapped_column(String(80)); last_name: Mapped[str]=mapped_column(String(80)); email: Mapped[str]=mapped_column(String(255),unique=True); active: Mapped[bool]=mapped_column(Boolean,default=True); password_hash: Mapped[str|None]=mapped_column(String(255),nullable=True); duty_weight: Mapped[float]=mapped_column(Float,default=1.0,server_default='1')
class TimeSlot(Base):
    __tablename__='timeslots'; __table_args__=(UniqueConstraint('weekday','period_number'),)
    id: Mapped[int]=mapped_column(primary_key=True); weekday: Mapped[str]=mapped_column(String(9)); period_number: Mapped[int]; start_time: Mapped[time]=mapped_column(Time); end_time: Mapped[time]=mapped_column(Time)
class Availability(Base):
    __tablename__='availability'; __table_args__=(UniqueConstraint('teacher_id','timeslot_id'),)
    id: Mapped[int]=mapped_column(primary_key=True); teacher_id: Mapped[int]=mapped_column(ForeignKey('teachers.id',ondelete='RESTRICT')); timeslot_id: Mapped[int]=mapped_column(ForeignKey('timeslots.id',ondelete='RESTRICT')); duty_type: Mapped[str]=mapped_column(String(20),default='GUARD',server_default='GUARD')
    # History (Phase 1B). Deferred so the current code never loads or serialises them.
    # valid_from NULL = start unknown (row already existed when the history migration ran);
    # it never means "valid since the beginning". valid_to NULL = still in force.
    # FetchedValue(): the ORM must leave these columns OUT of its INSERT, as on Absence (R-05;
    # see the comment there). Omitted, they take the same value as the NULL sent before: no
    # DEFAULT in the database, the trigger fills academic_year_id and valid_from. No DDL.
    academic_year_id: Mapped[int|None]=mapped_column(ForeignKey('academic_years.id',ondelete='RESTRICT'),nullable=True,server_default=FetchedValue(),deferred=True)
    valid_from: Mapped[date|None]=mapped_column(Date,nullable=True,server_default=FetchedValue(),deferred=True); valid_to: Mapped[date|None]=mapped_column(Date,nullable=True,server_default=FetchedValue(),deferred=True)
class ClassGroup(Base):
    __tablename__='class_groups'; id: Mapped[int]=mapped_column(primary_key=True); name: Mapped[str]=mapped_column(String(80),unique=True)
class Classroom(Base):
    __tablename__='classrooms'; id: Mapped[int]=mapped_column(primary_key=True); name: Mapped[str]=mapped_column(String(80),unique=True)
class AssignmentStatistic(Base):
    # A float so a part-time teacher's duty_weight (e.g. 1.5) can accumulate here directly.
    __tablename__='assignment_statistics'; teacher_id: Mapped[int]=mapped_column(ForeignKey('teachers.id',ondelete='CASCADE'),primary_key=True); timeslot_id: Mapped[int]=mapped_column(ForeignKey('timeslots.id',ondelete='CASCADE'),primary_key=True); assignment_count: Mapped[float]=mapped_column(Float,default=0.0,server_default='0')
class Absence(Base):
    __tablename__='absences'; __table_args__=(UniqueConstraint('date','timeslot_id','substitute_teacher_id'),)
    id: Mapped[int]=mapped_column(primary_key=True); date: Mapped[date]=mapped_column(Date); timeslot_id: Mapped[int]=mapped_column(ForeignKey('timeslots.id')); absent_teacher_id: Mapped[int]=mapped_column(ForeignKey('teachers.id')); class_group_id: Mapped[int]=mapped_column(ForeignKey('class_groups.id')); classroom_id: Mapped[int]=mapped_column(ForeignKey('classrooms.id')); task_left: Mapped[str]=mapped_column(Text); observations: Mapped[str|None]=mapped_column(Text,nullable=True); substitute_teacher_id: Mapped[int|None]=mapped_column(ForeignKey('teachers.id'),nullable=True,server_default=FetchedValue()); created_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),default=now_utc)
    # History (Phase 1B), nullable during the transition and deferred so the current code
    # (which serialises Absence rows directly in /dashboard) neither loads nor exposes them.
    # substitute_teacher_id is a projection of the live assignment (duty_assignments), written
    # by a trigger of migration 015: the services never write it, except on SQLite.
    # FetchedValue() (Phase 1C.0a, R-05): the ORM must leave these columns OUT of its INSERT.
    # Without it SQLAlchemy sends an explicit NULL for every column with no default, and the
    # application role has no INSERT privilege on them (ops/roles/grants.sql), so
    # PostgreSQL would refuse every new absence. Omitted, they take the same value as the
    # NULL sent before (no DEFAULT in the database; triggers fill academic_year_id). No DDL.
    academic_year_id: Mapped[int|None]=mapped_column(ForeignKey('academic_years.id',ondelete='RESTRICT'),nullable=True,server_default=FetchedValue(),deferred=True)
    status: Mapped[str|None]=mapped_column(String(10),nullable=True,server_default='ACTIVE',deferred=True)
    source: Mapped[str|None]=mapped_column(String(10),nullable=True,server_default=FetchedValue(),deferred=True)
    external_ref: Mapped[str|None]=mapped_column(String(255),nullable=True,server_default=FetchedValue(),deferred=True)
    created_operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True,server_default=FetchedValue(),deferred=True)
    cancelled_operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True,server_default=FetchedValue(),deferred=True)
    updated_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True,server_default=FetchedValue(),deferred=True)
    # Migration 015 (D-03): the absence this one corrects (new date or session). Written once.
    replaces_absence_id: Mapped[int|None]=mapped_column(ForeignKey('absences.id',ondelete='RESTRICT'),nullable=True,unique=True,server_default=FetchedValue(),deferred=True)
    # Read-only lookups of the group/classroom names, so API responses and notification
    # emails always carry them straight from the DB instead of depending on callers to
    # attach them by hand (or on clients' possibly stale cached group/classroom lists).
    group_ref: Mapped[ClassGroup]=relationship(viewonly=True,lazy='selectin'); classroom_ref: Mapped[Classroom]=relationship(viewonly=True,lazy='selectin')
    @property
    def class_group_name(self) -> str|None: return self.group_ref.name if self.group_ref else None
    @property
    def classroom_name(self) -> str|None: return self.classroom_ref.name if self.classroom_ref else None
class HallwayDuty(Base):
    # The table was renamed hallway_duties -> hallway_posts by migration 009 (same rows, ids,
    # sequence, indexes and constraints). The class keeps its name so the current services
    # are untouched; HallwayPost below is the name later phases should use.
    __tablename__='hallway_posts'; __table_args__=(UniqueConstraint('date','timeslot_id','post',name='uq_hallway_duty_post'),)
    # weight stores the assigned teacher's duty_weight at assignment time, so the load
    # tally reflects the weight that applied then even if it's changed since.
    id: Mapped[int]=mapped_column(primary_key=True); date: Mapped[date]=mapped_column(Date); timeslot_id: Mapped[int]=mapped_column(ForeignKey('timeslots.id',ondelete='RESTRICT')); post: Mapped[str]=mapped_column(String(20)); teacher_id: Mapped[int|None]=mapped_column(ForeignKey('teachers.id'),nullable=True,server_default=FetchedValue()); weight: Mapped[float]=mapped_column(Float,server_default='1')
    # History (Phase 1B). teacher_id/weight are a projection of the live assignment, written by a
    # trigger of migration 015; the history of who held the post lives in duty_assignments.
    # source LEGACY = post that existed before the history migration: its staffing may have
    # been recalculated on the fly before Phase 0, so it is only partially reconstructible
    # and is excluded by default from rankings and comparisons.
    # FetchedValue(): left out of the ORM INSERT, as on Absence (R-05; see the comment there).
    academic_year_id: Mapped[int|None]=mapped_column(ForeignKey('academic_years.id',ondelete='RESTRICT'),nullable=True,server_default=FetchedValue(),deferred=True)
    status: Mapped[str|None]=mapped_column(String(10),nullable=True,server_default='ACTIVE',deferred=True)
    source: Mapped[str|None]=mapped_column(String(10),nullable=True,server_default=FetchedValue(),deferred=True)
    generated_operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True,server_default=FetchedValue(),deferred=True)
    generated_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True,server_default=FetchedValue(),deferred=True)
HallwayPost=HallwayDuty
class EmailLog(Base):
    # Audit trail of every notification email the platform attempted to send, since
    # smtplib talks to the SMTP server directly and never leaves a copy in its own
    # "Sent" folder. status is 'SUCCESS' or 'ERROR'; error_message is set only for the latter.
    # sent_at, like Absence.created_at, is an instant: timestamptz, always written in UTC.
    __tablename__='email_logs'
    id: Mapped[int]=mapped_column(primary_key=True); recipient_email: Mapped[str]=mapped_column(String(255)); subject: Mapped[str]=mapped_column(String(255)); sent_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),default=now_utc); status: Mapped[str]=mapped_column(String(10)); error_message: Mapped[str|None]=mapped_column(Text,nullable=True)


# ---------------------------------------------------------------------------------------
# Permanent history (Phase 1B). Created by migration 009_history_schema and filled with the
# pre-existing data by 010_history_backfill. Written by services.operations and
# services.commitments since Phase 1C.2. The PostgreSQL-only guarantees (exclusion constraints, composite FKs,
# partial unique indexes and immutability triggers) live in the migrations; the CHECKs
# below mirror the simple ones so the SQLite unit-test schema stays faithful.
# See app/core/history.py for the meaning of every status and code.
# ---------------------------------------------------------------------------------------
_JSONB=JSON(none_as_null=True).with_variant(JSONB(none_as_null=True),'postgresql')


class AcademicYear(Base):
    __tablename__='academic_years'
    __table_args__=(UniqueConstraint('code',name='uq_academic_years_code'),
                    CheckConstraint('ends_on > starts_on',name='ck_academic_years_dates'),
                    CheckConstraint("status IN ('PLANNED','ACTIVE','CLOSED')",name='ck_academic_years_status'))
    id: Mapped[int]=mapped_column(primary_key=True)
    code: Mapped[str]=mapped_column(String(20))
    name: Mapped[str]=mapped_column(String(80))
    starts_on: Mapped[date]=mapped_column(Date)
    ends_on: Mapped[date]=mapped_column(Date)
    status: Mapped[str]=mapped_column(String(10),server_default='PLANNED')
    is_legacy: Mapped[bool]=mapped_column(Boolean,server_default='false')
    activated_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
    closed_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)


class Operation(Base):
    """One write action (user request, sync run, scheduler job, migration). Append-only."""
    __tablename__='operations'
    __table_args__=(CheckConstraint("actor_type IN ('ADMIN','TEACHER','SYNC','SCHEDULER','SYSTEM','LEGACY')",name='ck_operations_actor_type'),)
    id: Mapped[int]=mapped_column(primary_key=True)
    occurred_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),default=now_utc)
    kind: Mapped[str]=mapped_column(String(40))
    actor_type: Mapped[str]=mapped_column(String(12))
    actor_teacher_id: Mapped[int|None]=mapped_column(ForeignKey('teachers.id',ondelete='RESTRICT'),nullable=True)
    actor_label: Mapped[str|None]=mapped_column(String(255),nullable=True)
    reason: Mapped[str|None]=mapped_column(Text,nullable=True)
    request_id: Mapped[str|None]=mapped_column(String(64),nullable=True)
    # Migration 015: the transaction that wrote the row, set by a trigger (never by the ORM).
    txid: Mapped[int|None]=mapped_column(BigInteger,server_default=FetchedValue(),deferred=True)


class RecordChange(Base):
    """Before/after snapshot of one entity touched by an operation. Append-only.
    (entity_type, entity_id) is a polymorphic reference without a regular FK."""
    __tablename__='record_changes'
    __table_args__=(CheckConstraint("entity_type IN ('ABSENCE','HALLWAY_POST','ACADEMIC_YEAR','AVAILABILITY')",name='ck_record_changes_entity_type'),
                    CheckConstraint("action IN ('CREATE','UPDATE','CANCEL','CORRECT','CLOSE')",name='ck_record_changes_action'))
    id: Mapped[int]=mapped_column(primary_key=True)
    operation_id: Mapped[int]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'))
    entity_type: Mapped[str]=mapped_column(String(20))
    entity_id: Mapped[int]=mapped_column(Integer)
    action: Mapped[str]=mapped_column(String(10))
    before: Mapped[dict|None]=mapped_column(_JSONB,nullable=True)
    after: Mapped[dict|None]=mapped_column(_JSONB,nullable=True)


class DutyAssignment(Base):
    """One stretch of a teacher assigned to a need (absence or corridor post). Never
    deleted; identity columns are immutable and only the documented status transitions
    are accepted (enforced by trigger in PostgreSQL)."""
    __tablename__='duty_assignments'
    __table_args__=(
        CheckConstraint("activity_type IN ('SUBSTITUTION','HALLWAY')",name='ck_duty_assignments_activity_type'),
        CheckConstraint("(activity_type='SUBSTITUTION' AND absence_id IS NOT NULL AND hallway_post_id IS NULL) OR "
                        "(activity_type='HALLWAY' AND hallway_post_id IS NOT NULL AND absence_id IS NULL)",name='ck_duty_assignments_need'),
        CheckConstraint("mode IN ('AUTO','MANUAL','CASCADE','CORRECTION','LEGACY')",name='ck_duty_assignments_mode'),
        CheckConstraint("availability_type IS NULL OR availability_type IN ('GUARD','SUPPORT','NONE')",name='ck_duty_assignments_availability_type'),
        CheckConstraint("status IN ('ASSIGNED','RELEASED','CANCELLED','COMPLETED','ANNULLED')",name='ck_duty_assignments_status'),
        CheckConstraint('weight IS NULL OR weight > 0',name='ck_duty_assignments_weight'),
        CheckConstraint('replaces_assignment_id IS NULL OR replaces_assignment_id <> id',name='ck_duty_assignments_not_self'),
    )
    id: Mapped[int]=mapped_column(primary_key=True)
    academic_year_id: Mapped[int]=mapped_column(ForeignKey('academic_years.id',ondelete='RESTRICT'))
    activity_type: Mapped[str]=mapped_column(String(12))
    absence_id: Mapped[int|None]=mapped_column(ForeignKey('absences.id',ondelete='RESTRICT'),nullable=True)
    hallway_post_id: Mapped[int|None]=mapped_column(ForeignKey('hallway_posts.id',ondelete='RESTRICT'),nullable=True)
    session_date: Mapped[date]=mapped_column(Date)
    timeslot_id: Mapped[int]=mapped_column(ForeignKey('timeslots.id',ondelete='RESTRICT'))
    # Migration 014: copied from the timeslot by a BEFORE INSERT trigger (whatever is sent is
    # ignored), immutable. Never sent by the ORM, which would otherwise insert NULL.
    session_start: Mapped[time]=mapped_column(Time,server_default=FetchedValue())
    session_end: Mapped[time]=mapped_column(Time,server_default=FetchedValue())
    teacher_id: Mapped[int]=mapped_column(ForeignKey('teachers.id',ondelete='RESTRICT'))
    mode: Mapped[str]=mapped_column(String(12))
    availability_type: Mapped[str|None]=mapped_column(String(10),nullable=True)
    weight: Mapped[float|None]=mapped_column(Float,nullable=True)
    status: Mapped[str]=mapped_column(String(10),server_default='ASSIGNED')
    end_reason: Mapped[str|None]=mapped_column(String(40),nullable=True)
    completion_evidence: Mapped[str|None]=mapped_column(String(20),nullable=True)
    annulled_reason: Mapped[str|None]=mapped_column(String(40),nullable=True)
    opened_operation_id: Mapped[int]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'))
    closed_operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True)
    confirmed_operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True)
    annulled_operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True)
    assigned_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
    closed_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
    replaces_assignment_id: Mapped[int|None]=mapped_column(ForeignKey('duty_assignments.id',ondelete='RESTRICT'),nullable=True)


class LoadAdjustment(Base):
    """Load that does not come from a demonstrable individual assignment: the counters
    inherited from assignment_statistics (LEGACY_OPENING_BALANCE) and manual adjustments.
    Append-only. timeslot_id is required for SUBSTITUTION (counters are per session)."""
    __tablename__='load_adjustments'
    __table_args__=(CheckConstraint("activity_type IN ('SUBSTITUTION','HALLWAY')",name='ck_load_adjustments_activity_type'),
                    CheckConstraint("kind IN ('LEGACY_OPENING_BALANCE','MANUAL')",name='ck_load_adjustments_kind'))
    id: Mapped[int]=mapped_column(primary_key=True)
    academic_year_id: Mapped[int]=mapped_column(ForeignKey('academic_years.id',ondelete='RESTRICT'))
    teacher_id: Mapped[int]=mapped_column(ForeignKey('teachers.id',ondelete='RESTRICT'))
    activity_type: Mapped[str]=mapped_column(String(12))
    timeslot_id: Mapped[int|None]=mapped_column(ForeignKey('timeslots.id',ondelete='RESTRICT'),nullable=True)
    amount: Mapped[float]=mapped_column(Float)
    kind: Mapped[str]=mapped_column(String(30))
    operation_id: Mapped[int]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'))


# Load of every teacher (design 1.8), derived from the ledger and from the occupying
# assignments; LEGACY substitutions weigh NULL because their load is in the opening balances.
# PostgreSQL has the view of migration 015 (a test compares both); SQLite creates this one.
TEACHER_LOAD_SQL="""
SELECT x.teacher_id, x.activity_type, x.timeslot_id, sum(x.amount) AS load FROM (
    SELECT l.teacher_id, l.activity_type, CASE WHEN l.activity_type = 'SUBSTITUTION' THEN l.timeslot_id END AS timeslot_id, l.amount
      FROM load_adjustments l
    UNION ALL
    SELECT d.teacher_id, d.activity_type, CASE WHEN d.activity_type = 'SUBSTITUTION' THEN d.timeslot_id END, COALESCE(d.weight, 0)
      FROM duty_assignments d WHERE d.status IN ('ASSIGNED', 'COMPLETED')) x
GROUP BY x.teacher_id, x.activity_type, x.timeslot_id"""
event.listen(Base.metadata,'after_create',DDL(f'CREATE VIEW IF NOT EXISTS v_teacher_load AS {TEACHER_LOAD_SQL}').execute_if(dialect='sqlite'))


class IdempotencyKey(Base):
    """Stored response of an idempotent request (Idempotency-Key header), Phase 1C.0a.
    Created by migration 012_idempotency_keys; in PostgreSQL a deferred constraint trigger
    refuses to COMMIT a claimed key without its response. See app/core/idempotency.py."""
    __tablename__='idempotency_keys'
    __table_args__=(UniqueConstraint('actor_scope','route','key',name='uq_idempotency_keys'),
                    CheckConstraint('response_status IS NULL OR response_status BETWEEN 100 AND 599',name='ck_idempotency_keys_status'),
                    CheckConstraint('(response_status IS NULL) = (completed_at IS NULL)',name='ck_idempotency_keys_completion'))
    id: Mapped[int]=mapped_column(primary_key=True)
    actor_scope: Mapped[str]=mapped_column(String(40))
    route: Mapped[str]=mapped_column(String(80))
    key: Mapped[str]=mapped_column(String(255))
    request_hash: Mapped[str]=mapped_column(CHAR(64))
    operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True)
    response_status: Mapped[int|None]=mapped_column(SmallInteger,nullable=True)
    response_body: Mapped[dict|None]=mapped_column(_JSONB,nullable=True)
    created_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),default=now_utc)
    completed_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)


class SchoolClosure(Base):
    """A day without class (Phase 1C.6, migration 017). In force while nobody withdrew it; never
    deleted. In PostgreSQL a trigger only lets it be withdrawn, once."""
    __tablename__='school_closures'
    __table_args__=(CheckConstraint("trim(reason) <> ''",name='ck_school_closures_reason'),
                    Index('uq_school_closures_date','date',unique=True,
                          **{f'{dialect}_where':text('cancelled_operation_id IS NULL') for dialect in ('postgresql','sqlite')}))
    id: Mapped[int]=mapped_column(primary_key=True)
    date: Mapped[date]=mapped_column(Date)
    reason: Mapped[str]=mapped_column(String(200))
    created_operation_id: Mapped[int]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'))
    # FetchedValue(): left out of the ORM INSERT, which has no privilege on it.
    cancelled_operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True,server_default=FetchedValue())


class SchedulerRun(Base):
    """One execution of a scheduled job (Phase 1C.5, migration 016; app/jobs.py). An operational
    record, not history. ``detail`` holds counts and internal ids, never personal data."""
    __tablename__='scheduler_runs'
    __table_args__=(CheckConstraint("job IN ('DAILY_GENERATION','SESSION_CLOSE','DAILY_FINALIZE','IDEMPOTENCY_CLEANUP')",name='ck_scheduler_runs_job'),
                    CheckConstraint("trigger IN ('SCHEDULED','CATCH_UP','MANUAL')",name='ck_scheduler_runs_trigger'),
                    CheckConstraint("status IN ('RUNNING','SUCCEEDED','FAILED','SKIPPED')",name='ck_scheduler_runs_status'),
                    CheckConstraint("(status = 'RUNNING') = (finished_at IS NULL)",name='ck_scheduler_runs_finished'),
                    Index('uq_scheduler_runs_success','job','run_date',unique=True,
                          **{f'{dialect}_where':text("status = 'SUCCEEDED' AND job = 'DAILY_GENERATION'") for dialect in ('postgresql','sqlite')}))
    id: Mapped[int]=mapped_column(primary_key=True)
    job: Mapped[str]=mapped_column(String(40))
    run_date: Mapped[date]=mapped_column(Date)
    trigger: Mapped[str]=mapped_column(String(20))
    status: Mapped[str]=mapped_column(String(10))
    started_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),default=now_utc)
    finished_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True),nullable=True)
    operation_id: Mapped[int|None]=mapped_column(ForeignKey('operations.id',ondelete='RESTRICT'),nullable=True)
    detail: Mapped[dict]=mapped_column(_JSONB,default=dict)

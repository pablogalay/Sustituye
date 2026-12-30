"""Who is assigned to what: the only writer of ``duty_assignments`` (Phase 1C.2, design 1.4,
2.1 to 2.4, 7.1 and 7.6).

Vocabulary: a NEED is an absence to cover or a corridor post; an assignment OCCUPIES its need
and its teacher while it is ASSIGNED or COMPLETED. Rows are never deleted: a reassignment
closes one row and opens another that points back to it.

The old columns (``absences.substitute_teacher_id``, ``hallway_posts.teacher_id`` and
``weight``) are a projection of the live assignment, written by a trigger of migration 015.
SQLite (unit tests) has no triggers, so ``_project`` does the same there, and only there.

Callers hold the date and load locks (``lock_sessions``, ``lock_loads``) and follow the order of design 2.4: closings,
changes of needs, new assignments, ``record_changes``. Nothing here commits.
"""
from collections.abc import Iterable
from datetime import date

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from ..core.history import OCCUPYING_STATUSES
from ..models import Absence, AcademicYear, DutyAssignment, HallwayDuty, TimeSlot
from .operations import Recorder, snapshot
from .locking import require_locked
from .sessions import current_day, session_ended


class CommitmentError(Exception):
    """Refused before writing anything: message for the user, stable code, internal ids."""
    status = 409

    def __init__(self, detail: str, code: str, **ids):
        super().__init__(code)
        self.detail, self.code, self.ids = detail, code, ids


class CommitmentRequiresAdmin(CommitmentError):
    """Something only an administrator can undo, through a correction (2.3): an assignment
    already COMPLETED, any LEGACY one, or one whose session has ended."""

    def __init__(self, assignments: Iterable[DutyAssignment]):
        super().__init__('Hay asignaciones que este cambio no puede liberar: ya terminaron, están cerradas o proceden del historial '
                         'importado. Las tiene que corregir un administrador. No se ha guardado ningún cambio.',
                         'COMMITMENT_REQUIRES_ADMIN', assignment_ids=sorted(a.id for a in assignments))


class NoAcademicYear(CommitmentError):
    status = 422

    def __init__(self, day: date):
        super().__init__(f'No hay ningún curso académico para la fecha {day.isoformat()}. No se ha guardado ningún cambio.', 'no_academic_year')


class SessionEnded(CommitmentError):
    def __init__(self):
        super().__init__('La sesión ya ha terminado y no se puede anular. No se ha guardado ningún cambio.', 'session_ended')


class ReasonRequired(CommitmentError):
    status = 422

    def __init__(self):
        super().__init__('La sesión ya ha terminado o es de un curso cerrado: indica el motivo de la corrección. No se ha guardado ningún cambio.', 'reason_required')


class ClosedAcademicYear(CommitmentError):
    def __init__(self):
        super().__init__('La fecha pertenece a un curso cerrado, cuyo historial no se modifica. No se ha guardado ningún cambio.', 'academic_year_closed')


class SessionStarted(CommitmentError):
    def __init__(self):
        super().__init__('La sesión ya ha empezado: solo un administrador puede anular esta ausencia. No se ha guardado ningún cambio.', 'session_started')


# ------------------------------------------------------------------ reading
def requires_admin(assignment: DutyAssignment) -> bool:
    return (assignment.status != 'ASSIGNED' or assignment.mode == 'LEGACY'
            or session_ended(assignment.session_date, assignment.session_end))


def _need_column(need):
    return DutyAssignment.absence_id if isinstance(need, Absence) else DutyAssignment.hallway_post_id


def _read(db: Session, *conditions) -> list[DutyAssignment]:
    # populate_existing: what another transaction committed before our lock, not a stale object
    db.flush()
    return list(db.scalars(select(DutyAssignment).where(DutyAssignment.status.in_(OCCUPYING_STATUSES), *conditions)
                           .order_by(DutyAssignment.id).execution_options(populate_existing=True)))


def assignment_of(db: Session, need) -> DutyAssignment | None:
    """The assignment occupying ``need`` (at most one: unique indexes of 009)."""
    return next(iter(_read(db, _need_column(need) == need.id)), None)


def commitments_of(db: Session, teacher_id: int, day: date, slot: TimeSlot) -> list[DutyAssignment]:
    """What occupies the teacher at any moment of that session, in real time."""
    return _read(db, DutyAssignment.teacher_id == teacher_id, DutyAssignment.session_date == day,
                 DutyAssignment.session_start < slot.end_time, DutyAssignment.session_end > slot.start_time)


def pending_commitments(db: Session, teacher_id: int) -> list[DutyAssignment]:
    """Assignments of the teacher whose session has not ended."""
    return [a for a in _read(db, DutyAssignment.teacher_id == teacher_id, DutyAssignment.session_date >= current_day())
            if not session_ended(a.session_date, a.session_end)]


def released_by(db: Session, recorder: Recorder, need) -> DutyAssignment | None:
    """The assignment of ``need`` that this same operation released, if any."""
    if not recorder.used: return None
    db.flush()
    return db.scalar(select(DutyAssignment).where(_need_column(need) == need.id, DutyAssignment.closed_operation_id == recorder.id,
                                                  DutyAssignment.status == 'RELEASED').order_by(DutyAssignment.id.desc()).limit(1))


def has_history(db: Session, need) -> bool:
    db.flush()
    return db.scalar(select(DutyAssignment.id).where(_need_column(need) == need.id).limit(1)) is not None


def academic_year_id(db: Session, day: date) -> int:
    found = db.scalar(select(AcademicYear.id).where(AcademicYear.starts_on <= day, AcademicYear.ends_on >= day))
    if found is None: raise NoAcademicYear(day)
    return found


def open_academic_year_id(db: Session, day: date) -> int:
    """The same, refusing a CLOSED one: a correction moves nothing into it nor out of it."""
    if year_closed(db, day): raise ClosedAcademicYear()
    return academic_year_id(db, day)


def year_closed(db: Session, day: date) -> bool:
    """In a CLOSED year nobody is assigned, except by the CORRECTION of an administrator (R2-07)."""
    return db.scalar(select(AcademicYear.id).where(AcademicYear.starts_on <= day, AcademicYear.ends_on >= day, AcademicYear.status == 'CLOSED')) is not None


# ------------------------------------------------------------------ writing
def _project(db: Session, need, assignment: DutyAssignment) -> None:
    substitution = isinstance(need, Absence)
    if db.get_bind().dialect.name != 'postgresql':
        column = 'substitute_teacher_id' if substitution else 'teacher_id'
        if assignment.status == 'ASSIGNED':
            setattr(need, column, assignment.teacher_id)
            if not substitution: need.weight = assignment.weight
        elif assignment.status != 'COMPLETED' and getattr(need, column) == assignment.teacher_id: setattr(need, column, None)
        db.flush()
    # The trigger wrote the row behind the ORM: read it again when it is next used.
    else: db.expire(need, ['substitute_teacher_id'] if substitution else ['teacher_id', 'weight'])


def _need_of(db: Session, assignment: DutyAssignment):
    return db.get(Absence, assignment.absence_id) if assignment.absence_id is not None else db.get(HallwayDuty, assignment.hallway_post_id)


def open_assignment(db: Session, recorder: Recorder, need, teacher_id: int, *, mode: str, availability_type: str, weight: float,
                    replaces: DutyAssignment | None = None) -> DutyAssignment:
    db.flush()
    require_locked(db, teacher_id, need.date, need.timeslot_id)
    if recorder.kind != 'CORRECTION' and year_closed(db, need.date): raise ClosedAcademicYear()
    slot = db.get(TimeSlot, need.timeslot_id)
    operation = recorder.operation
    assignment = DutyAssignment(
        academic_year_id=academic_year_id(db, need.date), session_date=need.date, timeslot_id=need.timeslot_id,
        session_start=slot.start_time, session_end=slot.end_time,  # PostgreSQL copies them itself (014)
        activity_type='SUBSTITUTION' if isinstance(need, Absence) else 'HALLWAY',
        absence_id=need.id if isinstance(need, Absence) else None, hallway_post_id=None if isinstance(need, Absence) else need.id,
        teacher_id=teacher_id, mode=mode, availability_type=availability_type, weight=weight, status='ASSIGNED',
        assigned_at=operation.occurred_at, opened_operation_id=operation.id, replaces_assignment_id=replaces.id if replaces else None)
    db.add(assignment); db.flush()
    _project(db, need, assignment)
    return assignment


def close_assignment(db: Session, recorder: Recorder, assignment: DutyAssignment, status: str, end_reason: str) -> None:
    """RELEASED or CANCELLED. The caller has checked ``requires_admin``."""
    require_locked(db, assignment.teacher_id, assignment.session_date, assignment.timeslot_id)
    operation = recorder.operation
    assignment.status, assignment.end_reason = status, end_reason
    assignment.closed_operation_id, assignment.closed_at = operation.id, operation.occurred_at
    db.flush()
    _project(db, _need_of(db, assignment), assignment)


def release(db: Session, recorder: Recorder, assignments: Iterable[DutyAssignment], end_reason: str) -> list[DutyAssignment]:
    """Releases all of them or, if one requires an administrator, none."""
    assignments = list(assignments)
    blocking = [a for a in assignments if requires_admin(a)]
    if blocking: raise CommitmentRequiresAdmin(blocking)
    for assignment in assignments: close_assignment(db, recorder, assignment, 'RELEASED', end_reason)
    return assignments


def make_teacher_available_for(db: Session, recorder: Recorder, teacher_id: int, day: date, timeslot_id: int, end_reason: str) -> list[DutyAssignment]:
    """Releases whatever occupies the teacher during that session (2.3, steps 1 to 3). The
    caller then gives each released need ONE attempt to be covered again (step 4) and
    regenerates the corridors (step 5), once its own rows are written."""
    return release(db, recorder, commitments_of(db, teacher_id, day, db.get(TimeSlot, timeslot_id)), end_reason)


def annul(db: Session, recorder: Recorder, assignment: DutyAssignment, annulled_reason: str) -> None:
    """What was recorded did not happen, or not so (2.2): ANNULLED, by a CORRECTION of an
    administrator with a reason. Its load goes with it (a LEGACY substitution has none, D-06)."""
    require_locked(db, assignment.teacher_id, assignment.session_date, assignment.timeslot_id)
    operation = recorder.operation
    if assignment.status == 'ASSIGNED':  # still open: closed by the same operation
        assignment.closed_operation_id, assignment.closed_at, assignment.end_reason = operation.id, operation.occurred_at, 'CORRECTION'
    assignment.status, assignment.annulled_operation_id, assignment.annulled_reason = 'ANNULLED', operation.id, annulled_reason
    db.flush()
    _project(db, _need_of(db, assignment), assignment)


# D-14 by the clock of PostgreSQL, the start of the transaction, as the guard of 016 reads it.
_ENDED = "status = 'ASSIGNED' AND (session_date + session_end) AT TIME ZONE 'Europe/Madrid' <= now()"


def days_to_complete(db: Session, only: date | None = None) -> list[date]:
    """Dates (``only`` that one) with ended sessions whose assignments are still ASSIGNED."""
    return list(db.scalars(text(f'SELECT DISTINCT session_date FROM duty_assignments WHERE {_ENDED} AND (CAST(:only AS date) IS NULL OR session_date = :only) '
                                'ORDER BY 1'), {'only': only}))


def complete_ended(db: Session, recorder: Recorder, day: date) -> int:
    """ASSIGNED -> COMPLETED in the ended sessions of ``day`` (2.2), LEGACY included: nobody
    confirms they were done, only that they were still assigned. PostgreSQL only. The caller
    holds the lock of the date; no load changes, so no teacher is locked."""
    ids = list(db.scalars(text(f'SELECT id FROM duty_assignments WHERE {_ENDED} AND session_date = :day ORDER BY id'), {'day': day}))
    if not ids: return 0
    operation = recorder.operation
    return db.execute(update(DutyAssignment).where(DutyAssignment.id.in_(ids), DutyAssignment.status == 'ASSIGNED').values(
        status='COMPLETED', end_reason='SESSION_ENDED', completion_evidence='SESSION_ENDED', closed_operation_id=operation.id,
        closed_at=operation.occurred_at).execution_options(synchronize_session=False)).rowcount


def release_legacy(db: Session, recorder: Recorder, assignment: DutyAssignment) -> None:
    """A LEGACY assignment still to come (7.2): only the CORRECTION of an administrator frees its
    teacher, never a cascade. The need stays, uncovered."""
    close_assignment(db, recorder, assignment, 'RELEASED', 'CORRECTION')


def confirm(db: Session, recorder: Recorder, assignment: DutyAssignment) -> None:
    """An administrator states that the duty was done (2.2). It changes no load. If nobody had
    closed the session yet, the same operation closes it."""
    operation = recorder.operation
    if assignment.status == 'ASSIGNED':
        assignment.status, assignment.end_reason = 'COMPLETED', 'SESSION_ENDED'
        assignment.closed_operation_id, assignment.closed_at = operation.id, operation.occurred_at
    assignment.completion_evidence, assignment.confirmed_operation_id = 'ADMIN_CONFIRMED', operation.id
    db.flush()


def undo_assignment(db: Session, recorder: Recorder, assignment: DutyAssignment, status: str, end_reason: str) -> None:
    """Closes the assignment an administrator is changing: normally while its session has not
    ended, and by annulling it afterwards (D-14 leaves no other way)."""
    if recorder.kind == 'CORRECTION' and session_ended(assignment.session_date, assignment.session_end): return annul(db, recorder, assignment, 'RECORD_ERROR')
    if requires_admin(assignment): raise CommitmentRequiresAdmin([assignment])
    close_assignment(db, recorder, assignment, status, end_reason)


def cancel_need(db: Session, recorder: Recorder, need) -> DutyAssignment | None:
    """The need and its assignment become CANCELLED together; what earlier operations released
    is not restored (D-05). Returns the assignment closed, if any. An ended session is not
    cancelled (D-05), nor a need whose assignment requires an administrator (7.2)."""
    slot = db.get(TimeSlot, need.timeslot_id)
    held = assignment_of(db, need)
    if held is not None and requires_admin(held): raise CommitmentRequiresAdmin([held])
    if session_ended(need.date, slot.end_time): raise SessionEnded()
    if held is not None: close_assignment(db, recorder, held, 'CANCELLED', 'NEED_CANCELLED')
    before, operation = snapshot(need), recorder.id  # the operation first: asking for its id flushes the session
    need.status = 'CANCELLED'
    if isinstance(need, Absence): need.cancelled_operation_id = operation
    db.flush()
    recorder.changed(need, 'CANCEL', before)
    return held

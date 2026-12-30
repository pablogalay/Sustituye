"""Shared builders of the SQLite unit tests (Phase 1C.2).

An assignment needs an academic year and an operation, so tests that used to write the old
columns or the counters by hand use these instead. The year is as wide as the dates the tests
use; it is added only where a test asks for it (POST /admin/reset-year needs none)."""
from datetime import date

from app.models import AcademicYear, LoadAdjustment, Operation, Teacher
from app.services import commitments, load
from app.services.operations import SYSTEM, Actor, Recorder

ADMIN = Actor('ADMIN')


def open_year(db) -> None:
    db.add(AcademicYear(code='UNIT', name='Unit tests', starts_on=date(2000, 1, 1), ends_on=date(2100, 12, 31), status='ACTIVE'))
    db.commit()


def recorder(db, kind='AUTO_ASSIGN', actor=SYSTEM) -> Recorder:
    return Recorder(db, kind, actor)


def cover(db, need, teacher_id, weight=1.0, mode='AUTO', rec=None):
    """``teacher_id`` covers ``need`` (absence or corridor post), without choosing anybody."""
    return commitments.open_assignment(db, rec or recorder(db), need, teacher_id, mode=mode, availability_type='GUARD', weight=weight)


def balance(db, teacher_id, timeslot_id, amount, activity='SUBSTITUTION') -> None:
    """Load the teacher already had, as the opening balances of the migration."""
    legacy = Operation(kind='LEGACY_MIGRATION', actor_type='LEGACY')
    db.add(legacy); db.flush()
    db.add(LoadAdjustment(academic_year_id=1, teacher_id=teacher_id, activity_type=activity, timeslot_id=timeslot_id, amount=amount,
                          kind='LEGACY_OPENING_BALANCE', operation_id=legacy.id))
    db.flush()


def load_of(db, teacher_id, timeslot_id) -> float:
    return load.substitution_loads(db, timeslot_id, [teacher_id]).get(teacher_id, 0.0)


def pick(monkeypatch, teacher_id) -> None:
    """The rotation always chooses this teacher (None: nobody is available)."""
    monkeypatch.setattr('app.services.assignment._choose',
                        lambda db, absence: None if teacher_id is None else (db.get(Teacher, teacher_id), 'GUARD'))
    if teacher_id is None: return
    from app.services import locking
    reach = locking._reach  # and it is one of the teachers the operation locks, as any real candidate is
    monkeypatch.setattr(locking, '_reach', lambda *args: (lambda s, p: (s, p | {teacher_id}))(*reach(*args)))

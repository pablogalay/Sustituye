"""Days without class (Phase 1C.6, migration 017): no corridor duty is generated and no absence is
registered on them.

A closure is one row per day, never deleted: withdrawing it writes the operation that did it. A
day can only be closed when nothing is in force on it, so a closed day never has an absence nor a
corridor post to cover. Both sides decide AFTER taking the lock of the date (services/locking.py):
whichever goes second sees what the first one committed.
"""
from collections.abc import Iterable
from datetime import date

from sqlalchemy import select, union
from sqlalchemy.orm import Session

from ..models import Absence, HallwayDuty, SchoolClosure
from .commitments import CommitmentError
from .operations import Recorder


class SchoolClosed(CommitmentError):
    status = 422

    def __init__(self, closure: SchoolClosure):
        super().__init__(f'El día {closure.date.isoformat()} está marcado como día sin clase ({closure.reason}). No se ha guardado ningún cambio.',
                         'school_closed')


class DayHasActivity(CommitmentError):
    def __init__(self, days: Iterable[date]):
        days = [day.isoformat() for day in days]
        super().__init__(f'Hay ausencias o guardias de pasillo en estos días: {", ".join(days)}. Anúlalas antes de marcarlos como días sin clase. '
                         'No se ha guardado ningún cambio.', 'day_has_activity', days=days)


def in_force(db: Session) -> list[SchoolClosure]:
    return list(db.scalars(select(SchoolClosure).where(SchoolClosure.cancelled_operation_id.is_(None)).order_by(SchoolClosure.date)))


def closure_of(db: Session, day: date) -> SchoolClosure | None:
    return db.scalar(select(SchoolClosure).where(SchoolClosure.date == day, SchoolClosure.cancelled_operation_id.is_(None)))


def require_open_day(db: Session, day: date) -> None:
    """The caller holds the lock of the date."""
    closure = closure_of(db, day)
    if closure is not None: raise SchoolClosed(closure)


def close_days(db: Session, recorder: Recorder, days: Iterable[date], reason: str) -> None:
    """All of them or none. One already closed keeps its row and its reason. The caller holds the
    locks of the dates."""
    days = sorted(days)
    busy = db.scalars(union(*(select(need.date).where(need.date.in_(days), need.status.is_distinct_from('CANCELLED')) for need in (Absence, HallwayDuty)))).all()
    if busy: raise DayHasActivity(sorted(busy))
    closed = set(db.scalars(select(SchoolClosure.date).where(SchoolClosure.date.in_(days), SchoolClosure.cancelled_operation_id.is_(None))))
    for day in days:
        if day not in closed: db.add(SchoolClosure(date=day, reason=reason, created_operation_id=recorder.id))
    db.flush()


def withdraw(db: Session, recorder: Recorder, closure: SchoolClosure) -> None:
    closure.cancelled_operation_id = recorder.id
    db.flush()

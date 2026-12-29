"""Load of every teacher for the fair rotation (Phase 1C.2, design 1.8).

Read from ``v_teacher_load``: opening balances and manual adjustments plus the weight each
occupying assignment had when it was made. Nothing is counted here nor kept in counters:
``assignment_statistics`` is frozen (D-08). A teacher absent from the result has load 0.
"""
from collections.abc import Iterable

from sqlalchemy import column, select, table
from sqlalchemy.orm import Session

from ..models import LoadAdjustment
from .operations import Recorder

_LOAD = table('v_teacher_load', column('teacher_id'), column('activity_type'), column('timeslot_id'), column('load'))


def all_loads(db: Session) -> list:
    """Rows (teacher_id, activity_type, timeslot_id, load); timeslot_id is None for HALLWAY."""
    db.flush()  # the sessions do not autoflush, and the view only sees what is in the database
    return db.execute(select(_LOAD).order_by(_LOAD.c.teacher_id, _LOAD.c.activity_type, _LOAD.c.timeslot_id)).all()


def _loads(db: Session, teacher_ids: Iterable[int], *conditions) -> dict[int, float]:
    ids = list(teacher_ids)
    if not ids: return {}
    db.flush()
    return {teacher: float(load) for teacher, load in db.execute(select(_LOAD.c.teacher_id, _LOAD.c.load).where(_LOAD.c.teacher_id.in_(ids), *conditions))}


def substitution_loads(db: Session, timeslot_id: int, teacher_ids: Iterable[int]) -> dict[int, float]:
    """Substitutions are balanced per weekly session."""
    return _loads(db, teacher_ids, _LOAD.c.activity_type == 'SUBSTITUTION', _LOAD.c.timeslot_id == timeslot_id)


def hallway_loads(db: Session, teacher_ids: Iterable[int]) -> dict[int, float]:
    return _loads(db, teacher_ids, _LOAD.c.activity_type == 'HALLWAY')


def adjust(db: Session, recorder: Recorder, *, academic_year_id: int, teacher_id: int, activity_type: str, timeslot_id: int | None, amount: float) -> LoadAdjustment:
    """A MANUAL adjustment (7.5): an administrator adds or takes load, with a reason. The
    ledger is append-only, so a mistake is undone with the opposite one."""
    if not (recorder.reason and recorder.reason.strip()): raise ValueError('a manual load adjustment needs a reason')
    row = LoadAdjustment(academic_year_id=academic_year_id, teacher_id=teacher_id, activity_type=activity_type, timeslot_id=timeslot_id,
                         amount=amount, kind='MANUAL', operation_id=recorder.id)
    db.add(row); db.flush()
    return row

"""Automatic choice of the teacher who covers an absence: the fair rotation (Phase 1C.2).

The choice reads the load from ``v_teacher_load`` and the result is an assignment opened by
``commitments``; no counter is written (``assignment_statistics`` is frozen, D-08)."""
import random
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Absence, Availability, DutyAssignment, Teacher, TimeSlot
from . import load
from .commitments import make_teacher_available_for, open_assignment
from .operations import Recorder
from .sessions import absent_teacher_ids, session_ended, session_is_valid, unreleasable_teacher_ids


def _choose(db:Session, absence:Absence) -> tuple[Teacher,str]|None:
    """An eligible teacher with the lowest load in this session, and their kind of duty.

    The load of a duty is the duty_weight the teacher had then (1.0 by default), so a
    part-time teacher configured above 1 accumulates load faster and is chosen less often
    than full-time colleagues with the same number of duties.
    """
    # Busy and absent are decided by real time (Phase 1B.1): a teacher covering, or absent
    # in, any session whose interval overlaps this one on that date is excluded, not only
    # in this very timeslot. Every teacher absent then is excluded (not just this absence's
    # own absent teacher), so someone out sick can't be handed a substitution. A corridor
    # post of this same session does not exclude (a substitution wins and it is released),
    # unless only an administrator could release it.
    unavailable = unreleasable_teacher_ids(db, absence.date, absence.timeslot_id)
    absent = absent_teacher_ids(absence.date, absence.timeslot_id)
    # Rows are locked in teacher-id order so two transactions locking overlapping candidate
    # sets always queue instead of deadlocking. FOR NO KEY UPDATE is enough to queue them and
    # does not block the foreign keys of rows that merely mention a teacher.
    available=db.execute(select(Teacher,Availability.duty_type).join(Availability, Availability.teacher_id==Teacher.id)
                         .where(Availability.timeslot_id==absence.timeslot_id, Teacher.active.is_(True), Teacher.id.not_in(absent), Teacher.id.not_in(unavailable))
                         .order_by(Teacher.id).with_for_update(key_share=True)).all()
    # A Support Guard is considered only when every Guard is unavailable.
    candidates=[row for row in available if row[1]=='GUARD'] or [row for row in available if row[1]=='SUPPORT']
    if not candidates: return None
    loads=load.substitution_loads(db,absence.timeslot_id,[teacher.id for teacher,_ in candidates])  # read after the lock
    lowest=min(loads.get(teacher.id,0) for teacher,_ in candidates)
    teacher,kind=random.choice([row for row in candidates if loads.get(row[0].id,0)==lowest])
    return teacher,kind


def assign_substitute(db:Session, recorder:Recorder, absence:Absence, *, mode:str='AUTO', replaces:DutyAssignment|None=None) -> int|None:
    """Covers ``absence`` with the chosen teacher, releasing their corridor post of that
    session. None, writing nothing, when nobody is available or the session has ended: nobody
    can be sent there any more, and who did cover it is not for the engine to invent (D-19)."""
    db.flush()
    if session_ended(absence.date,db.get(TimeSlot,absence.timeslot_id).end_time): return None
    chosen=_choose(db,absence)
    if chosen is None: return None
    teacher,kind=chosen
    make_teacher_available_for(db,recorder,teacher.id,absence.date,absence.timeslot_id,'REASSIGNED')
    open_assignment(db,recorder,absence,teacher.id,mode=mode,availability_type=kind,weight=teacher.duty_weight,replaces=replaces)
    return teacher.id


def assign_manually(db:Session, recorder:Recorder, absence:Absence, teacher:Teacher, *, replaces:DutyAssignment|None=None) -> None:
    """The teacher an administrator chose, whatever their availability. It counts in the
    rotation like an automatic one. Their other commitments were released before. For a
    session already ended it records who did cover it: a CORRECTION."""
    kind=db.scalar(select(Availability.duty_type).where(Availability.teacher_id==teacher.id,Availability.timeslot_id==absence.timeslot_id))
    open_assignment(db,recorder,absence,teacher.id,mode='CORRECTION' if recorder.kind=='CORRECTION' else 'MANUAL',availability_type=kind if kind in ('GUARD','SUPPORT') else 'NONE',
                    weight=teacher.duty_weight,replaces=replaces)


def refill(db:Session, recorder:Recorder, released:Iterable[DutyAssignment]) -> list[Absence]:
    """ONE attempt to cover again each absence that lost its substitute (design 2.3, step 4);
    never recursive. Returns those absences, covered or not. Corridor posts are filled by
    assign_hallway_duties, and a record whose session does not exist that day is left alone."""
    absences=[]
    for assignment in released:
        if assignment.absence_id is None: continue
        absence=db.get(Absence,assignment.absence_id); absences.append(absence)
        if session_is_valid(db,absence.date,absence.timeslot_id): assign_substitute(db,recorder,absence,mode='CASCADE',replaces=assignment)
    return absences

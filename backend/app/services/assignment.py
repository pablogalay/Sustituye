"""Automatic and manual substitute assignment, and the weighted per-timeslot counters
that drive the fair rotation (assignment_statistics)."""
import random
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..models import Absence, AssignmentStatistic, Availability, Teacher
from .sessions import absent_teacher_ids, other_session_hallway_teacher_ids, substituting_teacher_ids

def assign_substitute(db:Session, absence:Absence) -> int|None:
    """Choose an eligible teacher with the lowest weighted counter, safely within transaction.

    Each time a teacher is chosen, their counter for this timeslot rises by their
    duty_weight (1.0 by default) rather than a flat 1, so a part-time teacher configured
    above 1 accumulates load faster per duty and is picked less often than full-time
    colleagues with the same number of actual duties.
    """
    # Busy and absent are decided by real time (Phase 1B.1): a teacher covering, or absent
    # in, any session whose interval overlaps this one on that date is excluded, not only
    # in this very timeslot. Every teacher absent then is excluded (not just this absence's
    # own absent teacher), so someone out sick can't be handed a substitution. A corridor
    # post of this same session does not exclude: the flows release it afterwards (a
    # substitution wins); one in another overlapping session does, nothing releases it.
    occupied = substituting_teacher_ids(absence.date, absence.timeslot_id)
    absent = absent_teacher_ids(absence.date, absence.timeslot_id)
    corridor = other_session_hallway_teacher_ids(absence.date, absence.timeslot_id)
    base=select(Teacher,Availability.duty_type).join(Availability, Availability.teacher_id==Teacher.id).where(Availability.timeslot_id==absence.timeslot_id, Teacher.active.is_(True), Teacher.id.not_in(absent), Teacher.id.not_in(occupied), Teacher.id.not_in(corridor)).order_by(Teacher.id).with_for_update()
    # Rows are locked in teacher-id order so two transactions locking overlapping
    # candidate sets always queue instead of deadlocking. Ordering only fixes the lock
    # order: the candidate set and the random pick among the lowest counters are unchanged.
    available=db.execute(base).all()
    # A Support Guard is considered only when every Guard is unavailable.
    guard=[teacher for teacher,kind in available if kind=='GUARD']
    candidates=guard or [teacher for teacher,kind in available if kind=='SUPPORT']
    if not candidates: return None
    stats={s.teacher_id:s for s in db.scalars(select(AssignmentStatistic).where(AssignmentStatistic.timeslot_id==absence.timeslot_id, AssignmentStatistic.teacher_id.in_([t.id for t in candidates])).order_by(AssignmentStatistic.teacher_id).with_for_update())}
    lowest=min(stats.get(t.id).assignment_count if t.id in stats else 0 for t in candidates)
    chosen=random.choice([t for t in candidates if (stats[t.id].assignment_count if t.id in stats else 0)==lowest])
    stat=stats.get(chosen.id)
    if stat: stat.assignment_count+=chosen.duty_weight
    else: db.add(AssignmentStatistic(teacher_id=chosen.id,timeslot_id=absence.timeslot_id,assignment_count=chosen.duty_weight))
    return chosen.id


def release_substitute_credit(db:Session, teacher_id:int, timeslot_id:int) -> None:
    """Undo the weighted credit `teacher_id` earned for covering this timeslot, because
    that coverage is being reassigned to someone else."""
    stat=db.get(AssignmentStatistic,(teacher_id,timeslot_id))
    if not stat or stat.assignment_count<=0: return
    teacher=db.get(Teacher,teacher_id)
    weight=teacher.duty_weight if teacher else 1.0
    stat.assignment_count=max(0.0,stat.assignment_count-weight)

def credit_manual_assignment(db:Session, teacher_id:int, timeslot_id:int) -> None:
    """Credits a teacher's weighted assignment counter for a session an administrator
    force-assigned them to by hand, exactly like assign_substitute() credits an automatic
    pick, so a manual override still counts toward the fair-rotation bookkeeping.
    Row-locked the same way assign_substitute() locks its candidates, to stay safe if a
    concurrent request touches the same counter."""
    teacher=db.get(Teacher,teacher_id,with_for_update=True)
    stat=db.get(AssignmentStatistic,(teacher_id,timeslot_id),with_for_update=True)
    if stat: stat.assignment_count+=teacher.duty_weight
    else: db.add(AssignmentStatistic(teacher_id=teacher_id,timeslot_id=timeslot_id,assignment_count=teacher.duty_weight))

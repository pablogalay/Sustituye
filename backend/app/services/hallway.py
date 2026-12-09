"""Corridor (hallway) guard duties.

Reads and writes are deliberately separate:

* ``read_hallway_roster`` only reads. It returns the posts already stored and marks the
  ones not generated yet (``generated: False``) without creating or staffing anything,
  so looking at a day (past, present or future) never alters the roster or the load
  counters.
* ``assign_hallway_duties`` (one session) and ``ensure_hallway_duties_for_date`` (a whole
  day) are the explicit write operations: they create the missing posts, release whoever
  became absent or is now covering a class, and fill the empty posts. They are only
  called from write endpoints (absence changes and POST /hallway-duties/generate).
"""
import random
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from ..models import Availability, HallwayDuty, Teacher, TimeSlot
from .sessions import WEEKDAYS, absent_teacher_ids, check_session, other_session_hallway_teacher_ids, substituting_teacher_ids

# Corridor posts that must be staffed in every session, in the order they are filled
# once the substitutions of that session are already covered.
HALLWAY_POSTS = ('GROUND', 'FIRST', 'SECOND')
HALLWAY_POST_LABELS = {'GROUND': 'Pasillo planta baja', 'FIRST': 'Pasillo primera planta', 'SECOND': 'Pasillo segunda planta'}


def _free_teachers(db:Session, day, timeslot_id) -> list[tuple[Teacher,str]]:
    """Teachers with duty availability in a session who, at any moment of its real interval
    on that date, are neither absent, nor covering a class, nor holding a corridor post of
    another overlapping session (Phase 1B.1: real time, not only the same timeslot)."""
    occupied = substituting_teacher_ids(day, timeslot_id)
    absent = absent_teacher_ids(day, timeslot_id)
    corridor = other_session_hallway_teacher_ids(day, timeslot_id)
    return db.execute(select(Teacher,Availability.duty_type).join(Availability, Availability.teacher_id==Teacher.id).where(Availability.timeslot_id==timeslot_id, Teacher.active.is_(True), Teacher.id.not_in(absent), Teacher.id.not_in(occupied), Teacher.id.not_in(corridor))).all()


def _hallway_duty_counts(db:Session, teacher_ids) -> dict[int,float]:
    """Corridor duty load already done per teacher, weighted the same way as
    substitutions: each past duty contributes the duty_weight recorded for it."""
    if not teacher_ids: return {}
    rows = db.execute(select(HallwayDuty.teacher_id, func.sum(HallwayDuty.weight)).where(HallwayDuty.teacher_id.in_(teacher_ids)).group_by(HallwayDuty.teacher_id)).all()
    return {teacher_id:float(total or 0) for teacher_id,total in rows}


def assign_hallway_duties(db:Session, day, timeslot_id) -> list[HallwayDuty]:
    """Keep the three corridor posts of one session staffed with the teachers left free.

    Substitutions always come first: whoever became absent or is now covering a class is
    released from their post, and the empty posts are filled again in order (ground floor,
    first floor, second floor) while free teachers remain. Posts held by someone who is
    still free are kept, so an already published roster is not reshuffled needlessly.

    Raises InvalidSession when ``day`` is a weekend or not the weekday of the timeslot
    (Phase 1B.1): posts are never created for a session that does not exist that day.
    Callers restaffing the session of an existing record check session_is_valid() first,
    so records stored with an incompatible session are left untouched.
    """
    check_session(db,day,timeslot_id)
    candidates=_free_teachers(db,day,timeslot_id)
    free_ids={teacher.id for teacher,_ in candidates}
    posts_of_session=select(HallwayDuty).where(HallwayDuty.date==day, HallwayDuty.timeslot_id==timeslot_id)
    duties={x.post:x for x in db.scalars(posts_of_session)}
    missing=[post for post in HALLWAY_POSTS if post not in duties]
    if missing:
        # Two requests may open the same session at once; the unique constraint stops the
        # duplicate inside a savepoint, so the outer transaction survives and the posts
        # created by the other request are used instead.
        try:
            with db.begin_nested():
                for post in missing: db.add(HallwayDuty(date=day,timeslot_id=timeslot_id,post=post))
        except IntegrityError as error:
            # Only the race on uq_hallway_duty_post (another transaction created the posts
            # first) is expected here; anything else (e.g. ck_session_weekday) propagates.
            if getattr(getattr(error,'orig',None),'sqlstate','23505')!='23505': raise
        duties={x.post:x for x in db.scalars(posts_of_session)}
    for post in HALLWAY_POSTS:
        duty=duties[post]
        if duty.teacher_id is not None and duty.teacher_id not in free_ids: duty.teacher_id=None
    taken={x.teacher_id for x in duties.values() if x.teacher_id is not None}
    counts=_hallway_duty_counts(db,free_ids)
    for post in HALLWAY_POSTS:
        if duties[post].teacher_id is not None: continue
        # A Support Guard covers a corridor only when every Guard is already busy.
        pool=[t for t,kind in candidates if kind=='GUARD' and t.id not in taken] or [t for t,kind in candidates if kind=='SUPPORT' and t.id not in taken]
        if not pool: break
        lowest=min(counts.get(t.id,0) for t in pool)
        chosen=random.choice([t for t in pool if counts.get(t.id,0)==lowest])
        duties[post].teacher_id=chosen.id; duties[post].weight=chosen.duty_weight; taken.add(chosen.id); counts[chosen.id]=counts.get(chosen.id,0)+chosen.duty_weight
    db.flush()
    return [duties[post] for post in HALLWAY_POSTS]


def ensure_hallway_duties_for_date(db:Session, day) -> list[HallwayDuty]:
    """Staff the corridor posts of every session of one school day."""
    if day.weekday() >= len(WEEKDAYS): return []
    slots=db.scalars(select(TimeSlot).where(TimeSlot.weekday==WEEKDAYS[day.weekday()]).order_by(TimeSlot.period_number)).all()
    return [duty for slot in slots for duty in assign_hallway_duties(db,day,slot.id)]


def school_slots_for(db:Session, day) -> list[TimeSlot]:
    """Sessions of the weekday of ``day`` ordered by period; empty at weekends."""
    if day.weekday() >= len(WEEKDAYS): return []
    return db.scalars(select(TimeSlot).where(TimeSlot.weekday==WEEKDAYS[day.weekday()]).order_by(TimeSlot.period_number)).all()


def read_hallway_roster(db:Session, day) -> list[dict]:
    """Read-only view of one day's corridor roster: one entry per session and post, in
    period order and then ground/first/second floor. Posts already stored carry their id
    and teacher; posts not generated yet come back with ``id``/``teacher_id`` set to None
    and ``generated`` False. Never writes."""
    slots=school_slots_for(db,day)
    if not slots: return []
    stored={(x.timeslot_id,x.post):x for x in db.scalars(select(HallwayDuty).where(HallwayDuty.date==day,HallwayDuty.timeslot_id.in_([s.id for s in slots])))}
    roster=[]
    for slot in slots:
        for post in HALLWAY_POSTS:
            duty=stored.get((slot.id,post))
            roster.append({'id':duty.id if duty else None,'date':day,'timeslot_id':slot.id,'post':post,'label':HALLWAY_POST_LABELS[post],
                           'teacher_id':duty.teacher_id if duty else None,'generated':duty is not None})
    return roster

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
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, undefer
from ..models import Availability, HallwayDuty, Teacher, TimeSlot
from .closures import closure_of
from .commitments import CommitmentRequiresAdmin, assignment_of, open_assignment, release, released_by, requires_admin, year_closed
from .load import hallway_loads
from .operations import Recorder
from .sessions import WEEKDAYS, absent_teacher_ids, busy_teacher_ids, check_session, session_ended

# Corridor posts that must be staffed in every session, in the order they are filled
# once the substitutions of that session are already covered.
HALLWAY_POSTS = ('GROUND', 'FIRST', 'SECOND')
HALLWAY_POST_LABELS = {'GROUND': 'Pasillo planta baja', 'FIRST': 'Pasillo primera planta', 'SECOND': 'Pasillo segunda planta'}


def _free_teachers(db:Session, day, timeslot_id) -> list[tuple[Teacher,str]]:
    """Teachers with duty availability in a session who, at any moment of its real interval
    on that date, are neither absent, nor covering a class, nor holding a corridor post of
    another overlapping session (Phase 1B.1: real time, not only the same timeslot)."""
    absent = absent_teacher_ids(day, timeslot_id)
    busy = busy_teacher_ids(day, timeslot_id)
    return db.execute(select(Teacher,Availability.duty_type).join(Availability, Availability.teacher_id==Teacher.id).where(Availability.timeslot_id==timeslot_id, Teacher.active.is_(True), Teacher.id.not_in(absent), Teacher.id.not_in(busy))
                      .execution_options(populate_existing=True)).all()


def _create_missing_posts(db:Session, recorder:Recorder, day, timeslot_id, posts_of_session) -> dict[str,HallwayDuty]:
    duties={x.post:x for x in db.scalars(posts_of_session)}
    missing=[post for post in HALLWAY_POSTS if post not in duties]
    if not missing: return duties
    operation=recorder.operation  # written before the savepoint, which may be rolled back
    # Two requests may open the same session at once; the unique constraint stops the
    # duplicate inside a savepoint, so the outer transaction survives and the posts
    # created by the other request are used instead.
    try:
        with db.begin_nested():
            for post in missing:
                db.add(HallwayDuty(date=day,timeslot_id=timeslot_id,post=post,status='ACTIVE',source='GENERATED',
                                   generated_operation_id=operation.id,generated_at=operation.occurred_at))
    except IntegrityError as error:
        # Only the race on uq_hallway_duty_post (another transaction created the posts
        # first) is expected here; anything else (e.g. ck_session_weekday) propagates.
        if getattr(getattr(error,'orig',None),'sqlstate','23505')!='23505': raise
    return {x.post:x for x in db.scalars(posts_of_session)}


def assign_hallway_duties(db:Session, recorder:Recorder, day, timeslot_id) -> list[HallwayDuty]:
    """Keep the three corridor posts of one session staffed with the teachers left free.

    Substitutions always come first: whoever became absent or is now covering a class is
    released from their post, and the empty posts are filled again in order (ground floor,
    first floor, second floor) while free teachers remain. Posts held by someone who is
    still free are kept, so an already published roster is not reshuffled needlessly.

    Raises InvalidSession when ``day`` is a weekend or not the weekday of the timeslot
    (Phase 1B.1): posts are never created for a session that does not exist that day.
    Callers restaffing the session of an existing record check session_is_valid() first,
    so records stored with an incompatible session are left untouched.

    A holder whose assignment only an administrator can release (LEGACY, closed, ended)
    keeps the post, unless they are absent or covering a class: then CommitmentRequiresAdmin
    (design 2.3 and 7.6).

    A session that has ended is left as it was: a post created or staffed now would record a
    duty nobody did, and D-14 would not let anyone release it. So is one of a closed year (R2-07),
    and one of a day without class (017).
    """
    slot=check_session(db,day,timeslot_id)
    db.flush()
    if session_ended(day,slot.end_time) or year_closed(db,day) or closure_of(db,day) is not None:
        stored={x.post:x for x in db.scalars(select(HallwayDuty).where(HallwayDuty.date==day,HallwayDuty.timeslot_id==timeslot_id))}
        return [stored[post] for post in HALLWAY_POSTS if post in stored]
    candidates=_free_teachers(db,day,timeslot_id)
    free_ids={teacher.id for teacher,_ in candidates}
    duties=_create_missing_posts(db,recorder,day,timeslot_id,
                                 select(HallwayDuty).where(HallwayDuty.date==day,HallwayDuty.timeslot_id==timeslot_id).options(undefer(HallwayDuty.status)))
    held={post:assignment_of(db,duties[post]) for post in HALLWAY_POSTS}
    leaving={post:a for post,a in held.items() if a is not None and a.teacher_id not in free_ids}
    fixed=[a for a in leaving.values() if requires_admin(a)]
    if fixed:
        conflicting=set(db.scalars(absent_teacher_ids(day,timeslot_id)))|set(db.scalars(busy_teacher_ids(day,timeslot_id)))
        if any(a.teacher_id in conflicting for a in fixed): raise CommitmentRequiresAdmin(a for a in fixed if a.teacher_id in conflicting)
    for post,assignment in leaving.items():
        if assignment in fixed: continue
        release(db,recorder,[assignment],'REASSIGNED'); held[post]=None
    taken={a.teacher_id for a in held.values() if a is not None}
    loads=hallway_loads(db,free_ids)
    for post in HALLWAY_POSTS:
        if held[post] is not None or duties[post].status=='CANCELLED': continue
        # A Support Guard covers a corridor only when every Guard is already busy.
        pool=[row for row in candidates if row[1]=='GUARD' and row[0].id not in taken] or [row for row in candidates if row[1]=='SUPPORT' and row[0].id not in taken]
        if not pool: break
        lowest=min(loads.get(teacher.id,0) for teacher,_ in pool)
        chosen,kind=random.choice([row for row in pool if loads.get(row[0].id,0)==lowest])
        # A post left empty by this same operation (here or by a substitution) is a cascade.
        previous=released_by(db,recorder,duties[post])
        open_assignment(db,recorder,duties[post],chosen.id,mode='CASCADE' if previous else 'AUTO',availability_type=kind,weight=chosen.duty_weight,replaces=previous)
        taken.add(chosen.id); loads[chosen.id]=loads.get(chosen.id,0)+chosen.duty_weight
    return [duties[post] for post in HALLWAY_POSTS]


def ensure_hallway_duties_for_date(db:Session, recorder:Recorder, day) -> list[HallwayDuty]:
    """Staff the corridor posts of every session of one school day."""
    return [duty for slot in school_slots_for(db,day) for duty in assign_hallway_duties(db,recorder,day,slot.id)]


def school_slots_for(db:Session, day) -> list[TimeSlot]:
    """Sessions of the weekday of ``day`` ordered by period; empty at weekends."""
    if day.weekday() >= len(WEEKDAYS): return []
    return db.scalars(select(TimeSlot).where(TimeSlot.weekday==WEEKDAYS[day.weekday()]).order_by(TimeSlot.period_number)).all()


def read_hallway_roster(db:Session, day) -> list[dict]:
    """Read-only view of one day's corridor roster: one entry per session and post, in
    period order and then ground/first/second floor. Posts already stored carry their id
    and teacher; posts not generated yet come back with ``id``/``teacher_id`` set to None
    and ``generated`` False; one ``cancelled`` stays empty. A day without class has none: nothing
    is in force on it. Never writes."""
    slots=school_slots_for(db,day)
    if not slots or closure_of(db,day) is not None: return []
    stored={(x.timeslot_id,x.post):x for x in db.scalars(select(HallwayDuty).where(HallwayDuty.date==day,HallwayDuty.timeslot_id.in_([s.id for s in slots])).options(undefer(HallwayDuty.status)))}
    roster=[]
    for slot in slots:
        for post in HALLWAY_POSTS:
            duty=stored.get((slot.id,post))
            roster.append({'id':duty.id if duty else None,'date':day,'timeslot_id':slot.id,'post':post,'label':HALLWAY_POST_LABELS[post],
                           'teacher_id':duty.teacher_id if duty else None,'generated':duty is not None,'cancelled':duty is not None and duty.status=='CANCELLED'})
    return roster

"""Corridor duty roster: a read-only query and an explicit generation operation."""
from datetime import date
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..core.clock import today_local
from ..core.deps import require_admin
from ..database import get_db
from ..models import HallwayDuty,TimeSlot
from ..services.closures import closure_of, require_open_day
from ..services.commitments import SessionEnded, academic_year_id, cancel_need
from ..services.operations import Recorder, actor_of
from ..services.sessions import DAY_NAMES_ES, WEEKDAYS, session_ended, weekday_name
from ..services import HALLWAY_POST_LABELS, HALLWAY_POSTS, ensure_hallway_duties_for_date, lock_loads, lock_sessions, retried, read_hallway_roster, school_slots_for

router=APIRouter()


def _roster_response(db:Session, target:date) -> dict:
    roster=read_hallway_roster(db,target); closure=closure_of(db,target)
    return {'date':target,'closed_reason':closure.reason if closure else None,'posts':[{'post':post,'label':HALLWAY_POST_LABELS[post]} for post in HALLWAY_POSTS],
            'duties':roster,'pending_count':sum(not x['generated'] for x in roster)}


@router.get('/hallway-duties')
def hallway_duties(request:Request,day:date|None=None,db:Session=Depends(get_db)):
    """Corridor duty roster of one school day (default: today in Madrid), visible to the
    whole staff. Read-only: it shows the posts as stored and lists the ones not generated
    yet with ``generated: false`` and ``id``/``teacher_id`` null. Viewing a day never
    creates, staffs or reshuffles posts, so it cannot alter the load counters."""
    return _roster_response(db,day or today_local())


@router.post('/hallway-duties/generate')
@retried
def generate_hallway_duties(request:Request,day:date|None=None,db:Session=Depends(get_db)):
    """Explicit write: creates the missing posts of a school day (default: today in
    Madrid), releases whoever became absent or now covers a class, and fills the empty
    posts with the same algorithm used after every absence change. Existing assignments
    of teachers who are still free are kept. Past days are frozen and rejected."""
    require_admin(request)
    target=day or today_local()
    if target<today_local(): raise HTTPException(409,'No se pueden generar guardias de pasillo de fechas pasadas')
    if not school_slots_for(db,target):
        # AUD-06: a weekend and a school day without timeslots are different problems (the
        # second one is missing configuration), told apart by message and ``code``.
        day_name=DAY_NAMES_ES[weekday_name(target)]
        if target.weekday()>=len(WEEKDAYS):
            detail,code=f'La fecha {target.isoformat()} es {day_name}: no hay sesiones lectivas en fin de semana','weekend_no_sessions'
        else:
            detail,code=f'La fecha {target.isoformat()} es {day_name}, pero no hay ninguna sesión configurada para ese día de la semana','no_sessions_configured'
        return JSONResponse(status_code=422,content={'detail':detail,'code':code})
    sessions=[(target,slot.id) for slot in school_slots_for(db,target)]
    lock_sessions(db,*sessions); lock_loads(db,sessions)
    require_open_day(db,target)
    academic_year_id(db,target)  # 422 if no academic year contains the date
    ensure_hallway_duties_for_date(db,Recorder(db,'HALLWAY_GENERATE',actor_of(request.state.user)),target)
    db.commit()
    return _roster_response(db,target)


@router.delete('/hallway-duties',status_code=204)
@retried
def cancel_hallway_duties(day:date,request:Request,db:Session=Depends(get_db)):
    """Cancels every corridor post of a day, with its duties, before marking it as without class:
    all of them or none. Refused if a session has ended or a duty needs a correction first. A
    cancelled post is never in force again; the ones not generated yet can still be, until the
    day is marked."""
    require_admin(request)
    if day<today_local(): raise HTTPException(409,'No se pueden anular guardias de pasillo de fechas pasadas')
    posts=select(HallwayDuty).where(HallwayDuty.date==day,HallwayDuty.status.is_distinct_from('CANCELLED')).order_by(HallwayDuty.id)
    sessions={(day,slot.id) for slot in school_slots_for(db,day)}|{(day,x.timeslot_id) for x in db.scalars(posts)}
    lock_sessions(db,*sessions); lock_loads(db,sessions)
    held=db.scalars(posts).all()
    # First of all: correcting a duty would be for nothing if the day cannot be cancelled anyway.
    if any(session_ended(day,db.get(TimeSlot,post.timeslot_id).end_time) for post in held): raise SessionEnded()
    recorder=Recorder(db,'HALLWAY_CANCEL',actor_of(request.state.user))
    for post in held: cancel_need(db,recorder,post)
    db.commit()

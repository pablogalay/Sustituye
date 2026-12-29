"""Corridor duty roster: a read-only query and an explicit generation operation."""
from datetime import date
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from ..core.clock import today_local
from ..core.deps import require_admin
from ..database import get_db
from ..services.commitments import academic_year_id
from ..services.operations import Recorder, actor_of
from ..services.sessions import DAY_NAMES_ES, WEEKDAYS, weekday_name
from ..services import HALLWAY_POST_LABELS, HALLWAY_POSTS, ensure_hallway_duties_for_date, lock_loads, lock_sessions, retried, read_hallway_roster, school_slots_for

router=APIRouter()


def _roster_response(db:Session, target:date) -> dict:
    roster=read_hallway_roster(db,target)
    return {'date':target,'posts':[{'post':post,'label':HALLWAY_POST_LABELS[post]} for post in HALLWAY_POSTS],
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
    academic_year_id(db,target)  # 422 if no academic year contains the date
    ensure_hallway_duties_for_date(db,Recorder(db,'HALLWAY_GENERATE',actor_of(request.state.user)),target)
    db.commit()
    return _roster_response(db,target)

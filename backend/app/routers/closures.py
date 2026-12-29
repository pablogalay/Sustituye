"""The calendar of days without class (Phase 1C.6). Only for administrators."""
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from ..core.clock import today_local
from ..core.deps import require_admin
from ..database import get_db
from ..models import SchoolClosure
from ..schemas import SchoolClosureIn, SchoolClosureOut
from ..services import retried
from ..services.closures import close_days, in_force, withdraw
from ..services.commitments import open_academic_year_id
from ..services.locking import lock_dates
from ..services.operations import Recorder, actor_of
from ..services.sessions import WEEKDAYS

router=APIRouter()


@router.get('/school-closures',response_model=list[SchoolClosureOut])
def school_closures(request:Request,db:Session=Depends(get_db)):
    """The days without class in force, in order of date."""
    require_admin(request)
    return in_force(db)


@router.post('/school-closures',response_model=list[SchoolClosureOut],status_code=201)
@retried
def create_school_closures(payload:SchoolClosureIn,request:Request,db:Session=Depends(get_db)):
    """Marks a day, or every weekday of a range, as without class: all of them or none. Refused
    if any has an absence or a corridor post in force, which must be cancelled first. A day
    already marked stays as it was, so repeating it changes nothing."""
    require_admin(request)
    if payload.starts_on<today_local(): raise HTTPException(409,'No se pueden marcar días que ya han pasado')
    days=[payload.starts_on+timedelta(days=n) for n in range((payload.ends_on-payload.starts_on).days+1)]
    days=[day for day in days if day.weekday()<len(WEEKDAYS)]
    if not days: raise HTTPException(422,'Esas fechas son de fin de semana: ya no hay clase')
    lock_dates(db,*days)
    for day in days: open_academic_year_id(db,day)  # 422 without one, 409 if it is closed
    close_days(db,Recorder(db,'SCHOOL_CLOSURE_CREATE',actor_of(request.state.user)),days,payload.reason)
    db.commit()
    return [closure for closure in in_force(db) if payload.starts_on<=closure.date<=payload.ends_on]


@router.delete('/school-closures/{closure_id}',status_code=204)
@retried
def withdraw_school_closure(closure_id:int,request:Request,db:Session=Depends(get_db)):
    """The day has class again. Nothing is erased, and repeating it changes nothing. The corridor
    posts cancelled to be able to mark the day do not come back (a cancelled need never does)."""
    require_admin(request)
    closure=db.get(SchoolClosure,closure_id)
    if closure is None: raise HTTPException(404,'School closure not found')
    if closure.date<today_local(): raise HTTPException(409,'Ese día ya ha pasado y no se puede cambiar')
    lock_dates(db,closure.date); db.refresh(closure)
    if closure.cancelled_operation_id is not None: return
    withdraw(db,Recorder(db,'SCHOOL_CLOSURE_CANCEL',actor_of(request.state.user)),closure)
    db.commit()

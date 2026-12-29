"""Per-teacher load statistics, its manual adjustments, and the daily dashboard.
The load comes from v_teacher_load (Phase 1C.2). The two GET only read: the dashboard shows the corridor roster as stored."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..core import idempotency
from ..core.clock import today_local
from ..core.deps import require_admin
from ..database import get_db
from ..models import Absence, Teacher, TimeSlot
from ..schemas import LoadAdjustmentIn, LoadAdjustmentOut
from ..services import lock_teachers, read_hallway_roster, retried
from ..services.closures import closure_of
from ..services.commitments import open_academic_year_id
from ..services.load import adjust, all_loads, hallway_loads, substitution_loads
from ..services.operations import Recorder, actor_of

router=APIRouter()

@router.get('/statistics')
def statistics(request:Request,db:Session=Depends(get_db)):
    user=request.state.user
    teachers=db.scalars(select(Teacher).order_by(Teacher.last_name)).all()
    if user.get('role') == 'teacher': teachers=[t for t in teachers if t.id==user.get('teacher_id')]
    slots={x.id:x for x in db.scalars(select(TimeSlot)).all()}; loads=all_loads(db)
    stats=[x for x in loads if x.activity_type=='SUBSTITUTION']; hallway={x.teacher_id:float(x.load) for x in loads if x.activity_type=='HALLWAY'}
    return [{'teacher':{'id':t.id,'name':f'{t.first_name} {t.last_name}','duty_weight':t.duty_weight},'total':sum(float(x.load) for x in stats if x.teacher_id==t.id),'hallway_total':hallway.get(t.id,0),'by_slot':[{'timeslot_id':x.timeslot_id,'label':f'{slots[x.timeslot_id].weekday} P{slots[x.timeslot_id].period_number}','count':float(x.load)} for x in stats if x.teacher_id==t.id]} for t in teachers]
@router.post('/load-adjustments',response_model=LoadAdjustmentOut,status_code=201)
@retried
def adjust_load(payload:LoadAdjustmentIn,request:Request,db:Session=Depends(get_db)):
    """An administrator adds load to a teacher or takes it (design 7.5), with a reason, in the
    current academic year. It is never edited nor deleted: the opposite one undoes it. With an
    Idempotency-Key, sending it again answers the same without repeating it."""
    require_admin(request)
    owned=None
    key=idempotency.parse_key(request.headers.get(idempotency.HEADER))
    if key is not None:
        scope=idempotency.actor_scope(request.state.user)
        outcome=idempotency.claim(db,scope=scope,route=idempotency.ROUTE_LOAD_ADJUSTMENT,key=key,
                                  request_hash=idempotency.fingerprint('POST',idempotency.ROUTE_LOAD_ADJUSTMENT,{},payload.model_dump(mode='json'),scope))
        if isinstance(outcome,idempotency.Replay): return idempotency.replay_response(outcome)
        owned=outcome
    lock_teachers(db,payload.teacher_id)  # nobody chooses with the load that is being changed
    if not db.get(Teacher,payload.teacher_id): raise HTTPException(404,'Teacher not found')
    if payload.timeslot_id is not None and not db.get(TimeSlot,payload.timeslot_id): raise HTTPException(404,'Session not found')
    recorder=Recorder(db,'LOAD_ADJUSTMENT',actor_of(request.state.user),payload.reason)
    row=adjust(db,recorder,academic_year_id=open_academic_year_id(db,today_local()),teacher_id=payload.teacher_id,
               activity_type=payload.activity_type,timeslot_id=payload.timeslot_id,amount=payload.amount)
    loads=hallway_loads(db,[row.teacher_id]) if row.timeslot_id is None else substitution_loads(db,row.timeslot_id,[row.teacher_id])
    body=LoadAdjustmentOut(id=row.id,teacher_id=row.teacher_id,activity_type=row.activity_type,timeslot_id=row.timeslot_id,amount=row.amount,load=loads[row.teacher_id]).model_dump(mode='json')
    if owned is not None: idempotency.complete(db,owned,201,body,operation_id=recorder.id)
    db.commit()
    return JSONResponse(status_code=201,content=body)
@router.get('/dashboard')
def dashboard(request:Request,db:Session=Depends(get_db)):
    """Today's (Madrid) absences and corridor roster. Read-only: posts not generated yet
    are reported with generated=False and counted in hallway_pending_count instead of
    being created here; POST /hallway-duties/generate is the explicit way to create them."""
    require_admin(request)
    today=today_local(); closure=closure_of(db,today); rows=db.scalars(select(Absence).where(Absence.date==today,Absence.status.is_distinct_from('CANCELLED'))).all()
    roster=read_hallway_roster(db,today)
    return {'date':today,'closed_reason':closure.reason if closure else None,'substitutions':rows,'absence_count':len(rows),'covering_count':sum(x.substitute_teacher_id is not None for x in rows),'unassigned_count':sum(x.substitute_teacher_id is None for x in rows),
            'hallway_duties':[{'timeslot_id':x['timeslot_id'],'post':x['post'],'label':x['label'],'teacher_id':x['teacher_id'],'generated':x['generated'],'cancelled':x['cancelled']} for x in roster],
            'hallway_uncovered_count':sum(x['generated'] and not x['cancelled'] and x['teacher_id'] is None for x in roster),
            'hallway_pending_count':sum(not x['generated'] for x in roster)}

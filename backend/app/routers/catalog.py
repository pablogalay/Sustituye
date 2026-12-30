"""Reference data: sessions, groups, classrooms and weekly duty availability."""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import case, select
from sqlalchemy.orm import Session
from ..core.deps import require_admin
from ..database import get_db
from ..models import Availability, ClassGroup, Classroom, Teacher, TimeSlot
from ..schemas import AvailabilityIn, TimeSlotOut
from ..services import lock_teachers, retried

router=APIRouter()

@router.get('/timeslots',response_model=list[TimeSlotOut])
def timeslots(db:Session=Depends(get_db)):
    weekdays=case({'Monday':1,'Tuesday':2,'Wednesday':3,'Thursday':4,'Friday':5},value=TimeSlot.weekday,else_=6)
    return db.scalars(select(TimeSlot).order_by(weekdays,TimeSlot.period_number)).all()
@router.get('/groups')
def groups(db:Session=Depends(get_db)): return db.scalars(select(ClassGroup).order_by(ClassGroup.name)).all()
@router.get('/classrooms')
def classrooms(db:Session=Depends(get_db)): return db.scalars(select(Classroom).order_by(Classroom.name)).all()
@router.get('/availability')
def availability(db:Session=Depends(get_db)): return [{'teacher_id':x.teacher_id,'timeslot_id':x.timeslot_id,'duty_type':x.duty_type} for x in db.scalars(select(Availability)).all()]
@router.put('/availability')
@retried
def set_availability(payload:AvailabilityIn,request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    lock_teachers(db,payload.teacher_id)
    if not db.get(Teacher,payload.teacher_id): raise HTTPException(404,'Teacher not found')
    valid_slots=set(db.scalars(select(TimeSlot.id)).all())
    if any(x.timeslot_id not in valid_slots or x.duty_type not in {'GUARD','SUPPORT'} for x in payload.entries): raise HTTPException(422,'Invalid duty availability')
    db.query(Availability).filter_by(teacher_id=payload.teacher_id).delete()
    db.add_all([Availability(teacher_id=payload.teacher_id,timeslot_id=x.timeslot_id,duty_type=x.duty_type) for x in payload.entries]); db.commit(); return {'ok':True}

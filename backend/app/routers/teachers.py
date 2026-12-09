"""Teacher accounts (administrator-managed)."""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from ..auth import hash_password
from ..core.deps import require_admin
from ..database import get_db
from ..models import Absence, AssignmentStatistic, Availability, HallwayDuty, Teacher
from ..schemas import TeacherIn, TeacherOut

router=APIRouter()

@router.get('/teachers',response_model=list[TeacherOut])
def teachers(request:Request,db:Session=Depends(get_db)):
    return db.scalars(select(Teacher).order_by(Teacher.last_name)).all()
@router.post('/teachers',response_model=TeacherOut,status_code=201)
def create_teacher(payload:TeacherIn,request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    if not payload.password or len(payload.password) < 8: raise HTTPException(422,'A teacher password must contain at least 8 characters')
    values=payload.model_dump(exclude={'password'})
    item=Teacher(**values,password_hash=hash_password(payload.password) if payload.password else None); db.add(item); db.commit(); db.refresh(item); return item
@router.put('/teachers/{teacher_id}',response_model=TeacherOut)
def update_teacher(teacher_id:int,payload:TeacherIn,request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    item=db.get(Teacher,teacher_id)
    if not item: raise HTTPException(404,'Teacher not found')
    for key,value in payload.model_dump(exclude={'password'}).items(): setattr(item,key,value)
    if payload.password:
        if len(payload.password) < 8: raise HTTPException(422,'A teacher password must contain at least 8 characters')
        item.password_hash=hash_password(payload.password)
    db.commit(); return item
@router.delete('/teachers/{teacher_id}',status_code=204)
def delete_teacher(teacher_id:int,request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    item=db.get(Teacher,teacher_id)
    if not item: raise HTTPException(404,'Teacher not found')
    related_absences=db.scalar(select(Absence.id).where(or_(Absence.absent_teacher_id==teacher_id,Absence.substitute_teacher_id==teacher_id)))
    if related_absences:
        raise HTTPException(409,'No se puede eliminar este profesor porque tiene ausencias o sustituciones asociadas')
    # Inside the try: on PostgreSQL the history schema (009) makes these statements fail
    # with an IntegrityError when the teacher has history (corridor posts cannot be deleted,
    # assignments and opening balances RESTRICT the teacher), which must answer 409.
    try:
        db.query(Availability).filter(Availability.teacher_id==teacher_id).delete(synchronize_session=False)
        db.query(AssignmentStatistic).filter(AssignmentStatistic.teacher_id==teacher_id).delete(synchronize_session=False)
        db.query(HallwayDuty).filter(HallwayDuty.teacher_id==teacher_id).delete(synchronize_session=False)
        db.delete(item)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409,'No se puede eliminar este profesor porque tiene registros relacionados')

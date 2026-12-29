"""Teacher accounts (administrator-managed)."""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from ..auth import hash_password
from ..core.deps import require_admin
from ..database import get_db
from ..models import Absence, Availability, DutyAssignment, Teacher
from ..schemas import TeacherIn, TeacherOut
from ..services import lock_teachers, retried
from ..services.commitments import CommitmentError, pending_commitments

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
@retried
def update_teacher(teacher_id:int,payload:TeacherIn,request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    # Locked first, like whoever gives duties: none is given between the check and the change,
    # and nobody chooses with a weight that is being changed.
    lock_teachers(db,teacher_id)
    item=db.get(Teacher,teacher_id)
    if not item: raise HTTPException(404,'Teacher not found')
    if item.active and not payload.active:  # D-25
        pending=pending_commitments(db,teacher_id)
        if pending:
            raise CommitmentError('No se puede desactivar este profesor: tiene sustituciones o guardias de pasillo pendientes. Reasígnalas antes.','TEACHER_HAS_COMMITMENTS',
                                  assignments=[{'id':a.id,'activity_type':a.activity_type,'date':a.session_date.isoformat(),'timeslot_id':a.timeslot_id} for a in pending])
    for key,value in payload.model_dump(exclude={'password'}).items(): setattr(item,key,value)
    if payload.password:
        if len(payload.password) < 8: raise HTTPException(422,'A teacher password must contain at least 8 characters')
        item.password_hash=hash_password(payload.password)
    db.commit(); return item
@router.delete('/teachers/{teacher_id}',status_code=204)
@retried
def delete_teacher(teacher_id:int,request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    lock_teachers(db,teacher_id)
    item=db.get(Teacher,teacher_id)
    if not item: raise HTTPException(404,'Teacher not found')
    related_absences=db.scalar(select(Absence.id).where(Absence.absent_teacher_id==teacher_id).limit(1))
    related_assignments=db.scalar(select(DutyAssignment.id).where(DutyAssignment.teacher_id==teacher_id).limit(1))
    if related_absences or related_assignments:
        raise HTTPException(409,'No se puede eliminar este profesor porque tiene ausencias o sustituciones asociadas')
    # Inside the try: any other history of the teacher (opening balances, operations) makes
    # PostgreSQL refuse the deletion with an IntegrityError, which must answer 409.
    try:
        db.query(Availability).filter(Availability.teacher_id==teacher_id).delete(synchronize_session=False)
        db.delete(item)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409,'No se puede eliminar este profesor porque tiene registros relacionados')

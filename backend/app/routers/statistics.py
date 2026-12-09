"""Read-only aggregates: per-teacher load statistics and the daily dashboard.
Neither endpoint writes: the dashboard shows the corridor roster as stored."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from ..core.clock import today_local
from ..core.deps import require_admin
from ..database import get_db
from ..models import Absence, AssignmentStatistic, HallwayDuty, Teacher, TimeSlot
from ..services import read_hallway_roster

router=APIRouter()

@router.get('/statistics')
def statistics(request:Request,db:Session=Depends(get_db)):
    user=request.state.user
    teachers=db.scalars(select(Teacher).order_by(Teacher.last_name)).all()
    if user.get('role') == 'teacher': teachers=[t for t in teachers if t.id==user.get('teacher_id')]
    slots={x.id:x for x in db.scalars(select(TimeSlot)).all()}; stats=db.scalars(select(AssignmentStatistic)).all()
    hallway={teacher_id:float(total or 0) for teacher_id,total in db.execute(select(HallwayDuty.teacher_id,func.sum(HallwayDuty.weight)).where(HallwayDuty.teacher_id.is_not(None)).group_by(HallwayDuty.teacher_id)).all()}
    return [{'teacher':{'id':t.id,'name':f'{t.first_name} {t.last_name}','duty_weight':t.duty_weight},'total':sum(x.assignment_count for x in stats if x.teacher_id==t.id),'hallway_total':hallway.get(t.id,0),'by_slot':[{'timeslot_id':x.timeslot_id,'label':f'{slots[x.timeslot_id].weekday} P{slots[x.timeslot_id].period_number}','count':x.assignment_count} for x in stats if x.teacher_id==t.id]} for t in teachers]
@router.get('/dashboard')
def dashboard(request:Request,db:Session=Depends(get_db)):
    """Today's (Madrid) absences and corridor roster. Read-only: posts not generated yet
    are reported with generated=False and counted in hallway_pending_count instead of
    being created here; POST /hallway-duties/generate is the explicit way to create them."""
    require_admin(request)
    today=today_local(); rows=db.scalars(select(Absence).where(Absence.date==today)).all()
    roster=read_hallway_roster(db,today)
    return {'date':today,'substitutions':rows,'absence_count':len(rows),'covering_count':sum(x.substitute_teacher_id is not None for x in rows),'unassigned_count':sum(x.substitute_teacher_id is None for x in rows),
            'hallway_duties':[{'timeslot_id':x['timeslot_id'],'post':x['post'],'label':x['label'],'teacher_id':x['teacher_id'],'generated':x['generated']} for x in roster],
            'hallway_uncovered_count':sum(x['generated'] and x['teacher_id'] is None for x in roster),
            'hallway_pending_count':sum(not x['generated'] for x in roster)}

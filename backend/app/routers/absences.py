"""Absences and their substitutes: registration, automatic and manual assignment,
cascading reassignment, edits, cancellation and listing. Every change is one operation of
the permanent history (Phase 1C.2), written by services.operations and services.commitments."""
import logging
from datetime import date
from types import SimpleNamespace
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from ..core import idempotency
from ..core.clock import today_local
from ..core.deps import require_admin
from ..core.history import OCCUPYING_STATUSES
from ..database import get_db
from ..models import Absence, Availability, ClassGroup, Classroom, DutyAssignment, HallwayDuty, Teacher, TimeSlot
from ..schemas import AbsenceIn, AbsenceManualAssignIn, AbsenceOut, AbsenceUpdateIn, AdminAbsenceUpdateIn, AssignmentAnnulIn, AssignmentOut, AssignmentReleaseIn
from ..services.commitments import CommitmentRequiresAdmin, ReasonRequired, SessionStarted, academic_year_id, annul, assignment_of, cancel_need, confirm, make_teacher_available_for, open_academic_year_id, release_legacy, undo_assignment, year_closed
from ..services.load import adjust
from ..services.operations import Recorder, actor_of, snapshot
from ..services.sessions import absent_teacher_ids, busy_teacher_ids, overlapping_commitments, require_session, session_ended, session_is_valid, session_problem, session_started, teacher_absent_in
from ..services import HALLWAY_POST_LABELS, assign_hallway_duties, assign_manually, assign_substitute, lock_loads, lock_sessions, refill, retried, send_absence_updated_email, send_history_corrected_email, send_substitution_cancelled_email, send_substitution_email

router=APIRouter()
log=logging.getLogger('sustituye.absences')

# AUD-03: the date and session to lock are read before holding any lock, so another request
# may move the absence in between; the lock held would then not protect the row.
ABSENCE_MOVED_CODE='absence_moved_concurrently'
ABSENCE_MOVED_CONFLICT=('La ausencia ha cambiado de fecha o de sesión mientras se procesaba la petición. No se ha guardado ningún cambio: '
                        'actualiza la página y vuelve a intentarlo.')
ABSENCE_CANCELLED_CODE='absence_cancelled'
ABSENCE_CANCELLED_CONFLICT='Esta ausencia está anulada y ya no se puede modificar.'

def _conflict(detail:str,code:str)->JSONResponse:
    return JSONResponse(status_code=409,content={'detail':detail,'code':code})

def _lock_absence_session(db:Session,absence:Absence,*also:tuple[date,int])->JSONResponse|None:
    """Locks the absence's session (and ``also``) and reloads the row. None when the row is
    still in the locked session; otherwise the 409 to return, with the transaction ended."""
    locked=(absence.date,absence.timeslot_id)
    lock_sessions(db,locked,*also); db.refresh(absence)
    if (absence.date,absence.timeslot_id)==locked: return None
    db.rollback()
    return _conflict(ABSENCE_MOVED_CONFLICT,ABSENCE_MOVED_CODE)

def _lock_active_absence(db:Session,absence:Absence,*also:tuple[date,int])->JSONResponse|None:
    """The same, for changes: a cancelled absence never changes again (D-04)."""
    moved=_lock_absence_session(db,absence,*also)
    if moved is not None: return moved
    if absence.status!='CANCELLED': return None
    db.rollback()
    return _conflict(ABSENCE_CANCELLED_CONFLICT,ABSENCE_CANCELLED_CODE)

def _restaff_corridors(db:Session,recorder:Recorder,day:date,*timeslot_ids:int)->None:
    """Corridors of the sessions an operation touched. Not for a record stored with an
    incompatible date/session (Phase 1B.1): that session does not exist that day, and its
    posts are history that must stay untouched."""
    for timeslot_id in dict.fromkeys(timeslot_ids):
        if session_is_valid(db,day,timeslot_id): assign_hallway_duties(db,recorder,day,timeslot_id)

def _as_told(db:Session,absence:Absence)->SimpleNamespace:
    """What an email says of the absence. Frozen before COMMIT, like whom it is for: sending is
    slow, and by then another request may have changed the row (H-08)."""
    group=db.get(ClassGroup,absence.class_group_id); classroom=db.get(Classroom,absence.classroom_id)
    return SimpleNamespace(id=absence.id,date=absence.date,timeslot_id=absence.timeslot_id,absent_teacher_id=absence.absent_teacher_id,
        class_group_name=group.name if group else None,classroom_name=classroom.name if classroom else None,
        task_left=absence.task_left,observations=absence.observations)

def _cascade(db:Session,released:list[DutyAssignment])->list[tuple[SimpleNamespace,int,int|None]]:
    """Before COMMIT: each absence that lost its substitute in passing, who had it and who has
    it now, if anybody. Corridor posts are not announced (they never were, D-15)."""
    found=[]
    for assignment in released:
        if assignment.absence_id is None: continue
        absence=db.get(Absence,assignment.absence_id); held=assignment_of(db,absence)
        found.append((_as_told(db,absence),assignment.teacher_id,held.teacher_id if held is not None else None))
    return found

def _tell_cascade(db:Session,cascade:list[tuple[SimpleNamespace,int,int|None]])->None:
    for absence,before,now in cascade:
        send_substitution_cancelled_email(db,absence,before)
        if now is not None: send_substitution_email(db,absence,now)

def _tell_corrected(db:Session,absence:SimpleNamespace,teacher_id:int,covered:bool)->None:
    send_history_corrected_email(db,teacher_id,absence.date,absence.timeslot_id,
                                 f'sustitución en {absence.class_group_name or "grupo no disponible"}, aula {absence.classroom_name or "no disponible"}',covered=covered)

def _ended(db:Session,absence)->bool: return session_ended(absence.date,db.get(TimeSlot,absence.timeslot_id).end_time)

def _correction(db:Session,request:Request,reason:str|None,kind:str,*sessions:tuple[date,int])->Recorder:
    """The operation of an administrator's change. If any of ``sessions`` has ended, or belongs to
    a closed year (R2-07), it is a CORRECTION, and needs a reason (D-05): it rewrites what the
    history says that happened."""
    if any(session_ended(day,db.get(TimeSlot,timeslot_id).end_time) or year_closed(db,day) for day,timeslot_id in sessions):
        if reason is None: raise ReasonRequired()
        kind='CORRECTION'
    return Recorder(db,kind,actor_of(request.state.user),reason)

def _named(db:Session,model,name:str):
    """The group or classroom with that name, created if it does not exist. Another request may
    be creating it at the same time (R2-06): this one waits for it and takes the same row."""
    found=select(model).where(model.name==name)
    item=db.scalar(found)
    if item is not None: return item
    insert=pg_insert if db.get_bind().dialect.name=='postgresql' else sqlite_insert
    db.execute(insert(model).values(name=name).on_conflict_do_nothing(index_elements=['name']))
    return db.scalars(found).one()

@router.delete('/absences/{absence_id}',status_code=204)
@retried
def delete_absence(absence_id:int,request:Request,db:Session=Depends(get_db)):
    """Cancels the absence and its substitution (design 2.5): nothing is erased, and the
    lists no longer show it. Repeating it changes nothing (204 again). An absence whose
    session has ended is not cancelled (D-05).

    A teacher cancels their own absences, until the session starts (D-12); one whose
    substitute is LEGACY needs an administrator, as in every other change."""
    user=request.state.user
    item=db.get(Absence,absence_id)
    if not item: raise HTTPException(404,'Absence not found')
    teacher=user.get('role')=='teacher'
    if teacher and item.absent_teacher_id!=user.get('teacher_id'): raise HTTPException(403,'Solo puedes anular tus propias ausencias')
    if not teacher: require_admin(request)
    moved=_lock_absence_session(db,item)
    if moved is not None: return moved
    if item.status=='CANCELLED': return
    if teacher and session_started(item.date,db.get(TimeSlot,item.timeslot_id).start_time): raise SessionStarted()
    lock_loads(db,[(item.date,item.timeslot_id)])
    recorder=Recorder(db,'ABSENCE_CANCEL',actor_of(request.state.user))
    held=cancel_need(db,recorder,item)
    # The teacher who was absent (or covering this class) is free again, so the
    # corridor posts of that session are staffed once more with everyone available.
    _restaff_corridors(db,recorder,item.date,item.timeslot_id)
    told=_as_told(db,item)
    db.commit()
    if held is not None: send_substitution_cancelled_email(db,told,held.teacher_id)
@router.post('/absences',response_model=AbsenceOut,status_code=201)
@retried
def create_absence(payload:AbsenceIn,request:Request,db:Session=Depends(get_db)):
    user=request.state.user
    if user.get('role') == 'teacher' and payload.absent_teacher_id != user.get('teacher_id'): raise HTTPException(403,'Teachers can only register their own absence')
    from_sync=user.get('role')=='sync'
    if from_sync!=(payload.external_ref is not None):
        raise HTTPException(422,'external_ref is required from the sync service, and only accepted from it')
    group_name=payload.class_group.strip(); classroom_name=payload.classroom.strip()
    if not group_name or not classroom_name: raise HTTPException(422,'Group and classroom are required')
    # Phase 1C.0a: optional Idempotency-Key. The claim is the first statement of the
    # transaction, before any lock (design v3, 5.4). A repeated request answers the
    # original response here, without writing anything nor sending any email.
    owned=None
    key=payload.external_ref if from_sync else idempotency.parse_key(request.headers.get(idempotency.HEADER))
    if key is not None:
        scope=idempotency.actor_scope(user)
        request_hash=idempotency.fingerprint('POST',idempotency.ROUTE_CREATE_ABSENCE,{},payload.model_dump(mode='json',exclude={'external_ref'}),scope)
        outcome=idempotency.claim(db,scope=scope,route=idempotency.ROUTE_CREATE_ABSENCE,key=key,request_hash=request_hash)
        if isinstance(outcome,idempotency.Replay): return idempotency.replay_response(outcome)
        owned=outcome
    if from_sync:
        # The key is deleted after a while; the absence keeps its reference for ever, cancelled
        # or not (D-29). Every import claims the key first, so nobody else is importing this one.
        imported=db.scalar(select(Absence).where(Absence.source=='SYNC',Absence.external_ref==payload.external_ref))
        if imported is not None:
            body=AbsenceOut.model_validate(imported).model_dump(mode='json')
            idempotency.complete(db,owned,200,body,operation_id=imported.created_operation_id)
            db.commit()
            log.info('SYNC_ALREADY_IMPORTED external_ref=%s absence=%s',payload.external_ref,imported.id)
            return JSONResponse(status_code=200,content=body)
    # Phase 1B.1: the date must fall on the session's weekday and never at a weekend.
    require_session(db,payload.date,payload.timeslot_id)
    lock_sessions(db,(payload.date,payload.timeslot_id))
    lock_loads(db,[(payload.date,payload.timeslot_id)],payload.absent_teacher_id)
    academic_year_id(db,payload.date)  # 422 if no academic year contains the date
    group=_named(db,ClassGroup,group_name); classroom=_named(db,Classroom,classroom_name)
    duplicate=db.scalar(select(Absence).where(
        Absence.date==payload.date,
        Absence.timeslot_id==payload.timeslot_id,
        Absence.absent_teacher_id==payload.absent_teacher_id,
        Absence.class_group_id==group.id,
        Absence.classroom_id==classroom.id,
        Absence.task_left==payload.task_left,
        Absence.observations==payload.observations,
        Absence.status.is_distinct_from('CANCELLED'),
    ))
    # The sync takes this code as "already registered" and does not send that answer again.
    if duplicate: return _conflict('Ya existe una sustitución idéntica registrada','DUPLICATE_ABSENCE')

    # Order of design 2.4: closings, needs, assignments. The operation is written here, after
    # the locks. This teacher may already be covering someone else's absence, or a corridor,
    # at that time; since they're now absent too, that duty must move to someone else.
    recorder=Recorder(db,'ABSENCE_CREATE',actor_of(user))
    released=make_teacher_available_for(db,recorder,payload.absent_teacher_id,payload.date,payload.timeslot_id,'TEACHER_ABSENT')
    absence=Absence(date=payload.date,timeslot_id=payload.timeslot_id,absent_teacher_id=payload.absent_teacher_id,class_group_id=group.id,classroom_id=classroom.id,task_left=payload.task_left,observations=payload.observations,
                    status='ACTIVE',source='SYNC' if from_sync else 'MANUAL',external_ref=payload.external_ref,created_operation_id=recorder.id)
    db.add(absence); db.flush()
    recorder.created(absence)
    # Resolved before picking a substitute for the new absence itself so it doesn't
    # compete with (and starve) this higher-priority reassignment.
    refill(db,recorder,released)
    substitute_id=assign_substitute(db,recorder,absence)
    # Covering a class always wins over a corridor post, so the posts of this
    # session are recomputed only after every substitution has been resolved.
    _restaff_corridors(db,recorder,payload.date,payload.timeslot_id,*(a.timeslot_id for a in released))
    body=None
    if owned is not None:
        # The response is stored in the same transaction as the absence: both commit or
        # neither does. It is also what this request answers, so a replay is identical.
        db.flush(); db.refresh(absence)
        body=AbsenceOut.model_validate(absence).model_dump(mode='json')
        idempotency.complete(db,owned,201,body,operation_id=recorder.id)
    told,cascade=_as_told(db,absence),_cascade(db,released)
    db.commit(); db.refresh(absence)
    _tell_cascade(db,cascade)
    if substitute_id is not None: send_substitution_email(db,told,substitute_id)
    if body is not None: return JSONResponse(status_code=201,content=body)
    return absence
@router.patch('/absences/{absence_id}/force-assign',response_model=AbsenceOut)
@retried
def force_assign_absence(absence_id:int,payload:AbsenceManualAssignIn,request:Request,db:Session=Depends(get_db)):
    """Lets an administrator force-assign ANY active teacher to a pending absence,
    bypassing GUARD/SUPPORT availability entirely: classes must be covered in an
    emergency even when nobody signed up for guard duty in that session. The assignment
    weighs in the rotation exactly like an automatic one, so the extra effort is
    remembered and the engine leans on this teacher less often afterwards.

    If the chosen teacher is already covering a different absence in this same
    date/session, that older assignment is released so nothing is double-booked, and the
    automatic engine gets one attempt to backfill it before it's left pending.

    Repeating it with the same teacher changes nothing. Once the session has ended it needs a
    reason: it is a correction that records who covered the class."""
    require_admin(request)
    absence=db.get(Absence,absence_id)
    if not absence: raise HTTPException(404,'Absence not found')
    refused=_lock_active_absence(db,absence)
    if refused is not None: return refused
    held=assignment_of(db,absence)
    if held is not None:
        if held.teacher_id==payload.substitute_id: return absence  # already done: nothing to write nor to announce
        raise HTTPException(400,'Esta ausencia ya tiene una sustitución asignada')
    # An absence stored with an incompatible date/session (before Phase 1B.1) keeps it
    # untouched, but no new assignment is created on a session that does not exist.
    problem=session_problem(absence.date,db.get(TimeSlot,absence.timeslot_id))
    if problem: raise HTTPException(422,f'No se puede asignar un sustituto a esta ausencia. {problem}')
    lock_loads(db,[(absence.date,absence.timeslot_id)],payload.substitute_id)
    substitute=db.get(Teacher,payload.substitute_id)
    if not substitute: raise HTTPException(404,'Teacher not found')
    # Who covered a session already ended may have left the school since (R2-03).
    if not substitute.active and not _ended(db,absence): raise HTTPException(422,'El profesor sustituto no está activo')
    if substitute.id==absence.absent_teacher_id: raise HTTPException(422,'El profesor ausente no puede sustituirse a sí mismo')
    if teacher_absent_in(db,substitute.id,absence.date,absence.timeslot_id):
        raise HTTPException(422,'Ese profesor también está ausente en esta sesión y no puede cubrirla')
    # An activity of this same session is released below (cascade); one of another session
    # overlapping in real time (old inconsistent records) is not resolved here.
    others=overlapping_commitments(db,substitute.id,absence.date,absence.timeslot_id)
    if others: raise HTTPException(409,f'Ese profesor ya tiene otra actividad que se solapa en el tiempo con esta sesión ({", ".join(others)})')

    # The chosen teacher may already be covering a different absence in this same
    # date/session, or a corridor; that older assignment is released first. The new one is
    # written BEFORE the refill, so the engine already sees the teacher as busy and cannot
    # pick them straight back.
    recorder=_correction(db,request,payload.reason,'MANUAL_ASSIGN',(absence.date,absence.timeslot_id))
    released=make_teacher_available_for(db,recorder,substitute.id,absence.date,absence.timeslot_id,'REASSIGNED')
    assign_manually(db,recorder,absence,substitute)
    refill(db,recorder,released)
    # Covering a class always wins over a corridor post, so the posts of this
    # session are recomputed in case the substitute (or whoever backfills the
    # freed-up absence) was staffing one.
    _restaff_corridors(db,recorder,absence.date,absence.timeslot_id)
    told,cascade,ended=_as_told(db,absence),_cascade(db,released),_ended(db,absence)
    db.commit(); db.refresh(absence)
    _tell_cascade(db,cascade)
    if ended: _tell_corrected(db,told,substitute.id,True)
    else: send_substitution_email(db,told,substitute.id)
    return absence
@router.get('/sessions/{day}/{timeslot_id}/teachers-status')
def teachers_status(day:date,timeslot_id:int,request:Request,db:Session=Depends(get_db)):
    """Every active teacher's status for one date/session (everybody's, once it has ended:
    whoever covered it may have left since), so an administrator
    force-assigning a substitute can see at a glance who already has guard/support
    duty there, who's already committed elsewhere, and who is simply free to draft."""
    require_admin(request)
    require_session(db,day,timeslot_id)
    duty_by_teacher={x.teacher_id:x.duty_type for x in db.scalars(select(Availability).where(Availability.timeslot_id==timeslot_id))}
    # Real time (Phase 1B.1): absent or busy at any moment of the session's interval.
    absent_ids=set(db.scalars(absent_teacher_ids(day,timeslot_id)))
    busy_ids=set(db.scalars(busy_teacher_ids(day,timeslot_id)))
    def status_of(teacher_id:int)->str:
        if teacher_id in absent_ids: return 'ABSENT'
        if teacher_id in busy_ids: return 'BUSY'
        duty=duty_by_teacher.get(teacher_id)
        return duty if duty in ('GUARD','SUPPORT') else 'UNAVAILABLE'
    ended=session_ended(day,db.get(TimeSlot,timeslot_id).end_time)
    teachers=db.scalars(select(Teacher).where(or_(Teacher.active.is_(True),ended)).order_by(Teacher.last_name)).all()
    return [{'id':t.id,'first_name':t.first_name,'last_name':t.last_name,'status':status_of(t.id)} for t in teachers]
@router.patch('/absences/{absence_id}',response_model=AbsenceOut)
@retried
def update_absence(absence_id:int,payload:AbsenceUpdateIn,request:Request,db:Session=Depends(get_db)):
    """Lets the teacher who reported an absence (or an administrator) correct the task
    left for the group or the classroom after the fact — for example because they
    forgot part of the instructions. date/timeslot/class_group are deliberately not
    editable: changing any of them would mean recalculating availability and the
    assigned substitute, so the teacher is expected to delete and recreate the
    absence instead. If a substitute is already assigned, they are re-notified so
    they don't show up with the outdated task or classroom: not if nothing changed, nor once
    the session has ended."""
    user=request.state.user
    absence=db.get(Absence,absence_id)
    if not absence: raise HTTPException(404,'Absence not found')
    if user.get('role')=='teacher' and absence.absent_teacher_id!=user.get('teacher_id'):
        raise HTTPException(403,'Solo puedes editar tus propias ausencias')
    if absence.date<today_local():
        raise HTTPException(409,'No se puede editar una ausencia de una fecha pasada')
    task_left=payload.task_left.strip() if payload.task_left is not None else None
    classroom_name=payload.classroom.strip() if payload.classroom is not None else None
    if task_left is None and classroom_name is None:
        raise HTTPException(422,'Debes indicar la tarea o el aula a modificar')
    if task_left is not None and not task_left: raise HTTPException(422,'La tarea no puede estar vacía')
    if classroom_name is not None and not classroom_name: raise HTTPException(422,'El aula no puede estar vacía')
    # Locked and read again, so the state recorded as "before" is the one being changed.
    refused=_lock_active_absence(db,absence)
    if refused is not None: return refused
    before=snapshot(absence)
    if task_left is not None: absence.task_left=task_left
    if classroom_name is not None: absence.classroom_id=_named(db,Classroom,classroom_name).id
    db.flush()
    changed=Recorder(db,'ABSENCE_UPDATE',actor_of(user)).changed(absence,'UPDATE',before)
    told,held,ended=_as_told(db,absence),assignment_of(db,absence),_ended(db,absence)
    db.commit(); db.refresh(absence)
    if held is not None and changed and not ended: send_absence_updated_email(db,told,held.teacher_id)
    return absence
@router.put('/absences/{absence_id}',response_model=AbsenceOut)
@retried
def admin_update_absence(absence_id:int,payload:AdminAbsenceUpdateIn,request:Request,db:Session=Depends(get_db)):
    """Full administrative edit: date, session, group, classroom, task, observations and
    the assigned substitute can all change in one action. Unlike the teacher-facing PATCH,
    this bypasses GUARD/SUPPORT availability entirely (like force-assign) and allows
    editing absences in the past, since it's a correction tool for administrators.

    A new date or session is a correction (D-03): this absence is cancelled with its
    assignment and ANOTHER one, linked to it, takes its place; the answer is the new one, with
    its own id. Once the session has ended, changing its substitute or moving it needs a
    ``reason``, and the previous assignment is annulled instead of released (D-05). A LEGACY
    one still to come is not touched here (409 COMMITMENT_REQUIRES_ADMIN).

    Order (design 2.4): the previous assignment and whatever else occupied the new
    substitute are released, the absence is updated, the new assignment is written and the
    needs left uncovered get one attempt each. All of it is one operation, with a
    record_changes row if the absence itself changed; saving without changes writes neither.
    The previous substitute is told their assignment was cancelled, the new one that they
    have it, and an unchanged one only that the details changed, if they did.
    """
    require_admin(request)
    absence=db.get(Absence,absence_id)
    if not absence: raise HTTPException(404,'Absence not found')
    if not db.get(TimeSlot,payload.timeslot_id): raise HTTPException(404,'Session not found')
    refused=_lock_active_absence(db,absence,(payload.date,payload.timeslot_id))
    if refused is not None: return refused

    group_name=payload.class_group.strip(); classroom_name=payload.classroom.strip(); task_left=payload.task_left.strip()
    if not group_name or not classroom_name or not task_left: raise HTTPException(422,'Group, classroom and task are required')

    lock_loads(db,{(absence.date,absence.timeslot_id),(payload.date,payload.timeslot_id)},absence.absent_teacher_id,payload.substitute_id)
    held=assignment_of(db,absence)
    old_substitute_id=held.teacher_id if held is not None else None
    session_changed=(payload.date,payload.timeslot_id)!=(absence.date,absence.timeslot_id)
    substitute_changed=payload.substitute_id!=old_substitute_id
    new_substitute=None
    if payload.substitute_id is not None:
        new_substitute=db.get(Teacher,payload.substitute_id)
        if not new_substitute: raise HTTPException(404,'Substitute teacher not found')
    # Whoever already had it keeps it, whatever happened to them since; and who covered a
    # session already ended may have left the school (R2-03).
    if new_substitute is not None and (session_changed or substitute_changed):
        if not new_substitute.active and not session_ended(payload.date,db.get(TimeSlot,payload.timeslot_id).end_time):
            raise HTTPException(422,'El profesor sustituto no está activo')
        if new_substitute.id==absence.absent_teacher_id: raise HTTPException(422,'El profesor ausente no puede sustituirse a sí mismo')
        if teacher_absent_in(db,new_substitute.id,payload.date,payload.timeslot_id):
            raise HTTPException(422,'Ese profesor también está ausente en esa sesión y no puede cubrirla')

    # Snapshot everything the cancellation email needs before anything is mutated: it
    # must describe what the previous substitute originally signed up to cover, not the
    # (possibly different) new group/classroom.
    old_date,old_timeslot_id=absence.date,absence.timeslot_id
    old_told=_as_told(db,absence)

    # Phase 1B.1: a new date/session, or a new assignment, must be a real school session.
    # An absence stored with an incompatible session can still be edited otherwise (task,
    # classroom, group, observations): its date and session stay as they are.
    if session_changed or (substitute_changed and new_substitute is not None): require_session(db,payload.date,payload.timeslot_id)
    if session_changed:
        for day in (old_date,payload.date): open_academic_year_id(db,day)  # 422 without one, 409 if it is closed
    if (session_changed or substitute_changed) and new_substitute is not None:
        others=overlapping_commitments(db,new_substitute.id,payload.date,payload.timeslot_id,exclude_absence_id=absence.id)
        if others: raise HTTPException(409,f'Ese profesor ya tiene otra actividad que se solapa en el tiempo con esa sesión ({", ".join(others)})')

    old,new=(old_date,old_timeslot_id),(payload.date,payload.timeslot_id)
    corrects=[old] if session_changed or substitute_changed else []
    if session_changed and new_substitute is not None: corrects.append(new)
    recorder=_correction(db,request,payload.reason,'ABSENCE_CORRECT' if session_changed else 'ABSENCE_UPDATE',*corrects)
    try:
        group=_named(db,ClassGroup,group_name); classroom=_named(db,Classroom,classroom_name)
        duplicate=db.scalar(select(Absence).where(
            Absence.id!=absence.id, Absence.date==payload.date, Absence.timeslot_id==payload.timeslot_id,
            Absence.absent_teacher_id==absence.absent_teacher_id, Absence.class_group_id==group.id,
            Absence.classroom_id==classroom.id, Absence.task_left==task_left, Absence.observations==payload.observations,
            Absence.status.is_distinct_from('CANCELLED'),
        ))
        if duplicate: raise HTTPException(409,'Ya existe una sustitución idéntica registrada')

        released=[]
        if held is not None and (session_changed or substitute_changed):
            undo_assignment(db,recorder,held,*(('CANCELLED','NEED_CANCELLED') if session_changed else ('RELEASED','REASSIGNED')))
        # The absent teacher may have a duty in the new session, as in a new absence.
        if session_changed: released+=make_teacher_available_for(db,recorder,absence.absent_teacher_id,*new,'TEACHER_ABSENT')
        if new_substitute is not None and (session_changed or substitute_changed):
            released+=make_teacher_available_for(db,recorder,new_substitute.id,*new,'REASSIGNED')
        before=snapshot(absence)
        values={'date':payload.date,'timeslot_id':payload.timeslot_id,'class_group_id':group.id,'classroom_id':classroom.id,
                'task_left':task_left,'observations':payload.observations}
        if session_changed:
            replaced,operation=absence,recorder.id  # the operation first: asking for its id flushes the session
            replaced.status='CANCELLED'; replaced.cancelled_operation_id=operation
            absence=Absence(**values,absent_teacher_id=replaced.absent_teacher_id,status='ACTIVE',source='MANUAL',
                            created_operation_id=operation,replaces_absence_id=replaced.id)
            db.add(absence); db.flush()
            recorder.corrected(replaced,before,absence)
            details_changed=True
        else:
            for column,value in values.items(): setattr(absence,column,value)
            db.flush()
            details_changed=recorder.changed(absence,'UPDATE',before)
        if new_substitute is not None and (session_changed or substitute_changed):
            assign_manually(db,recorder,absence,new_substitute,replaces=None if session_changed else held)
        refill(db,recorder,released)
        # Corridor posts may need restaffing on both the old and the new session (they
        # only differ when the date/session actually changed).
        _restaff_corridors(db,recorder,old_date,old_timeslot_id)
        if session_changed: _restaff_corridors(db,recorder,payload.date,payload.timeslot_id,*(a.timeslot_id for a in released))
        told,cascade=_as_told(db,absence),_cascade(db,released)
        old_ended,new_ended=_ended(db,old_told),_ended(db,told)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(absence)

    # Each teacher is told once per duty they lose or get: of a session still to come, that they
    # must or must not go; of one already ended, that its history was corrected.
    if (session_changed or substitute_changed) and old_substitute_id is not None:
        if old_ended: _tell_corrected(db,old_told,old_substitute_id,False)
        else: send_substitution_cancelled_email(db,old_told,old_substitute_id)
    _tell_cascade(db,cascade)
    if (session_changed or substitute_changed) and new_substitute is not None:
        if new_ended: _tell_corrected(db,told,new_substitute.id,True)
        else: send_substitution_email(db,told,new_substitute.id)
    elif new_substitute and details_changed and not new_ended:
        send_absence_updated_email(db,told,new_substitute.id)
    return absence
def _assignment_out(item:DutyAssignment)->AssignmentOut:
    ended=session_ended(item.session_date,item.session_end); live=item.status in OCCUPYING_STATUSES; legacy=item.mode=='LEGACY'
    return AssignmentOut(ended=ended,resolution='ANNUL' if live and ended else 'RELEASE' if live and legacy else None,
                         adjustable=legacy and item.activity_type=='SUBSTITUTION',
                         **{name:getattr(item,name) for name in AssignmentOut.model_fields if name not in ('ended','resolution','adjustable')})

def _lock_assignment(db:Session,assignment_id:int)->DutyAssignment:
    item=db.get(DutyAssignment,assignment_id)
    if not item: raise HTTPException(404,'Assignment not found')
    lock_sessions(db,(item.session_date,item.timeslot_id)); db.refresh(item)  # neither of them ever changes
    return item

def _not_live()->JSONResponse: return _conflict('Esa asignación ya no está vigente. No se ha guardado ningún cambio.','assignment_not_live')

def _correct_assignment(db:Session,request:Request,item:DutyAssignment,payload:AssignmentReleaseIn,correct)->JSONResponse|None:
    """One CORRECTION: ``correct(recorder)`` and, for a LEGACY substitution, the load adjustment
    the administrator asks for: nothing is taken from them by itself (D-06)."""
    if payload.load_adjustment is not None and not (item.mode=='LEGACY' and item.activity_type=='SUBSTITUTION'):
        return JSONResponse(status_code=422,content={'detail':'Solo se ajusta la carga al corregir una sustitución del historial importado: en las demás se descuenta sola. No se ha guardado ningún cambio.','code':'adjustment_not_applicable'})
    lock_loads(db,[(item.session_date,item.timeslot_id)],item.teacher_id)
    recorder=Recorder(db,'CORRECTION',actor_of(request.state.user),payload.reason)
    correct(recorder)
    if payload.load_adjustment is not None:
        adjust(db,recorder,academic_year_id=item.academic_year_id,teacher_id=item.teacher_id,activity_type='SUBSTITUTION',timeslot_id=item.timeslot_id,amount=payload.load_adjustment)
    return None

@router.get('/assignments',response_model=list[AssignmentOut])
def assignments(request:Request,ids:Annotated[list[int]|None,Query(max_length=100)]=None,absence_id:int|None=None,db:Session=Depends(get_db)):
    """The assignments with those ids, or everybody who was assigned to an absence, oldest first."""
    require_admin(request)
    if (ids is None)==(absence_id is None): raise HTTPException(422,'Ask for ids or for absence_id')
    return [_assignment_out(x) for x in db.scalars(select(DutyAssignment).where(
        DutyAssignment.id.in_(ids) if ids is not None else DutyAssignment.absence_id==absence_id).order_by(DutyAssignment.id))]
@router.post('/assignments/{assignment_id}/annul',status_code=204)
@retried
def annul_assignment(assignment_id:int,payload:AssignmentAnnulIn,request:Request,db:Session=Depends(get_db)):
    """An administrator corrects a duty of an ended session that nobody did, or that was
    recorded by mistake (design 2.2): it becomes ANNULLED, keeps its row, and its load is taken
    back. It also resolves an absence refused because its teacher had this duty then (D-19).
    Repeating it changes nothing. A duty still to come is reassigned, cancelled or released."""
    require_admin(request)
    item=_lock_assignment(db,assignment_id)
    if item.status=='ANNULLED': return
    if item.status not in OCCUPYING_STATUSES: return _not_live()
    if not session_ended(item.session_date,item.session_end):
        return _conflict('La sesión todavía no ha terminado: reasigna o anula la sustitución en lugar de corregirla.','session_not_ended')
    refused=_correct_assignment(db,request,item,payload,lambda recorder:annul(db,recorder,item,payload.annulled_reason))
    if refused is not None: return refused
    if item.absence_id is not None: told=_as_told(db,db.get(Absence,item.absence_id))
    else: told,post=None,db.get(HallwayDuty,item.hallway_post_id).post
    db.commit()
    if told is not None: _tell_corrected(db,told,item.teacher_id,False)
    else: send_history_corrected_email(db,item.teacher_id,item.session_date,item.timeslot_id,f'pasillo, {HALLWAY_POST_LABELS.get(post,post)}',covered=False)
@router.post('/assignments/{assignment_id}/release',status_code=204)
@retried
def release_assignment(assignment_id:int,payload:AssignmentReleaseIn,request:Request,db:Session=Depends(get_db)):
    """An administrator frees the teacher of a LEGACY assignment still to come (design 7.2), which
    no other change does on its own (409 COMMITMENT_REQUIRES_ADMIN). What it covered is left
    uncovered. Repeating it changes nothing."""
    require_admin(request)
    item=_lock_assignment(db,assignment_id)
    if item.status=='RELEASED': return
    if item.status not in OCCUPYING_STATUSES: return _not_live()
    if session_ended(item.session_date,item.session_end):
        return _conflict('La sesión ya ha terminado: corrige la guardia en lugar de liberarla.','session_ended')
    if item.mode!='LEGACY':
        return _conflict('Esta guardia no procede del historial importado: reasigna o anula la sustitución.','assignment_not_legacy')
    def correct(recorder:Recorder)->None:
        release_legacy(db,recorder,item)
        # Another LEGACY one may still be in the way in that session: this correction must not
        # wait for it, or neither could ever be made. Its own one restaffs the corridors.
        try: _restaff_corridors(db,recorder,item.session_date,item.timeslot_id)
        except CommitmentRequiresAdmin: pass
    refused=_correct_assignment(db,request,item,payload,correct)
    if refused is not None: return refused
    told=_as_told(db,db.get(Absence,item.absence_id)) if item.absence_id is not None else None
    db.commit()
    if told is not None: send_substitution_cancelled_email(db,told,item.teacher_id)
@router.post('/assignments/{assignment_id}/confirm',response_model=AssignmentOut)
@retried
def confirm_assignment(assignment_id:int,request:Request,db:Session=Depends(get_db)):
    """An administrator states that a duty of an ended session was done (design 2.2). Nobody has
    to (D-07): the load is the same. Repeating it changes nothing."""
    require_admin(request)
    item=_lock_assignment(db,assignment_id)
    if item.status not in OCCUPYING_STATUSES: return _not_live()
    if item.completion_evidence!='ADMIN_CONFIRMED':
        if not session_ended(item.session_date,item.session_end):
            return _conflict('La sesión todavía no ha terminado: no se puede confirmar que la guardia se hizo.','session_not_ended')
        confirm(db,Recorder(db,'COMPLETION_CONFIRM',actor_of(request.state.user)),item)
        db.commit()
    return _assignment_out(item)
@router.get('/absences',response_model=list[AbsenceOut])
def absences(request:Request,date_from:date|None=None,date_to:date|None=None,teacher_id:int|None=None,substitute_id:int|None=None,group_id:int|None=None,db:Session=Depends(get_db)):
    # A cancelled absence is history (its record stays), not something to cover: as when it was erased, it is not listed.
    q=select(Absence).where(Absence.status.is_distinct_from('CANCELLED')).order_by(Absence.date.desc(),Absence.id.desc())
    if request.state.user.get('role') == 'teacher': q=q.where(or_(Absence.absent_teacher_id==request.state.user['teacher_id'],Absence.substitute_teacher_id==request.state.user['teacher_id']))
    if date_from:q=q.where(Absence.date>=date_from)
    if date_to:q=q.where(Absence.date<=date_to)
    if teacher_id:q=q.where(Absence.absent_teacher_id==teacher_id)
    if substitute_id:q=q.where(Absence.substitute_teacher_id==substitute_id)
    if group_id:q=q.where(Absence.class_group_id==group_id)
    return db.scalars(q).all()

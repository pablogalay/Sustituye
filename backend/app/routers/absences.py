"""Absences and their substitutes: registration, automatic and manual assignment,
cascading reassignment, edits, deletion and listing."""
from datetime import date
from types import SimpleNamespace
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from ..core import idempotency
from ..core.clock import today_local
from ..core.deps import require_admin
from ..core.history import is_history_protection
from ..database import get_db
from ..models import Absence, Availability, ClassGroup, Classroom, Teacher, TimeSlot
from ..schemas import AbsenceIn, AbsenceManualAssignIn, AbsenceOut, AbsenceUpdateIn, AdminAbsenceUpdateIn
from ..services.sessions import absent_teacher_ids, other_session_hallway_teacher_ids, overlapping_commitments, require_session, session_is_valid, session_problem, substituting_teacher_ids, teacher_absent_in
from ..services import lock_sessions, assign_hallway_duties, assign_substitute, credit_manual_assignment, release_substitute_credit, send_absence_updated_email, send_substitution_cancelled_email, send_substitution_email

router=APIRouter()

# Phase 1B: absences migrated as LEGACY history cannot be deleted, and an absence whose
# substitution is recorded in the history cannot change date or session (PostgreSQL
# refuses both). Until Phase 1C introduces cancellations these answer 409 instead of 500;
# the transaction is rolled back, so nothing is partially applied.
HISTORY_DELETE_CONFLICT=('Esta ausencia forma parte del historial y no se puede eliminar. '
                         'La anulación de ausencias históricas estará disponible en una fase posterior.')
HISTORY_SESSION_CONFLICT=('No se puede cambiar la fecha o la sesión de esta ausencia: tiene una sustitución registrada en el historial '
                          'o el cambio la sacaría de un curso cerrado. Modifica solo la tarea, el aula, el grupo o el sustituto.')

# AUD-03: the date and session to lock are read before holding any lock, so another request
# may move the absence in between; the lock held would then not protect the row.
ABSENCE_MOVED_CODE='absence_moved_concurrently'
ABSENCE_MOVED_CONFLICT=('La ausencia ha cambiado de fecha o de sesión mientras se procesaba la petición. No se ha guardado ningún cambio: '
                        'actualiza la página y vuelve a intentarlo.')

def _lock_absence_session(db:Session,absence:Absence,*also:tuple[date,int])->JSONResponse|None:
    """Locks the absence's session (and ``also``) and reloads the row. None when the row is
    still in the locked session; otherwise the 409 to return, with the transaction ended."""
    locked=(absence.date,absence.timeslot_id)
    lock_sessions(db,locked,*also); db.refresh(absence)
    if (absence.date,absence.timeslot_id)==locked: return None
    db.rollback()
    return JSONResponse(status_code=409,content={'detail':ABSENCE_MOVED_CONFLICT,'code':ABSENCE_MOVED_CODE})

@router.delete('/absences/{absence_id}',status_code=204)
def delete_absence(absence_id:int,request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    item=db.get(Absence,absence_id)
    if not item: raise HTTPException(404,'Absence not found')
    moved=_lock_absence_session(db,item)
    if moved is not None: return moved
    day,timeslot_id,substitute_teacher_id=item.date,item.timeslot_id,item.substitute_teacher_id
    # Snapshot the details the cancellation email needs before the row is gone.
    group=db.get(ClassGroup,item.class_group_id); classroom=db.get(Classroom,item.classroom_id)
    cancelled=SimpleNamespace(id=item.id,date=item.date,timeslot_id=item.timeslot_id,absent_teacher_id=item.absent_teacher_id,
        class_group=group.name if group else None,classroom=classroom.name if classroom else None)
    try:
        db.delete(item)
        db.flush()
    except IntegrityError as error:
        db.rollback()
        if is_history_protection(error): raise HTTPException(409,HISTORY_DELETE_CONFLICT)
        raise
    # The substitution no longer exists, so the credit it earned the substitute
    # teacher toward the weighted assignment counters must be given back.
    if substitute_teacher_id is not None: release_substitute_credit(db,substitute_teacher_id,timeslot_id)
    # The teacher who was absent (or covering this class) is free again, so the
    # corridor posts of that session are staffed once more with everyone available.
    # Not for a record stored with an incompatible date/session (Phase 1B.1): that session
    # does not exist that day, and its posts are history that must stay untouched.
    if session_is_valid(db,day,timeslot_id): assign_hallway_duties(db,day,timeslot_id)
    db.commit()
    if substitute_teacher_id is not None: send_substitution_cancelled_email(db,cancelled,substitute_teacher_id)
@router.post('/absences',response_model=AbsenceOut,status_code=201)
def create_absence(payload:AbsenceIn,request:Request,db:Session=Depends(get_db)):
    user=request.state.user
    if user.get('role') == 'teacher' and payload.absent_teacher_id != user.get('teacher_id'): raise HTTPException(403,'Teachers can only register their own absence')
    group_name=payload.class_group.strip(); classroom_name=payload.classroom.strip()
    if not group_name or not classroom_name: raise HTTPException(422,'Group and classroom are required')
    # Phase 1C.0a: optional Idempotency-Key. The claim is the first statement of the
    # transaction, before any lock (design v3, 5.4). A repeated request answers the
    # original response here, without writing anything nor sending any email.
    owned=None
    key=idempotency.parse_key(request.headers.get(idempotency.HEADER))
    if key is not None:
        scope=idempotency.actor_scope(user)
        request_hash=idempotency.fingerprint('POST',idempotency.ROUTE_CREATE_ABSENCE,{},payload.model_dump(mode='json'),scope)
        outcome=idempotency.claim(db,scope=scope,route=idempotency.ROUTE_CREATE_ABSENCE,key=key,request_hash=request_hash)
        if isinstance(outcome,idempotency.Replay): return idempotency.replay_response(outcome)
        owned=outcome
    # Phase 1B.1: the date must fall on the session's weekday and never at a weekend.
    require_session(db,payload.date,payload.timeslot_id)
    lock_sessions(db,(payload.date,payload.timeslot_id))
    group=db.scalar(select(ClassGroup).where(ClassGroup.name==group_name))
    if not group: group=ClassGroup(name=group_name); db.add(group); db.flush()
    classroom=db.scalar(select(Classroom).where(Classroom.name==classroom_name))
    if not classroom: classroom=Classroom(name=classroom_name); db.add(classroom); db.flush()
    duplicate=db.scalar(select(Absence).where(
        Absence.date==payload.date,
        Absence.timeslot_id==payload.timeslot_id,
        Absence.absent_teacher_id==payload.absent_teacher_id,
        Absence.class_group_id==group.id,
        Absence.classroom_id==classroom.id,
        Absence.task_left==payload.task_left,
        Absence.observations==payload.observations,
    ))
    if duplicate: raise HTTPException(409,'Ya existe una sustitución idéntica registrada')
    absence=Absence(date=payload.date,timeslot_id=payload.timeslot_id,absent_teacher_id=payload.absent_teacher_id,class_group_id=group.id,classroom_id=classroom.id,task_left=payload.task_left,observations=payload.observations)
    db.add(absence); db.flush()

    # This teacher may already be covering someone else's absence in this same
    # slot; since they're now absent too, that duty must move to someone else.
    # Resolved before picking a substitute for the new absence itself so it
    # doesn't compete with (and starve) this higher-priority reassignment.
    conflicting=db.scalars(select(Absence).where(
        Absence.date==payload.date,
        Absence.timeslot_id==payload.timeslot_id,
        Absence.substitute_teacher_id==payload.absent_teacher_id,
        Absence.id!=absence.id,
    )).all()
    for other in conflicting:
        release_substitute_credit(db,payload.absent_teacher_id,payload.timeslot_id)
        other.substitute_teacher_id=None
        db.flush()
        other.substitute_teacher_id=assign_substitute(db,other)
        db.flush()

    absence.substitute_teacher_id=assign_substitute(db,absence)
    db.flush()
    # Covering a class always wins over a corridor post, so the posts of this
    # session are recomputed only after every substitution has been resolved.
    assign_hallway_duties(db,payload.date,payload.timeslot_id)
    body=None
    if owned is not None:
        # The response is stored in the same transaction as the absence: both commit or
        # neither does. It is also what this request answers, so a replay is identical.
        db.flush(); db.refresh(absence)
        body=AbsenceOut.model_validate(absence).model_dump(mode='json')
        idempotency.complete(db,owned,201,body)
    db.commit(); db.refresh(absence)
    if absence.substitute_teacher_id is not None:
        send_substitution_email(db, absence, absence.substitute_teacher_id)
    for other in conflicting:
        db.refresh(other)
        if other.substitute_teacher_id is not None:
            send_substitution_email(db, other, other.substitute_teacher_id)
    if body is not None: return JSONResponse(status_code=201,content=body)
    return absence
@router.patch('/absences/{absence_id}/force-assign',response_model=AbsenceOut)
def force_assign_absence(absence_id:int,payload:AbsenceManualAssignIn,request:Request,db:Session=Depends(get_db)):
    """Lets an administrator force-assign ANY active teacher to a pending absence,
    bypassing GUARD/SUPPORT availability entirely: classes must be covered in an
    emergency even when nobody signed up for guard duty in that session. The weighted
    duty counter is still credited exactly like an automatic assignment, so the extra
    effort is remembered and the engine leans on this teacher less often afterwards.

    If the chosen teacher is already covering a different absence in this same
    date/session, that older assignment is released (its credit reversed) so nothing
    is double-booked, and the automatic engine gets one attempt to backfill it before
    it's left pending."""
    require_admin(request)
    absence=db.get(Absence,absence_id)
    if not absence: raise HTTPException(404,'Absence not found')
    moved=_lock_absence_session(db,absence)
    if moved is not None: return moved
    if absence.substitute_teacher_id is not None: raise HTTPException(400,'Esta ausencia ya tiene una sustitución asignada')
    # An absence stored with an incompatible date/session (before Phase 1B.1) keeps it
    # untouched, but no new assignment is created on a session that does not exist.
    problem=session_problem(absence.date,db.get(TimeSlot,absence.timeslot_id))
    if problem: raise HTTPException(422,f'No se puede asignar un sustituto a esta ausencia. {problem}')
    substitute=db.get(Teacher,payload.substitute_id)
    if not substitute: raise HTTPException(404,'Teacher not found')
    if not substitute.active: raise HTTPException(422,'El profesor sustituto no está activo')
    if substitute.id==absence.absent_teacher_id: raise HTTPException(422,'El profesor ausente no puede sustituirse a sí mismo')
    if teacher_absent_in(db,substitute.id,absence.date,absence.timeslot_id):
        raise HTTPException(422,'Ese profesor también está ausente en esta sesión y no puede cubrirla')
    # A substitution of this same session is released below (cascade); an activity of
    # another session overlapping in real time cannot be released here.
    others=overlapping_commitments(db,substitute.id,absence.date,absence.timeslot_id)
    if others: raise HTTPException(409,f'Ese profesor ya tiene otra actividad que se solapa en el tiempo con esta sesión ({", ".join(others)})')

    # The chosen teacher may already be covering a different absence in this same
    # date/session; forcing them onto this one too would silently double their
    # commitment, so that older assignment is released first (and, best-effort, refilled).
    conflicting=db.scalar(select(Absence).where(
        Absence.date==absence.date, Absence.timeslot_id==absence.timeslot_id,
        Absence.substitute_teacher_id==substitute.id, Absence.id!=absence.id,
    ))
    # Released and flushed FIRST, freeing `substitute` from the DB's uniqueness
    # constraint (date, timeslot, substitute) before `absence` claims that same slot below.
    if conflicting:
        release_substitute_credit(db,substitute.id,absence.timeslot_id)
        conflicting.substitute_teacher_id=None
        db.flush()

    # Assigned and flushed BEFORE the backfill below runs: assign_substitute()'s own
    # "occupied" check reads Absence.substitute_teacher_id directly, so `substitute`
    # must already show up there as covering `absence`, or the backfill could pick
    # them straight back onto `conflicting` too, double-booking the same teacher into
    # both absences at this exact date/session.
    absence.substitute_teacher_id=substitute.id
    db.flush()

    if conflicting:
        conflicting.substitute_teacher_id=assign_substitute(db,conflicting)
        db.flush()

    # Unconditional: credit_manual_assignment() doesn't check GUARD/SUPPORT availability,
    # which is exactly the bypass this endpoint requires.
    credit_manual_assignment(db,substitute.id,absence.timeslot_id)
    db.flush()
    # Covering a class always wins over a corridor post, so the posts of this
    # session are recomputed in case the substitute (or whoever backfills the
    # freed-up absence below) was staffing one.
    assign_hallway_duties(db,absence.date,absence.timeslot_id)
    db.commit(); db.refresh(absence)
    send_substitution_email(db,absence,substitute.id)
    if conflicting:
        db.refresh(conflicting)
        if conflicting.substitute_teacher_id is not None:
            send_substitution_email(db,conflicting,conflicting.substitute_teacher_id)
    return absence
@router.get('/sessions/{day}/{timeslot_id}/teachers-status')
def teachers_status(day:date,timeslot_id:int,request:Request,db:Session=Depends(get_db)):
    """Every active teacher's status for one date/session, so an administrator
    force-assigning a substitute can see at a glance who already has guard/support
    duty there, who's already committed elsewhere, and who is simply free to draft."""
    require_admin(request)
    require_session(db,day,timeslot_id)
    duty_by_teacher={x.teacher_id:x.duty_type for x in db.scalars(select(Availability).where(Availability.timeslot_id==timeslot_id))}
    # Real time (Phase 1B.1): absent or busy at any moment of the session's interval.
    absent_ids=set(db.scalars(absent_teacher_ids(day,timeslot_id)))
    busy_ids=set(db.scalars(substituting_teacher_ids(day,timeslot_id)))|set(db.scalars(other_session_hallway_teacher_ids(day,timeslot_id)))
    def status_of(teacher_id:int)->str:
        if teacher_id in absent_ids: return 'ABSENT'
        if teacher_id in busy_ids: return 'BUSY'
        duty=duty_by_teacher.get(teacher_id)
        return duty if duty in ('GUARD','SUPPORT') else 'UNAVAILABLE'
    teachers=db.scalars(select(Teacher).where(Teacher.active.is_(True)).order_by(Teacher.last_name)).all()
    return [{'id':t.id,'first_name':t.first_name,'last_name':t.last_name,'status':status_of(t.id)} for t in teachers]
@router.patch('/absences/{absence_id}',response_model=AbsenceOut)
def update_absence(absence_id:int,payload:AbsenceUpdateIn,request:Request,db:Session=Depends(get_db)):
    """Lets the teacher who reported an absence (or an administrator) correct the task
    left for the group or the classroom after the fact — for example because they
    forgot part of the instructions. date/timeslot/class_group are deliberately not
    editable: changing any of them would mean recalculating availability and the
    assigned substitute, so the teacher is expected to delete and recreate the
    absence instead. If a substitute is already assigned, they are re-notified so
    they don't show up with the outdated task or classroom."""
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
    if task_left is not None:
        if not task_left: raise HTTPException(422,'La tarea no puede estar vacía')
        absence.task_left=task_left
    if classroom_name is not None:
        if not classroom_name: raise HTTPException(422,'El aula no puede estar vacía')
        classroom=db.scalar(select(Classroom).where(Classroom.name==classroom_name))
        if not classroom: classroom=Classroom(name=classroom_name); db.add(classroom); db.flush()
        absence.classroom_id=classroom.id
    db.commit(); db.refresh(absence)
    if absence.substitute_teacher_id is not None:
        send_absence_updated_email(db,absence,absence.substitute_teacher_id)
    return absence
@router.put('/absences/{absence_id}',response_model=AbsenceOut)
def admin_update_absence(absence_id:int,payload:AdminAbsenceUpdateIn,request:Request,db:Session=Depends(get_db)):
    """Full administrative edit: date, session, group, classroom, task, observations and
    the assigned substitute can all change in one action. Unlike the teacher-facing PATCH,
    this bypasses GUARD/SUPPORT availability entirely (like force-assign) and allows
    editing absences in the past, since it's a correction tool for administrators.

    Keeps the weighted duty counters consistent across the edit ('el baile de
    contadores'):
      1. RELEASE — if the substitute or the date/session changes, whoever was assigned
         before is released from their OLD (teacher, timeslot) counter and told their
         assignment was cancelled, describing what they had originally signed up for.
      2. UPDATE — the absence's fields are overwritten with the new values.
      3. ASSIGN/NOTIFY — a genuinely new assignment (new substitute, or the same
         substitute on a new date/session) credits the NEW counter and sends a
         "new assignment" email; an unchanged substitute on an unchanged date/session
         only gets a "details updated" email if the task/classroom/group/observations
         changed. A no-op save (nothing actually different) sends nothing.
    Every mutation from here through the commit is wrapped so a failure rolls back
    instead of leaving a half-applied edit with corrupted counters.
    """
    require_admin(request)
    absence=db.get(Absence,absence_id)
    if not absence: raise HTTPException(404,'Absence not found')
    if not db.get(TimeSlot,payload.timeslot_id): raise HTTPException(404,'Session not found')
    moved=_lock_absence_session(db,absence,(payload.date,payload.timeslot_id))
    if moved is not None: return moved

    group_name=payload.class_group.strip(); classroom_name=payload.classroom.strip(); task_left=payload.task_left.strip()
    if not group_name or not classroom_name or not task_left: raise HTTPException(422,'Group, classroom and task are required')

    new_substitute=None
    if payload.substitute_id is not None:
        new_substitute=db.get(Teacher,payload.substitute_id)
        if not new_substitute: raise HTTPException(404,'Substitute teacher not found')
        if not new_substitute.active: raise HTTPException(422,'El profesor sustituto no está activo')
        if new_substitute.id==absence.absent_teacher_id: raise HTTPException(422,'El profesor ausente no puede sustituirse a sí mismo')
        if teacher_absent_in(db,new_substitute.id,payload.date,payload.timeslot_id):
            raise HTTPException(422,'Ese profesor también está ausente en esa sesión y no puede cubrirla')

    # Snapshot everything the cancellation email needs before anything is mutated: it
    # must describe what the previous substitute originally signed up to cover, not the
    # (possibly different) new date/session/group/classroom.
    old_date,old_timeslot_id,old_substitute_id=absence.date,absence.timeslot_id,absence.substitute_teacher_id
    old_group=db.get(ClassGroup,absence.class_group_id); old_classroom=db.get(Classroom,absence.classroom_id)
    old_snapshot=SimpleNamespace(id=absence.id,date=old_date,timeslot_id=old_timeslot_id,absent_teacher_id=absence.absent_teacher_id,
        class_group=old_group.name if old_group else None,classroom=old_classroom.name if old_classroom else None)

    session_changed=payload.date!=old_date or payload.timeslot_id!=old_timeslot_id
    substitute_changed=payload.substitute_id!=old_substitute_id
    details_changed=(group_name!=old_snapshot.class_group or classroom_name!=old_snapshot.classroom
        or task_left!=absence.task_left or payload.observations!=absence.observations)
    release_needed=old_substitute_id is not None and (substitute_changed or session_changed)
    assign_needed=new_substitute is not None and (substitute_changed or session_changed)
    # Phase 1B.1: a new date/session, or a new assignment, must be a real school session.
    # An absence stored with an incompatible session can still be edited otherwise (task,
    # classroom, group, observations): its date and session stay as they are.
    if session_changed or assign_needed: require_session(db,payload.date,payload.timeslot_id)
    if assign_needed:
        others=overlapping_commitments(db,new_substitute.id,payload.date,payload.timeslot_id,exclude_absence_id=absence.id)
        if others: raise HTTPException(409,f'Ese profesor ya tiene otra actividad que se solapa en el tiempo con esa sesión ({", ".join(others)})')

    try:
        group=db.scalar(select(ClassGroup).where(ClassGroup.name==group_name))
        if not group: group=ClassGroup(name=group_name); db.add(group); db.flush()
        classroom=db.scalar(select(Classroom).where(Classroom.name==classroom_name))
        if not classroom: classroom=Classroom(name=classroom_name); db.add(classroom); db.flush()

        duplicate=db.scalar(select(Absence).where(
            Absence.id!=absence.id, Absence.date==payload.date, Absence.timeslot_id==payload.timeslot_id,
            Absence.absent_teacher_id==absence.absent_teacher_id, Absence.class_group_id==group.id,
            Absence.classroom_id==classroom.id, Absence.task_left==task_left, Absence.observations==payload.observations,
        ))
        if duplicate: raise HTTPException(409,'Ya existe una sustitución idéntica registrada')

        # The new substitute may already be covering a different absence in the new
        # date/session; assigning them here too would silently double their commitment,
        # so that older assignment is released first (and, best-effort, backfilled).
        # Released and flushed FIRST, freeing `new_substitute` from the DB's uniqueness
        # constraint (date, timeslot, substitute) before `absence` claims that slot below.
        conflicting=None
        if assign_needed:
            conflicting=db.scalar(select(Absence).where(
                Absence.date==payload.date, Absence.timeslot_id==payload.timeslot_id,
                Absence.substitute_teacher_id==new_substitute.id, Absence.id!=absence.id,
            ))
            if conflicting:
                release_substitute_credit(db,new_substitute.id,payload.timeslot_id)
                conflicting.substitute_teacher_id=None
                db.flush()

        # UPDATE applied and flushed BEFORE the conflict backfill below: assign_substitute()'s
        # own "occupied" check reads Absence.substitute_teacher_id/date/timeslot_id directly,
        # so `absence` must already show the NEW date/session/substitute here, or the backfill
        # could pick `new_substitute` straight back onto `conflicting` too, double-booking the
        # same teacher into both absences at this exact date/session.
        absence.date=payload.date
        absence.timeslot_id=payload.timeslot_id
        absence.class_group_id=group.id
        absence.classroom_id=classroom.id
        absence.task_left=task_left
        absence.observations=payload.observations
        absence.substitute_teacher_id=new_substitute.id if new_substitute else None
        db.flush()

        if conflicting:
            conflicting.substitute_teacher_id=assign_substitute(db,conflicting)
            db.flush()

        if release_needed: release_substitute_credit(db,old_substitute_id,old_timeslot_id)

        # Unconditional: credit_manual_assignment() doesn't check GUARD/SUPPORT
        # availability, which is exactly the bypass this endpoint requires.
        if assign_needed: credit_manual_assignment(db,new_substitute.id,payload.timeslot_id)
        db.flush()

        # Corridor posts may need restaffing on both the old and the new session (they
        # only differ when the date/session actually changed).
        # The old session is skipped when it was never a real session (record stored with
        # an incompatible date/session): its posts are history and stay untouched.
        if session_is_valid(db,old_date,old_timeslot_id): assign_hallway_duties(db,old_date,old_timeslot_id)
        if session_changed: assign_hallway_duties(db,payload.date,payload.timeslot_id)
        db.commit()
    except IntegrityError as error:
        db.rollback()
        if is_history_protection(error): raise HTTPException(409,HISTORY_SESSION_CONFLICT)
        raise
    except Exception:
        db.rollback()
        raise
    db.refresh(absence)

    if release_needed:
        send_substitution_cancelled_email(db,old_snapshot,old_substitute_id)
    if assign_needed:
        send_substitution_email(db,absence,new_substitute.id)
    elif new_substitute and not substitute_changed and not session_changed and details_changed:
        send_absence_updated_email(db,absence,new_substitute.id)
    if conflicting:
        db.refresh(conflicting)
        if conflicting.substitute_teacher_id is not None:
            send_substitution_email(db,conflicting,conflicting.substitute_teacher_id)
    return absence
@router.get('/absences',response_model=list[AbsenceOut])
def absences(request:Request,date_from:date|None=None,date_to:date|None=None,teacher_id:int|None=None,substitute_id:int|None=None,group_id:int|None=None,db:Session=Depends(get_db)):
    q=select(Absence).order_by(Absence.date.desc(),Absence.id.desc())
    if request.state.user.get('role') == 'teacher': q=q.where(or_(Absence.absent_teacher_id==request.state.user['teacher_id'],Absence.substitute_teacher_id==request.state.user['teacher_id']))
    if date_from:q=q.where(Absence.date>=date_from)
    if date_to:q=q.where(Absence.date<=date_to)
    if teacher_id:q=q.where(Absence.absent_teacher_id==teacher_id)
    if substitute_id:q=q.where(Absence.substitute_teacher_id==substitute_id)
    if group_id:q=q.where(Absence.class_group_id==group_id)
    return db.scalars(q).all()

"""Administrative operations: EducaMadrid sync trigger, email audit log and
academic-year reset."""
import logging
import os
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..core.deps import require_admin
from ..backup import history_initialised
from ..database import get_db
from ..models import Absence, AssignmentStatistic, EmailLog, HallwayDuty
from ..schemas import EmailLogOut, SyncPendingOut

router=APIRouter()
log=logging.getLogger('sustituye.admin')

def _ask_sync(method:str,path:str,timeout:float)->httpx.Response:
    url=os.getenv('SYNC_SERVICE_URL','http://sync:8080')
    send=httpx.post if method=='POST' else httpx.get
    try: return send(f'{url}{path}',headers={'X-Sync-Token':os.getenv('SYNC_TRIGGER_TOKEN','')},timeout=timeout)
    except httpx.RequestError:
        raise HTTPException(503,'El servicio de sincronización con EducaMadrid no está disponible ahora mismo.')
@router.post('/admin/sync-educamadrid')
def sync_educamadrid(request:Request):
    """Triggers the EducaMadrid substitution sync service on demand. The service is
    only reachable on the internal Docker network; SYNC_TRIGGER_TOKEN is an extra
    guard since it drives real browser automation with EducaMadrid credentials."""
    require_admin(request)
    response=_ask_sync('POST','/run',230.0)
    if response.status_code==409:
        return JSONResponse(status_code=409,content={'detail':'Ya hay una sincronización en curso. Espera a que termine.','code':'sync_in_progress'})
    if response.status_code!=200:
        log.error('The sync service answered %s',response.status_code)  # its own log has the cause
        raise HTTPException(502,'La sincronización ha fallado. El motivo está en el registro del servicio de sincronización.')
    return response.json()
@router.get('/admin/sync-pending',response_model=list[SyncPendingOut])
def sync_pending(request:Request):
    """The answers of the form that were not imported, for an administrator to review: among
    them, absences of teachers who had a duty in a session already ended (D-19). Each one is
    tried again in every sync, so what is resolved leaves the list by itself."""
    require_admin(request)
    response=_ask_sync('GET','/pending',10.0)
    if response.status_code!=200:
        log.error('The sync service answered %s to /pending',response.status_code)
        raise HTTPException(502,'No se ha podido leer la lista de respuestas pendientes.')
    return response.json()
@router.get('/admin/email-logs',response_model=list[EmailLogOut])
def email_logs(request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    return db.scalars(select(EmailLog).order_by(EmailLog.sent_at.desc(),EmailLog.id.desc())).all()
@router.post('/admin/reset-year')
def reset_year(request:Request,db:Session=Depends(get_db)):
    """Clears operational data (substitutions and assignment statistics) to start a new
    academic year, while keeping teachers, availability, groups, classrooms and timeslots.

    Disabled once the permanent history exists (decision D7): wiping absences and posts
    would destroy the history. A later phase replaces it with an explicit close of the
    current academic year and activation of the next one."""
    require_admin(request)
    if history_initialised(db):
        raise HTTPException(409,'El reinicio de curso está deshabilitado: el historial permanente ya existe. '
                                'El cierre de curso y la activación del siguiente se implementarán en una fase posterior.')
    absences_deleted=db.query(Absence).delete(synchronize_session=False)
    statistics_deleted=db.query(AssignmentStatistic).delete(synchronize_session=False)
    hallway_duties_deleted=db.query(HallwayDuty).delete(synchronize_session=False)
    db.commit()
    return {'absences_deleted':absences_deleted,'statistics_deleted':statistics_deleted,'hallway_duties_deleted':hallway_duties_deleted}

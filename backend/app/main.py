"""Application entry point: builds the FastAPI app, installs authentication and CORS,
and mounts the routers. Endpoint code lives in app/routers, business logic in
app/services and time handling in app/core/clock.py."""
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, ProgrammingError
from .auth import verify
from .backup import router as backup_router
from .core import startup_checks
from .core.history import is_history_protection
from .core.idempotency import IdempotencyError
from .database import engine
from .services.commitments import CommitmentError
from .services.locking import NotLocked
from .routers import absences, admin, auth, catalog, closures, hallway, reports, statistics, teachers

log=logging.getLogger('sustituye.api')


def configure_logging() -> None:
    """The application loggers ('sustituye.*') write at INFO to their own handler, so lines
    such as BACKUP_EXPORT (Q4) reach uvicorn's output: by default only WARNING and above
    would. propagate=False keeps them from being written twice if the root logger has a
    handler too. Idempotent: the handler is added only if the logger has none."""
    logger=logging.getLogger('sustituye')
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler=logging.StreamHandler()
        handler.setFormatter(logging.Formatter('%(levelname)s:     %(name)s: %(message)s'))
        logger.addHandler(handler)
    logger.propagate=False


configure_logging()


@asynccontextmanager
async def lifespan(_app:FastAPI):
    # Phase 1C.0a: starting the API never migrates nor seeds. It only checks that the
    # database is at the expected Alembic revision and that it connects with an
    # unprivileged application role; otherwise it refuses to start (uvicorn exits != 0).
    startup_checks.enforce(engine)
    yield


app=FastAPI(title='Teacher Substitution Manager',lifespan=lifespan)
app.add_middleware(CORSMiddleware,allow_origins=['http://localhost:3000','http://localhost:5173'],allow_methods=['*'],allow_headers=['*'])


# The whole API for the credential of the sync service (D-17): what importing an answer needs.
SYNC_REQUESTS={('GET','/teachers'),('GET','/timeslots'),('POST','/absences')}


@app.middleware('http')
async def administrator_only(request:Request,call_next):
    if request.url.path in {'/auth/login','/docs','/openapi.json','/redoc'} or request.method=='OPTIONS': return await call_next(request)
    header=request.headers.get('authorization','')
    if not header.startswith('Bearer '): return JSONResponse(status_code=401,content={'detail':'Authentication required'})
    try: request.state.user=verify(header[7:])
    except HTTPException as error: return JSONResponse(status_code=error.status_code,content={'detail':error.detail})
    if request.state.user.get('role')=='sync' and (request.method,request.url.path) not in SYNC_REQUESTS:
        return JSONResponse(status_code=403,content={'detail':'La credencial del sync no permite esta operación','code':'sync_not_allowed'})
    return await call_next(request)


# Phase 1B.1 database guards (migration 011). They fire at flush, or at COMMIT for the
# deferred real-time check, so they are mapped here once for every endpoint. PostgreSQL's
# own message (internal ids of teachers, records and sessions, never personal data) goes to
# the server log only, not to the response (AUD-05).
TEMPORAL_GUARDS = {
    'ex_teacher_real_time': (409, 'La operación dejaría a un profesor con dos actividades (o una actividad y una ausencia) '
                                  'que se solapan en el tiempo el mismo día. No se ha guardado ningún cambio.'),
    'ck_session_weekday': (422, 'La fecha no corresponde al día de la semana de la sesión, o es fin de semana. '
                                'No se ha guardado ningún cambio.'),
    # Migration 009 and 015: history that a request tried to change. The services check first;
    # these answer the races and whatever they did not foresee.
    'need_already_assigned': (409, 'Esa ausencia o puesto ya tiene un profesor asignado. No se ha guardado ningún cambio.'),
    'need_cancelled': (409, 'La ausencia o el puesto está anulado. No se ha guardado ningún cambio.'),
    'teachers_email_key': (409, 'Ya hay un profesor con ese correo. No se ha guardado ningún cambio.'),
    'history_protected': (409, 'La operación cambiaría datos protegidos del historial. No se ha guardado ningún cambio.'),
}
# Migration 014 / D-06: the exclusion constraints of duty_assignments detect the same conflict
# as ex_teacher_real_time (whichever fires first at COMMIT), so they answer with its code.
GUARD_CODES = {
    'ex_duty_assignments_real_time': 'ex_teacher_real_time',
    'ex_duty_assignments_teacher_session': 'ex_teacher_real_time',
    'uq_substitute_per_slot': 'ex_teacher_real_time',
    'uq_duty_assignments_absence_live': 'need_already_assigned',
    'uq_duty_assignments_hallway_live': 'need_already_assigned',
    'ck_need_cancelled_without_assignment': 'need_cancelled',
    'ck_need_reactivation': 'need_cancelled',
}


def unforeseen_integrity_error(request:Request, error:IntegrityError, constraint:str|None) -> JSONResponse:
    """H-05: a constraint no service checked first. The text of the error carries the values of
    the row (DETAIL), so neither the answer nor the log has it: only the constraint."""
    sqlstate = getattr(getattr(error, 'orig', None), 'sqlstate', None)
    status, code, message = {
        '23505': (409, 'duplicate_record', 'Ya existe un registro con esos datos. No se ha guardado ningún cambio.'),
        '23503': (422, 'related_record', 'Alguno de los datos indicados no existe o lo usan otros registros. No se ha guardado ningún cambio.'),
    }.get(sqlstate, (500, 'integrity_error', 'Error interno del servidor. No se ha guardado ningún cambio.'))
    log.log(logging.ERROR if status == 500 else logging.WARNING, '%s %s refused by an unforeseen constraint (%s, SQLSTATE %s)',
            request.method, request.url.path, constraint, sqlstate)
    return JSONResponse(status_code=status, content={'detail': message, 'code': code})


@app.exception_handler(IntegrityError)
async def temporal_guard_violation(request:Request, error:IntegrityError):
    diag = getattr(getattr(error, 'orig', None), 'diag', None)
    constraint = getattr(diag, 'constraint_name', None)
    code = GUARD_CODES.get(constraint, constraint)
    if code not in TEMPORAL_GUARDS and is_history_protection(error): code = 'history_protected'
    guard = TEMPORAL_GUARDS.get(code)
    if guard is None: return unforeseen_integrity_error(request, error, constraint)
    status, message = guard
    log.warning('%s %s refused by %s: %s', request.method, request.url.path, constraint,
                getattr(diag, 'message_primary', None))
    return JSONResponse(status_code=status, content={'detail': message, 'code': code})


@app.exception_handler(ProgrammingError)
async def insufficient_privilege(request:Request, error:ProgrammingError):
    """42501 (design 4.6): the application role tried something it may never do. It is a bug
    or a wrong configuration of the roles, never the user's fault: 500, and an ERROR line."""
    if getattr(getattr(error, 'orig', None), 'sqlstate', None) != '42501': raise error
    log.error('%s %s refused by the database privileges: %s', request.method, request.url.path,
              getattr(getattr(error.orig, 'diag', None), 'message_primary', None))
    return JSONResponse(status_code=500, content={'detail': 'Error interno del servidor. No se ha guardado ningún cambio.', 'code': 'insufficient_privilege'})


@app.exception_handler(NotLocked)
async def write_without_its_lock(request:Request, error:NotLocked):
    """Design 4.4, step 10: a bug of the application. Nothing was saved."""
    log.error('%s %s refused: %s', request.method, request.url.path, error)
    return JSONResponse(status_code=500, content={'detail': 'Error interno del servidor. No se ha guardado ningún cambio.', 'code': 'not_locked'})


@app.exception_handler(CommitmentError)
async def commitment_error(request:Request, error:CommitmentError):
    return JSONResponse(status_code=error.status, content={'detail': error.detail, 'code': error.code, **error.ids}, headers=getattr(error, 'headers', None))


@app.exception_handler(IdempotencyError)
async def idempotency_error(request:Request, error:IdempotencyError):
    # Same shape as the temporal guards: a human message plus a stable machine code.
    return JSONResponse(status_code=error.status, content={'detail': error.detail, 'code': error.code}, headers=error.headers)


for module in (auth, teachers, catalog, absences, hallway, closures, admin, statistics, reports):
    app.include_router(module.router)
app.include_router(backup_router)

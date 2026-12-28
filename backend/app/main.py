"""Application entry point: builds the FastAPI app, installs authentication and CORS,
and mounts the routers. Endpoint code lives in app/routers, business logic in
app/services and time handling in app/core/clock.py."""
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from .auth import verify
from .backup import router as backup_router
from .core import startup_checks
from .core.idempotency import IdempotencyError
from .database import engine
from .routers import absences, admin, auth, catalog, hallway, reports, statistics, teachers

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


@app.middleware('http')
async def administrator_only(request:Request,call_next):
    if request.url.path in {'/auth/login','/docs','/openapi.json','/redoc'} or request.method=='OPTIONS': return await call_next(request)
    header=request.headers.get('authorization','')
    if not header.startswith('Bearer '): return JSONResponse(status_code=401,content={'detail':'Authentication required'})
    try: request.state.user=verify(header[7:])
    except HTTPException as error: return JSONResponse(status_code=error.status_code,content={'detail':error.detail})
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
}
# Migration 014 / D-06: the exclusion constraints of duty_assignments detect the same conflict
# as ex_teacher_real_time (whichever fires first at COMMIT), so they answer with its code.
GUARD_CODES = {
    'ex_duty_assignments_real_time': 'ex_teacher_real_time',
    'ex_duty_assignments_teacher_session': 'ex_teacher_real_time',
}


@app.exception_handler(IntegrityError)
async def temporal_guard_violation(request:Request, error:IntegrityError):
    diag = getattr(getattr(error, 'orig', None), 'diag', None)
    constraint = getattr(diag, 'constraint_name', None)
    code = GUARD_CODES.get(constraint, constraint)
    guard = TEMPORAL_GUARDS.get(code)
    if guard is None: raise error  # any other constraint keeps its previous behaviour (500)
    status, message = guard
    log.warning('%s %s refused by %s: %s', request.method, request.url.path, constraint,
                getattr(diag, 'message_primary', None))
    return JSONResponse(status_code=status, content={'detail': message, 'code': code})


@app.exception_handler(IdempotencyError)
async def idempotency_error(request:Request, error:IdempotencyError):
    # Same shape as the temporal guards: a human message plus a stable machine code.
    return JSONResponse(status_code=error.status, content={'detail': error.detail, 'code': error.code}, headers=error.headers)


for module in (auth, teachers, catalog, absences, hallway, admin, statistics, reports):
    app.include_router(module.router)
app.include_router(backup_router)

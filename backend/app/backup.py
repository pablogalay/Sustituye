import json, logging
from datetime import date, datetime, time
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session
from . import backup_v2
from .core.clock import ensure_utc
from .core.deps import current_user, require_admin
from .database import get_db
from .models import Absence, AcademicYear, AssignmentStatistic, Availability, ClassGroup, Classroom, HallwayDuty, Teacher, TimeSlot

router = APIRouter(prefix='/backup', tags=['backup'])
log = logging.getLogger('sustituye.backup')

# Parent -> child order (respects foreign keys for INSERT). Deletion during
# import runs this list in reverse so children are cleared before the parents
# they reference, avoiding FK violations without needing to disable
# constraints (which typically requires elevated Postgres privileges).
TABLES = [
    ('class_groups', ClassGroup),
    ('classrooms', Classroom),
    ('teachers', Teacher),
    ('timeslots', TimeSlot),
    ('availability', Availability),
    ('assignment_statistics', AssignmentStatistic),
    ('absences', Absence),
    ('hallway_duties', HallwayDuty),  # JSON key kept for format compatibility; table is hallway_posts since 009
]

# The import below empties every table above and re-inserts the file's rows. Once the
# permanent history exists (migrations 009/010: academic_years, operations,
# duty_assignments, load_adjustments, record_changes) that is no longer a restore: those
# tables are not in the file, are append-only, and point at the very absences, posts,
# teachers and sessions it would delete. So a restore is refused as soon as the history
# has been initialised; a versioned export and a restore onto an empty database arrive
# in Phase 1E. Exporting is format 2 (GET /backup/export/v2, encrypted; app/backup_v2.py).
HISTORY_RESTORE_BLOCKED = ('La restauración de copias está deshabilitada desde que existe el historial permanente '
                           '(cursos, operaciones y asignaciones): borraría o desincronizaría datos históricos. '
                           'La nueva restauración sobre una base de datos vacía llegará en la Fase 1E.')


def history_initialised(db: Session) -> bool:
    return db.scalar(select(AcademicYear.id).limit(1)) is not None


def _columns(model):
    """Columns of the version-1 backup format (still read by the import below). The history
    columns added by migration 009 (deferred on the models) are left out: the format stays
    exactly as before, and history is not restorable from it anyway."""
    deferred = {prop.columns[0].name for prop in model.__mapper__.column_attrs if prop.deferred}
    return [column for column in model.__table__.columns if column.name not in deferred]


def _deserialize_value(column, value):
    if value is None: return None
    python_type = column.type.python_type
    if python_type in (date, datetime, time) and isinstance(value, str):
        parsed = python_type.fromisoformat(value)
        # Backups taken before instants became timestamptz hold naive UTC wall times.
        if python_type is datetime and getattr(column.type, 'timezone', False): parsed = ensure_utc(parsed)
        return parsed
    return value


V1_RETIRED = ('La exportación en formato 1 se ha retirado: era parcial y entregaba en claro los datos personales y los hashes '
              'de las contraseñas. Use la exportación cifrada (formato 2).')


@router.get('/export')
def export_database(request: Request):
    """Format 1 is retired (Q10; Q1: every backup is encrypted). 410 with a stable code."""
    require_admin(request)
    return JSONResponse(status_code=410, content={'detail': V1_RETIRED, 'code': 'BACKUP_FORMAT_V1_RETIRED'})


@router.get('/export/v2')
def export_database_v2(request: Request, db: Session = Depends(get_db)):
    """Encrypted backup, format 2 (design 8.3, D-22 a). Lives next to the retired /export in
    this router (prefix /backup, admin only) so the two formats share one place and the
    frontend only changes the path."""
    require_admin(request)
    try:
        recipient = backup_v2.backup_recipient()  # before reading anything: never served in clear
        export = backup_v2.build_export(db)
        body = backup_v2.encrypt(export.plaintext, recipient)
    except backup_v2.BackupExportError as error:
        return JSONResponse(status_code=error.status, content={'detail': error.detail, 'code': error.code})
    user = current_user(request)
    operation = backup_v2.record_export(db, user)  # after the snapshot, in another transaction (8.6)
    backup_v2.log_export(user, export.manifest, len(body), operation)
    filename = backup_v2.filename(export.manifest)
    return Response(content=body, media_type=backup_v2.MEDIA_TYPE, headers={'Content-Disposition': f'attachment; filename="{filename}"'})


@router.post('/import')
async def import_database(request: Request, db: Session = Depends(get_db), file: UploadFile = File(...)):
    require_admin(request)
    try:
        payload = json.loads(await file.read())
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(422, 'El archivo no es un JSON válido')
    tables = payload.get('tables') if isinstance(payload, dict) else None
    if not isinstance(tables, dict):
        raise HTTPException(422, 'El archivo no tiene el formato de copia de seguridad esperado')
    if history_initialised(db):
        raise HTTPException(409, HISTORY_RESTORE_BLOCKED)

    try:
        for name, model in reversed(TABLES):
            db.query(model).delete(synchronize_session=False)
        for name, model in TABLES:
            rows = tables.get(name) or []
            if not isinstance(rows, list): raise ValueError(f'"{name}" debe ser una lista')
            columns = _columns(model)
            mappings = [{c.name: _deserialize_value(c, row.get(c.name)) for c in columns if c.name in row} for row in rows]
            if mappings: db.bulk_insert_mappings(model, mappings)
        if db.bind.dialect.name == 'postgresql':
            for name, model in TABLES:
                primary_key = model.__table__.primary_key.columns.keys()
                if primary_key == ['id']:
                    table = model.__tablename__
                    db.execute(text(
                        f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE((SELECT MAX(id) FROM {table}), 1), (SELECT MAX(id) FROM {table}) IS NOT NULL)"
                    ))
    except (IntegrityError, DataError, KeyError, ValueError, TypeError, AttributeError) as error:
        db.rollback()
        # str(error) carries the SQL, its parameters and the rejected values (names, emails,
        # password hashes): neither the response nor the log may include it (AUD-05).
        orig = getattr(error, 'orig', None)
        log.warning('Backup import refused at table %s: %s (SQLSTATE %s, constraint %s)', name, type(error).__name__,
                    getattr(orig, 'sqlstate', None), getattr(getattr(orig, 'diag', None), 'constraint_name', None))
        raise HTTPException(422, 'No se pudo restaurar la copia de seguridad: datos no válidos o incompletos. No se ha guardado ningún cambio.')

    db.commit()
    return {'ok': True, 'tables_restored': {name: len(tables.get(name) or []) for name, _ in TABLES}}

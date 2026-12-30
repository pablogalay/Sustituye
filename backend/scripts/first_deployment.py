"""Pieces of the first deployment on a new server that need Python (docs/primer-despliegue.md).

ops/deploy/primer-despliegue.sh and .ps1 run them inside one-off containers of the api image. The JSON
file is the export of the version before the permanent history (format 1); it arrives through standard
input, so that it is never copied into an image, a container or a volume.

    python -m scripts.first_deployment check-env               variables of .env
    python -m scripts.first_deployment check-json < copia.json format, without a database
    python -m scripts.first_deployment check-sync < imported_ids.json   answers of the form already imported
    python -m scripts.first_deployment state                   what the database holds
    python -m scripts.first_deployment load < copia.json       empty database -> revision 008 with the data
    python -m scripts.first_deployment preflight               phase PRE of the preflight on it
    python -m scripts.first_deployment compare < copia.json    migrated database against the file; leaves the mark COMPROBADA
    python -m scripts.first_deployment check --web URL         the whole deployment, already started
    python -m scripts.first_deployment finish                  leaves the mark that ends the procedure

The database is the one of DATABASE_URL. Only ``load``, ``compare`` (its mark) and ``finish`` write, and ``load`` never over data:
it needs a database without tables, or one at 008 without rows. If it already holds the same file, it says so
and writes nothing; if it holds anything else, it refuses.

Output: codes, counts, dates and internal ids; never a value of a row, a password or a URL.
Exit codes: 0 done; 2 refused or not valid; 4 execution error; 11 and 13, codes 1 (warnings) and 3 (manual
decision) of the preflight: Docker and Python also end with 1 when they cannot even run the command.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path: sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import MetaData, inspect, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402

from app.core.startup_checks import EXPECTED_ALEMBIC_REVISION  # noqa: E402
from scripts import import_json_history_rehearsal as rehearsal, preflight_migration as preflight  # noqa: E402
from scripts.diagnose_seed_traces import ToolError, describe_error, make_engine, read_only_transaction  # noqa: E402

OK, WARNINGS, REFUSED, MANUAL, FAILED = 0, 11, 2, 13, 4
LOAD_REVISION = rehearsal.IMPORT_REVISION
MARK = 'sustituye: primer despliegue terminado'
# The data were equal to the file before starting the application. From then on they may change: a cut between
# starting and finishing resumes from here.
COMPARED_MARK = 'sustituye: primer despliegue comprobado'
# What the migration and the final check record. Anything else means that the application has been in use.
OWN_OPERATIONS = ('LEGACY_MIGRATION', 'BACKUP_EXPORT')
EMPTY, TO_LOAD, LOADED, MIGRATED, COMPARED, DONE, IN_USE, UNKNOWN = 'VACIA', 'SIN_CARGAR', 'CARGADA', 'MIGRADA', 'COMPROBADA', 'TERMINADA', 'EN_USO', 'DESCONOCIDA'


class Refused(Exception):
    """The procedure cannot go on; nothing has been written."""


def database_url() -> str:
    url = os.getenv('DATABASE_URL')
    if not url: raise Refused('Falta DATABASE_URL.')
    return url


# ------------------------------------------------------------------ the state of the database
def read_state(connection) -> str:
    tables = set(inspect(connection).get_table_names())
    comment = connection.execute(text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()")).scalar()
    if (comment or '').startswith(MARK): return DONE
    if not tables: return EMPTY
    if 'alembic_version' not in tables: return UNKNOWN
    versions = [row[0] for row in connection.execute(text('SELECT version_num FROM alembic_version'))]
    if versions == [LOAD_REVISION]:
        filled = any(connection.execute(text(f'SELECT EXISTS (SELECT 1 FROM {name})')).scalar() for name in (*rehearsal.EXPECTED_TABLES, 'email_logs'))
        return LOADED if filled else TO_LOAD
    if versions == [EXPECTED_ALEMBIC_REVISION]:
        if (comment or '').startswith(COMPARED_MARK): return COMPARED
        kinds = [row[0] for row in connection.execute(text('SELECT DISTINCT kind FROM operations'))]
        return IN_USE if set(kinds) - set(OWN_OPERATIONS) else MIGRATED
    return UNKNOWN


def leave_mark(connection, mark: str) -> None:
    name = connection.engine.dialect.identifier_preparer.quote(connection.execute(text('SELECT current_database()')).scalar())
    when = connection.execute(text("SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI')")).scalar()
    connection.execute(text(f"COMMENT ON DATABASE {name} IS '{mark} {when} UTC'"))


def state(_args) -> int:
    with read_only_transaction(database_url()) as connection: print(read_state(connection))
    return OK


# ------------------------------------------------------------------ the JSON file
def read_payload(stream) -> tuple[dict, object]:
    data = stream.read()
    if data.startswith((b'age-encryption.org/', b'-----BEGIN AGE')):
        raise Refused('El archivo es una copia cifrada (.age) de la versión nueva. Aquí hace falta el JSON que exporta la versión anterior.')
    try:
        payload = json.loads(data.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        raise Refused('El archivo no es un JSON válido: está dañado, incompleto o no es la copia.') from None
    if isinstance(payload, dict) and 'manifest' in payload:
        raise Refused('El archivo es una copia de formato 2. Aquí hace falta el JSON que exporta la versión anterior (formato 1).')
    try:
        exported_at = rehearsal.check_payload(payload)
    except SystemExit as error:
        raise Refused(f'El archivo no es una exportación de la versión anterior: {error}') from None
    return payload['tables'], exported_at


def counts(tables: dict) -> str:
    return ', '.join(f'{name} {len(tables[name])}' for name in rehearsal.EXPECTED_TABLES)


def check_json(_args) -> int:
    tables, exported_at = read_payload(sys.stdin.buffer)
    print(f'Exportado el {exported_at:%Y-%m-%d %H:%M} UTC, formato 1. Filas: {counts(tables)}.')
    if not tables['teachers'] or not tables['timeslots']: raise Refused('El archivo no tiene profesorado o no tiene sesiones: no es la copia de un centro en uso.')
    return OK


def check_sync(_args) -> int:
    """Without its ledger, the first sync would import every answer of the form again."""
    try: ids = json.loads(sys.stdin.buffer.read().decode('utf-8-sig')).get('imported_ids')
    except (UnicodeDecodeError, ValueError, AttributeError): ids = None
    if not isinstance(ids, list) or not ids:
        raise Refused('sync/data/imported_ids.json no contiene respuestas importadas: no es el del servidor anterior o está dañado. '
                      'Si allí no se había sincronizado nunca, use la opción de desplegar sin estado del sync.')
    print(f'Respuestas de EducaMadrid ya importadas: {len(ids)}.')
    return OK


def reflect(engine) -> MetaData:
    metadata = MetaData(); metadata.reflect(engine, only=list(rehearsal.EXPECTED_TABLES)); return metadata


def differences(connection, metadata: MetaData, rows: dict) -> int:
    return sum(differing for _, _, _, differing in rehearsal.compare_with_json(connection, metadata, rows))


def load(_args) -> int:
    url = database_url()
    tables, _ = read_payload(sys.stdin.buffer)
    engine = make_engine(url)
    try:
        with engine.connect() as connection: found = read_state(connection)
        if found not in (EMPTY, TO_LOAD, LOADED): raise Refused(f'La base no está vacía (estado {found}): no se carga nada.')
        if found == EMPTY and (done := rehearsal.alembic(url, 'upgrade', LOAD_REVISION)).returncode:
            raise ToolError(f'alembic upgrade {LOAD_REVISION} ha fallado: {(done.stderr.strip().splitlines() or ["sin detalle"])[-1]}')
        metadata = reflect(engine)
        try:
            rows = rehearsal.validate(tables, metadata)
        except SystemExit as error:
            raise Refused(f'Un dato del archivo no es válido: {error}') from None
        with engine.begin() as connection:
            if found == LOADED:
                if differences(connection, metadata, rows): raise Refused('La base ya tiene otros datos, que no son los de este archivo: no se carga nada.')
                print('Los datos de este archivo ya estaban cargados: no se ha escrito nada.')
                return OK
            # The server would write the offending values of a refused row in its log.
            if connection.execute(text("SELECT current_setting('is_superuser')")).scalar() == 'on':
                for setting in ('log_min_messages', 'log_min_error_statement'): connection.execute(text(f"SET LOCAL {setting} = 'panic'"))
            for name in rehearsal.EXPECTED_TABLES:
                table = metadata.tables[name]
                if rows[name]: connection.execute(table.insert(), rows[name])
                if 'id' in table.columns:
                    connection.execute(text(f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM {name}"))
            if differences(connection, metadata, rows): raise ToolError('Lo cargado no coincide con el archivo: se deshace.')
    except SQLAlchemyError as error:
        raise ToolError(f'La base ha rechazado los datos y no se ha guardado ninguno ({describe_error(error)}).') from None
    finally:
        engine.dispose()
    print(f'Cargado y releído, sin diferencias. Filas: {counts(tables)}.')
    return OK


def run_preflight(args) -> int:
    """The PRE phase as in scripts/preflight_migration.py, read-only, on the base just loaded. That
    command only accepts rehearsal databases; this one, only a base at 008."""
    with read_only_transaction(database_url()) as connection:
        if (found := read_state(connection)) != LOADED: raise Refused(f'La validación necesita los datos cargados en la revisión 008 (estado {found}).')
        checks = preflight.evaluate(preflight.Context(phase=preflight.PRE, connection=connection, baseline=args.baseline))
    code = preflight.exit_code(checks)
    for check in checks:
        if check['status'] in (preflight.DETECTED, preflight.ERROR, preflight.NOT_EVALUABLE) and preflight.PRE in check['phases']:
            print(f"  {check['code']}  {check['title']}: {check['count'] if check['count'] is not None else check['status']}  {', '.join(map(str, check['ids'][:20]))}{f" y {len(check['ids']) - 20} más" if len(check['ids']) > 20 else ''}")
    print(f'Validación previa: código {code}, {preflight.MEANING[code]}.')
    return {preflight.EXIT_WARNING: WARNINGS, preflight.EXIT_MANUAL: MANUAL}.get(code, code)


def compare(_args) -> int:
    """After migrating: every value of the file is still in its row, and nothing else is LEGACY."""
    tables, _ = read_payload(sys.stdin.buffer)
    engine = make_engine(database_url())
    try:
        with engine.connect() as connection:
            if (found := read_state(connection)) not in (MIGRATED, COMPARED, IN_USE, DONE): raise Refused(f'La base no está migrada (estado {found}).')
            metadata = MetaData(); metadata.reflect(engine, only=[rehearsal.AFTER_009.get(n, n) for n in rehearsal.EXPECTED_TABLES])
            expected = MetaData()
            for name in rehearsal.EXPECTED_TABLES:  # the old columns of each table, under its old name
                table = metadata.tables[rehearsal.AFTER_009.get(name, name)]
                known = set(tables[name][0]) if tables[name] else {c.name for c in table.columns}
                rehearsal.sa.Table(name, expected, *(rehearsal.sa.Column(c.name, c.type, primary_key=c.primary_key, nullable=True) for c in table.columns if c.name in known))
            found_rows = rehearsal.compare_with_json(connection, expected, rehearsal.validate(tables, expected), rehearsal.AFTER_009)
            held = (sum(r['substitute_teacher_id'] is not None for r in tables['absences']) + sum(r['teacher_id'] is not None for r in tables['hallway_duties']))
            duties = connection.execute(text("SELECT count(*) FROM duty_assignments WHERE mode = 'LEGACY'")).scalar()
        for name, in_file, in_base, differing in found_rows: print(f'  {name}: archivo {in_file}, base {in_base}, diferencias {differing}')
        print(f'  guardias en el historial: archivo {held}, base {duties}')
        if duties != held or any(differing for *_, differing in found_rows): raise Refused('La base migrada no es equivalente al archivo.')
        if found == MIGRATED:
            with engine.begin() as connection: leave_mark(connection, COMPARED_MARK)
    finally:
        engine.dispose()
    return OK


# ------------------------------------------------------------------ configuration and final checks
ROLE_URL = re.compile(r'postgresql\+psycopg://sustituye_app:[A-Za-z0-9_-]{16,}@db:5432/substitutions')


def environment_problems(environ) -> list[str]:
    from app import backup_v2
    problems = [f'{name}: {status}' for name, status in preflight.secret_states(environ).items() if status != 'propio']
    if environ.get('SYNC_API_TOKEN') and environ.get('SYNC_API_TOKEN') == environ.get('SYNC_TRIGGER_TOKEN'): problems.append('SYNC_API_TOKEN: igual que SYNC_TRIGGER_TOKEN')
    if environ.get('ADMIN_EMAIL', '').strip() in ('', 'admin@school.local'): problems.append('ADMIN_EMAIL: sin definir')
    if not ROLE_URL.fullmatch(environ.get('APP_DATABASE_URL', '')):
        problems.append('APP_DATABASE_URL: no es la de sustituye_app en db:5432/substitutions con una contraseña de 16 o más letras, cifras, «-» o «_»')
    try: backup_v2.backup_recipient()
    except Exception: problems.append('BACKUP_RECIPIENT: falta la clave pública age1… de las copias, o no es válida')
    return problems


def check_env(_args) -> int:
    if problems := environment_problems(os.environ): raise Refused('Variables de .env que hay que corregir (no se muestran los valores):\n  - ' + '\n  - '.join(problems))
    print('Variables de .env correctas.')
    return OK


def verified_export(url: str) -> dict:
    """The encrypted backup, as the application makes it, opened with a throwaway key and verified. The
    real one can only be opened by the custodian."""
    import pyrage
    from sqlalchemy.orm import Session
    from app import backup_v2
    from scripts.verify_backup import verify_document
    engine = make_engine(url)
    try:
        with Session(engine) as db: export = backup_v2.build_export(db)
    finally:
        engine.dispose()
    identity = pyrage.x25519.Identity.generate()
    document = json.loads(pyrage.decrypt(backup_v2.encrypt(export.plaintext, identity.to_public()), [identity]))
    if codes := verify_document(document).codes: raise Refused(f'La copia cifrada no pasa el verificador: {", ".join(sorted(codes))}')
    return document


def check(args) -> int:
    """Everything a person would look at after starting, through the web container."""
    import httpx
    from app.core.startup_checks import collect_problems
    url = database_url()
    engine = make_engine(url)
    try: problems = collect_problems(engine)
    finally: engine.dispose()
    if problems: raise Refused('La autocomprobación de arranque falla:\n  - ' + '\n  - '.join(problems))
    print('  autocomprobación de arranque: correcta')
    with httpx.Client(base_url=args.web, timeout=60) as web:
        def ask(path, expected=200, **kw):
            answer = web.request(kw.pop('method', 'GET'), path, **kw)
            if answer.status_code != expected: raise Refused(f'{path} responde {answer.status_code} en lugar de {expected}.')
            return answer
        if 'id="root"' not in ask('/').text: raise Refused('La web no entrega la aplicación.')
        ask('/api/teachers', 401)
        token = ask('/api/auth/login', method='POST', json={'email': os.environ['ADMIN_EMAIL'], 'password': os.environ['ADMIN_PASSWORD']}).json()['access_token']
        admin = {'Authorization': f'Bearer {token}'}
        for path in ('teachers', 'timeslots', 'groups', 'classrooms', 'availability', 'absences', 'statistics'):
            print(f'  GET /{path}: {len(ask(f"/api/{path}", headers=admin).json())}')
        for path in ('dashboard', 'hallway-duties', 'school-closures', 'admin/email-logs', 'admin/scheduler-runs'): ask(f'/api/{path}', headers=admin)
        ask('/api/teachers', headers={'Authorization': f'Bearer {os.environ["SYNC_API_TOKEN"]}'})
        print('  entrada de la administración y credencial del sync: correctas')
        ask('/api/admin/sync-pending', headers=admin)
        print('  servicio de sincronización: responde')
        if not ask('/api/backup/export/v2', headers=admin).content.startswith(b'age-encryption.org/v1'): raise Refused('La copia no está cifrada.')
    document = verified_export(url)
    print(f"  copia cifrada: se entrega, y su contenido pasa el verificador ({len(document['tables'])} tablas)")
    return OK


def finish(_args) -> int:
    engine = make_engine(database_url())
    try:
        with engine.begin() as connection:
            found = read_state(connection)
            if found not in (COMPARED, DONE): raise Refused(f'La base no se ha comparado con el archivo (estado {found}).')
            if found != DONE: leave_mark(connection, MARK)
    finally:
        engine.dispose()
    return OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m scripts.first_deployment', description=__doc__.split('\n\n')[0])
    commands = parser.add_subparsers(required=True, metavar='orden')
    for name, run in (('check-env', check_env), ('check-json', check_json), ('check-sync', check_sync), ('state', state), ('load', load), ('preflight', run_preflight),
                      ('compare', compare), ('check', check), ('finish', finish)):
        command = commands.add_parser(name); command.set_defaults(run=run)
        if name == 'preflight': command.add_argument('--baseline', choices=sorted(preflight.BASELINES), default=preflight.DEFAULT_BASELINE)
        if name == 'check': command.add_argument('--web', default='http://web')
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except Refused as error:
        print(f'NO SE CONTINÚA. {error}', file=sys.stderr)
        return REFUSED
    except ToolError as error:
        print(f'ERROR. {error}', file=sys.stderr)
        return FAILED
    except Exception as error:  # the message of an unexpected error may quote a row or a URL
        place = error.__traceback__
        while place.tb_next: place = place.tb_next
        print(f'ERROR inesperado ({type(error).__name__}, {Path(place.tb_frame.f_code.co_filename).name}:{place.tb_lineno}).', file=sys.stderr)
        return FAILED


if __name__ == '__main__': sys.exit(main())

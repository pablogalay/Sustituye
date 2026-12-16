"""Read-only diagnosis of possible demonstration-data traces (design v3.1, 9.3; step b08).

Until Phase 1C.0a the API container ran a seed on every start. This tool looks for the
traces it may have left (indicators I-1 to I-7) in a RESTORED COPY, never in production:

    cd backend
    DIAGNOSE_DATABASE_URL=postgresql+psycopg://...@127.0.0.1:55433/sustituye_rehearsal \\
        python -m scripts.diagnose_seed_traces --output-dir C:/SustituyeEnsayo/informes

It writes ``seed-traces-<date>.json`` and ``.md``: internal ids and counts only, never names
nor e-mail addresses. It never writes to the database, and it proposes no action: what to do
with a record that has indicators is a decision of the school.

Exit codes: 0 no indicator; 1 some indicator, or a diagnosis that could not be complete;
4 execution error (no connection, or no read-only transaction). 2 and 3 are not used here.

``ToolError``, ``read_only_transaction`` and the output helpers are shared with
``scripts/preflight_migration.py`` (code W-04 is this diagnosis).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path: sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.devtools.seed_demo import CLASSROOM_NAMES, GROUP_NAMES, PERIOD_TIMES, WEEKDAYS  # noqa: E402
from app.history_rehearsal import refuse_target  # noqa: E402

TOOL_VERSION = '1.0'
URL_VARIABLE = 'DIAGNOSE_DATABASE_URL'
MAX_IDS = 50
EXIT_OK, EXIT_WARNING, EXIT_BLOCKING, EXIT_MANUAL, EXIT_ERROR = 0, 1, 2, 3, 4

NOTICE = ('Un indicio no demuestra la procedencia. Ningún registro se modifica ni se elimina por este informe.')

NONE, WEAK, STRONG = 'SIN_INDICIOS', 'INDICIO_DEBIL', 'INDICIO_FUERTE'
DETECTED, NOT_DETECTED, NOT_EVALUABLE, CONTEXT = 'DETECTADO', 'NO_DETECTADO', 'NO_EVALUABLE', 'CONTEXTO'

# Rows the old seed created in an empty database (app/seed.py before 1C.0a).
SEEDED = {'teachers': 20, 'class_groups': len(GROUP_NAMES), 'classrooms': len(CLASSROOM_NAMES)}

# A connection parameter in the query string wins over the host and database that
# refuse_target() has checked, so these are never accepted.
_REDIRECTING = {'host', 'hostaddr', 'port', 'dbname', 'service', 'options', 'user'}


class ToolError(Exception):
    """The tool cannot give an answer (exit code 4). The message is safe to print."""


def describe_error(error: Exception) -> str:
    """SQLSTATE or class name. Never the text: a database message may quote row values."""
    return getattr(getattr(error, 'orig', None), 'sqlstate', None) or type(error).__name__


def require_rehearsal_target(url: str) -> None:
    refusal = refuse_target(url)
    if refusal: raise ToolError(refusal)


def make_engine(url: str, **kw):
    parsed = make_url(url)
    if not parsed.get_backend_name().startswith('postgresql'): raise ToolError('Solo se admiten bases PostgreSQL.')
    redirecting = sorted(_REDIRECTING & set(parsed.query))
    if redirecting: raise ToolError(f'La URL no puede llevar estos parámetros: {", ".join(redirecting)}.')
    return create_engine(parsed, future=True, poolclass=NullPool, hide_parameters=True, **kw)


def _set_read_only(connection) -> None:
    connection.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))


@contextmanager
def read_only_transaction(url: str):
    """One REPEATABLE READ READ ONLY transaction, always rolled back. It is verified, not
    assumed: anything else is a ToolError before a single table is read."""
    engine = make_engine(url, connect_args={'connect_timeout': 10})
    try:
        connection = engine.connect()
    except SQLAlchemyError as error:
        raise ToolError(f'No se puede conectar a la base de datos ({describe_error(error)}).') from None
    try:
        try:
            _set_read_only(connection)
            mode = connection.execute(text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")).one()
        except SQLAlchemyError as error:
            raise ToolError(f'No se puede fijar la transacción de solo lectura ({describe_error(error)}).') from None
        if tuple(mode) != ('repeatable read', 'on'):
            raise ToolError('La transacción no es REPEATABLE READ READ ONLY: no se ha leído nada.')
        yield connection
    finally:
        connection.rollback()
        connection.close()
        engine.dispose()


def rows(connection, sql: str, **params):
    return connection.execute(text(sql), params).all()


def has_table(connection, name: str) -> bool:
    return connection.execute(text('SELECT to_regclass(:name) IS NOT NULL'), {'name': f'public.{name}'}).scalar()


def has_column(connection, table: str, column: str) -> bool:
    return bool(rows(connection, "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(:t) AND attname = :c AND NOT attisdropped",
                     t=f'public.{table}', c=column))


# ------------------------------------------------------------------ indicators
def _indicator(code: str, title: str, weight: str, status: str, ids=(), **data) -> dict:
    return {'code': code, 'title': title, 'weight': weight, 'status': status, 'count': len(ids),
            'ids': list(ids)[:MAX_IDS], 'data': data}


def _teachers(connection) -> dict:
    title = 'Profesores con correo, nombre y apellido de ejemplo'
    readable = connection.execute(text(
        "SELECT bool_and(has_column_privilege('public.teachers', c, 'SELECT')) FROM unnest(ARRAY['email','first_name','last_name']) c")).scalar()
    if not readable:
        return _indicator('I-1', title, STRONG, NOT_EVALUABLE, reason='el rol de conexión no puede leer teachers.email')
    # Only ids and booleans leave the server.
    found = rows(connection, r"""
        SELECT id, first_name ~ '^Teacher\d+$' AND last_name ~ '^Example\d\d$' AS named
        FROM teachers WHERE email ~* '^teacher\d+@school\.local$' ORDER BY id""")
    ids = [row.id for row in found if row.named]
    return _indicator('I-1', title, STRONG, DETECTED if ids else NOT_DETECTED, ids, email_pattern_matches=len(found))


def _unused_names(connection, code: str, table: str, column: str, names, title: str) -> dict:
    """I-2 / I-3: every seeded name present, holding the lowest ids, and used by no absence."""
    found = rows(connection, f"""
        SELECT x.id, EXISTS (SELECT 1 FROM absences a WHERE a.{column} = x.id) AS used,
               (SELECT count(*) FROM {table} y WHERE y.id < x.id) AS lower_ids
        FROM {table} x WHERE x.name = ANY(:names) ORDER BY x.id""", names=list(names))
    complete = len(found) == len(names)
    lowest = complete and all(row.lower_ids < len(names) for row in found)
    used = sum(row.used for row in found)
    detected = lowest and not used
    return _indicator(code, title, STRONG, DETECTED if detected else NOT_DETECTED, [row.id for row in found] if detected else [],
                      names_found=len(found), names_expected=len(names), lowest_ids=lowest, used=used)


def _sessions(connection) -> dict:
    seeded = {(day, period): times for day in WEEKDAYS for period, times in enumerate(PERIOD_TIMES, start=1)}
    found = rows(connection, 'SELECT id, weekday, period_number, start_time, end_time FROM timeslots ORDER BY id')
    ids = [row.id for row in found if seeded.get((row.weekday, row.period_number)) == (row.start_time, row.end_time)]
    return _indicator('I-4', 'Sesiones con el horario exacto de la semilla (puede ser el horario real del centro)', WEAK,
                      DETECTED if ids else NOT_DETECTED, ids, total=len(found))


def _id_gaps(connection) -> dict:
    """Ids 1..n missing at the start of a non-empty table, n being the rows the seed created.
    Not applied to timeslots: migrations 002 and 004 alone already consume ids there."""
    gaps = {}
    for table, count in SEEDED.items():
        first = connection.execute(text(f'SELECT min(id) FROM {table}')).scalar()
        if first is not None and first > count: gaps[table] = f'1-{first - 1}'
    return _indicator('I-5', 'Faltan los primeros ids, compatible con filas sembradas y borradas después', WEAK,
                      DETECTED if gaps else NOT_DETECTED, missing_ids=gaps) | {'count': len(gaps)}


def _availability(connection) -> dict:
    """Teachers whose availability is EXACTLY the pattern of the seed over every session."""
    current = 'AND v.valid_to IS NULL' if has_column(connection, 'availability', 'valid_to') else ''
    eligible = "(t.id + s.id) % 4 <> 0"
    seeded_type = "CASE WHEN (t.id + s.id) % 5 <> 0 THEN 'GUARD' ELSE 'SUPPORT' END"
    ids = [row.id for row in rows(connection, f"""
        SELECT t.id FROM teachers t CROSS JOIN timeslots s
        LEFT JOIN availability v ON v.teacher_id = t.id AND v.timeslot_id = s.id {current}
        GROUP BY t.id
        HAVING count(*) FILTER (WHERE {eligible}) > 0
           AND bool_and(CASE WHEN {eligible} THEN v.duty_type IS NOT DISTINCT FROM {seeded_type} ELSE v.id IS NULL END)
        ORDER BY t.id""")]
    total, matching = connection.execute(text(f"""
        SELECT count(*), count(*) FILTER (WHERE {eligible} AND v.duty_type = {seeded_type})
        FROM availability v JOIN teachers t ON t.id = v.teacher_id JOIN timeslots s ON s.id = v.timeslot_id WHERE true {current}""")).one()
    return _indicator('I-6', 'Profesores cuya disponibilidad es exactamente el patrón de la semilla', STRONG,
                      DETECTED if ids else NOT_DETECTED, ids, availability_total=total, availability_matching=matching)


def _unknown_start(connection) -> dict:
    title = 'Disponibilidades sin fecha de inicio (anteriores al historial)'
    if not has_column(connection, 'availability', 'valid_from'):
        return _indicator('I-7', title, CONTEXT, CONTEXT, reason='la columna valid_from no existe antes de la migración 009')
    count = connection.execute(text('SELECT count(*) FROM availability WHERE valid_from IS NULL')).scalar()
    return _indicator('I-7', title, CONTEXT, CONTEXT) | {'count': count}


def classify(indicators: list[dict]) -> str:
    """The strongest weight among the detected indicators. There is no 'proven' class."""
    weights = {item['weight'] for item in indicators if item['status'] == DETECTED}
    return STRONG if STRONG in weights else WEAK if WEAK in weights else NONE


def diagnose(connection) -> dict:
    """Runs I-1 to I-7 on an open (read-only) transaction."""
    indicators = [
        _teachers(connection),
        _unused_names(connection, 'I-2', 'class_groups', 'class_group_id', GROUP_NAMES, 'Grupos con los nombres de la semilla, los ids más bajos y sin uso'),
        _unused_names(connection, 'I-3', 'classrooms', 'classroom_id', CLASSROOM_NAMES, 'Aulas con los nombres de la semilla, los ids más bajos y sin uso'),
        _sessions(connection), _id_gaps(connection), _availability(connection), _unknown_start(connection)]
    pending = [item['code'] for item in indicators if item['status'] == NOT_EVALUABLE]
    recorded = [row.id for row in rows(connection, "SELECT id FROM operations WHERE kind = 'DEMO_SEED' ORDER BY id")] if has_table(connection, 'operations') else []
    return {'classification': classify(indicators), 'complete': not pending, 'not_evaluable': pending,
            'demo_seed_operations': recorded, 'indicators': indicators, 'notice': NOTICE}


def diagnosis_exit_code(result: dict) -> int:
    return EXIT_OK if result['classification'] == NONE and result['complete'] else EXIT_WARNING


# ------------------------------------------------------------------ output
def _cell(value) -> str:
    if isinstance(value, dict): return '; '.join(f'{k}: {_cell(v)}' for k, v in value.items()) or '-'
    if isinstance(value, (list, tuple)): return ', '.join(map(_cell, value)) or '-'
    if isinstance(value, bool): return 'sí' if value else 'no'
    return str(value).replace('|', '/').replace('\n', ' ')


def markdown_table(headers, body) -> list[str]:
    return ['| ' + ' | '.join(headers) + ' |', '|' + '---|' * len(headers),
            *('| ' + ' | '.join(_cell(v) for v in row) + ' |' for row in body), '']


def diagnosis_markdown(report: dict) -> str:
    result = report['diagnosis']
    lines = ['# Diagnóstico de procedencia', '', f'> {NOTICE}', '', f'- Instante de los datos: {report["snapshot_at"]}',
             f'- Revisión de Alembic: {report["revision"]}', f'- Clasificación: **{result["classification"]}**']
    if not result['complete']: lines.append(f'- Clasificación provisional: no se ha podido evaluar {", ".join(result["not_evaluable"])}.')
    if result['demo_seed_operations']: lines.append(f'- Operaciones DEMO_SEED registradas: {_cell(result["demo_seed_operations"])}')
    lines += [f'- Código de salida: {report["exit_code"]}', '']
    lines += markdown_table(('Indicio', 'Señal', 'Peso', 'Resultado', 'Recuento', f'Ids (hasta {MAX_IDS})', 'Datos'),
                            [[i['code'], i['title'], i['weight'], i['status'], i['count'], i['ids'], i['data']] for i in result['indicators']])
    return '\n'.join(lines)


def write_reports(directory: Path, stem: str, report: dict, markdown: str) -> tuple[Path, Path]:
    """Two new files with the same data; an existing file is never overwritten."""
    paths = directory / f'{stem}.json', directory / f'{stem}.md'
    contents = json.dumps(report, ensure_ascii=False, indent=2) + '\n', markdown.rstrip('\n') + '\n'
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for path, content in zip(paths, contents):
            with path.open('x', encoding='utf-8', newline='\n') as output: output.write(content)
    except OSError as error:
        raise ToolError(f'No se puede escribir el informe en {directory} ({type(error).__name__}).') from None
    return paths


def file_stamp() -> str:
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')


class Parser(argparse.ArgumentParser):
    """argparse exits with 2 on a usage error, which here means 'blocking': use 4."""
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_ERROR, f'{self.prog}: {message}\n')


def run_tool(work) -> int:
    """Every failure ends in exit code 4, without the text of unexpected errors."""
    try:
        return work()
    except ToolError as error:
        print(f'ERROR: {error}', file=sys.stderr)
    except Exception as error:
        print(f'ERROR inesperado ({describe_error(error)}). No hay resultado.', file=sys.stderr)
    return EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    parser = Parser(prog='python -m scripts.diagnose_seed_traces', description='Diagnóstico de procedencia, solo lectura, sobre una copia restaurada.')
    parser.add_argument('--database-url', help=f'copia restaurada (mejor en la variable {URL_VARIABLE}: un argumento se ve en la lista de procesos)')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args(argv)

    def work() -> int:
        url = args.database_url or os.getenv(URL_VARIABLE)
        if not url: raise ToolError(f'Falta la URL de la copia: --database-url o {URL_VARIABLE}.')
        require_rehearsal_target(url)
        with read_only_transaction(url) as connection:
            revision = [row[0] for row in rows(connection, 'SELECT version_num FROM alembic_version ORDER BY 1')] if has_table(connection, 'alembic_version') else []
            snapshot_at = connection.execute(text("SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')")).scalar()
            result = diagnose(connection)
        report = {'tool': 'diagnose_seed_traces', 'tool_version': TOOL_VERSION, 'snapshot_at': snapshot_at, 'revision': ', '.join(revision) or 'ninguna',
                  'diagnosis': result, 'exit_code': diagnosis_exit_code(result)}
        paths = write_reports(args.output_dir, f'seed-traces-{file_stamp()}', report, diagnosis_markdown(report))
        print(f'{result["classification"]}{"" if result["complete"] else " (provisional)"} - código {report["exit_code"]}\n{NOTICE}')
        for path in paths: print(path)
        return report['exit_code']

    return run_tool(work)


if __name__ == '__main__':
    sys.exit(main())

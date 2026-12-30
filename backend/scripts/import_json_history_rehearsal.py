"""Phase 1B rehearsal from a JSON export (Administración > Copia de seguridad > Exportar).

Standalone and rehearsal-only: it never uses the application's restore endpoint (which
empties tables) and never touches backup.py, the migrations or the JSON file.

    # one run per fresh, empty database (docker-compose.rehearsal.yml)
    python scripts/import_json_history_rehearsal.py run --json C:/SustituyeEnsayo/copia.json \\
        --database-url postgresql+psycopg://sustituye:sustituye@localhost:45434/sustituye_rehearsal \\
        --clock export --label "A (autoritativa)" --report C:/SustituyeEnsayo/informe-ensayo-json-A.md

    # comparison of two runs made from the same JSON
    python scripts/import_json_history_rehearsal.py compare --json ... --a-url ... --b-url ... --report ...

`run` does, refusing to start unless the target is an isolated rehearsal database:

1. Safety: PostgreSQL 16, host localhost/127.0.0.1/::1, explicit non-default port,
   database name ending in _rehearsal/_test, no production database (``substitutions``) in
   the cluster, empty database.
2. ``alembic upgrade 008_utc_timestamps`` (the schema the JSON format was produced from).
3. JSON validation against the reflected 008 schema: version, the eight tables, exact
   column sets, types, NOT NULL, lengths, finite numbers, ISO dates. Nothing is corrected.
4. Import in ONE transaction preserving every id and null, sequences moved past the
   imported ids, and a read-back comparison of every value against the JSON before COMMIT.
5. Row counts and relations (every foreign key, orphan check).
6. The existing diagnostics of app.history_rehearsal (blocking cases and warnings) and its
   snapshot of the original columns.
7. ``alembic upgrade 009_history_schema``, ``alembic upgrade 010_history_backfill`` and then
   ``alembic upgrade head`` (011 temporal guards, real clock). With
   ``--clock export`` the 010 step sees now() = the export instant: a temporary function
   ``rehearsal_clock.now()`` is put ahead of pg_catalog in that session's search_path via
   PGOPTIONS. It is removed afterwards and the script proves nothing depends on it. With
   ``--clock real`` the migration runs exactly as in production.
8. app.history_rehearsal's verification (before/after checksums, invariants, history_check)
   plus the CLI ``python -m app.history_check``, the classification against the export
   instant, opening balances against the JSON, original data against the JSON, academic
   years, and probes of the PostgreSQL guards inside a rolled-back transaction.
9. Markdown report without personal data (ids, dates and counts only) and a JSON summary.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

import sqlalchemy as sa  # noqa: E402
from sqlalchemy import MetaData, create_engine, inspect, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

MADRID = ZoneInfo('Europe/Madrid')
EXPECTED_VERSION = 1
EXPECTED_TABLES = ('class_groups', 'classrooms', 'teachers', 'timeslots', 'availability', 'assignment_statistics', 'absences', 'hallway_duties')
IMPORT_REVISION, FINAL_REVISION, SCHEMA_REVISION = '008_utc_timestamps', '010_history_backfill', '009_history_schema'
PRODUCTION_DATABASES = {'substitutions'}
LOCAL_HOSTS = ('localhost', '127.0.0.1', '::1')
CLOCK_SCHEMA = 'rehearsal_clock'
ACTIVE = {'code': '2026-2027', 'name': 'Curso 2026/27', 'starts_on': date(2026, 9, 1), 'ends_on': date(2027, 8, 31)}
# Never written to the report, whatever a query returns.
PERSONAL_COLUMNS = {'first_name', 'last_name', 'email', 'password_hash', 'task_left', 'observations', 'recipient_email', 'subject', 'error_message'}
HISTORY_TABLES = ('academic_years', 'operations', 'record_changes', 'duty_assignments', 'load_adjustments')
# Table names after 009 (hallway_duties is renamed, rows/ids unchanged).
AFTER_009 = {'hallway_duties': 'hallway_posts'}

# The format interprets naive instants as UTC: in every revision of the repository,
# exported_at is datetime.utcnow().isoformat() and absences.created_at defaults to
# datetime.utcnow (verified in git history, see docs/fase-1b-validacion.md section 5).
NAIVE_INSTANTS_ARE_UTC = True


class Abort(SystemExit):
    pass


# =============================================================================== safety
def guard_url(url: str) -> sa.engine.URL:
    parsed = make_url(url)
    name = parsed.database or ''
    problems = []
    if not parsed.get_backend_name().startswith('postgresql'): problems.append('not a PostgreSQL URL')
    if parsed.host not in LOCAL_HOSTS: problems.append(f'host {parsed.host!r} is not localhost/127.0.0.1/::1')
    if not (name.endswith('_rehearsal') or name.endswith('_test')): problems.append(f'database {name!r} does not end in _rehearsal or _test')
    if name in PRODUCTION_DATABASES or parsed.host == 'db': problems.append('production database name/host')
    if parsed.port in (None, 5432): problems.append('an explicit port other than 5432 is required (rehearsal stack publishes 45434)')
    if problems: raise Abort('Refusing to run: ' + '; '.join(problems))
    return parsed


def guard_server(engine, require_empty: bool) -> dict:
    with engine.connect() as conn:
        info = conn.execute(text("SELECT current_database(), current_setting('server_version'), current_setting('server_version_num')::int, "
                                 "current_user, (SELECT rolsuper FROM pg_roles WHERE rolname = current_user), inet_server_port(), "
                                 "current_setting('TimeZone')")).one()
        databases = [r[0] for r in conn.execute(text('SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY 1'))]
        tables = conn.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema')")).scalar()
    if not 160000 <= info[2] < 170000: raise Abort(f'PostgreSQL 16 required, server is {info[1]}')
    if PRODUCTION_DATABASES & set(databases):
        raise Abort(f'The cluster contains a production database {sorted(PRODUCTION_DATABASES & set(databases))}: this is not the rehearsal server')
    if require_empty and tables: raise Abort(f'The database must be empty and freshly created ({tables} tables found)')
    return {'database': info[0], 'server_version': info[1], 'user': info[3], 'superuser': info[4], 'port_in_container': info[5],
            'timezone': info[6], 'databases_in_cluster': databases}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# =============================================================================== JSON
def parse_instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        if not NAIVE_INSTANTS_ARE_UTC: raise Abort(f'Instant {value!r} has no offset and its zone is not established')
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def load_payload(path: Path):
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise Abort(f'Cannot read the JSON file: {error}')
    return payload, check_payload(payload)


def check_payload(payload) -> datetime:
    """Format 1 with its eight tables, or Abort. Returns the instant of the export."""
    if not isinstance(payload, dict) or set(payload) != {'version', 'exported_at', 'tables'}:
        raise Abort(f'Unexpected top-level keys: {sorted(payload) if isinstance(payload, dict) else type(payload).__name__}')
    if payload['version'] != EXPECTED_VERSION: raise Abort(f'Unsupported format version {payload["version"]!r}')
    if not isinstance(payload['exported_at'], str): raise Abort('exported_at must be a string')
    tables = payload['tables']
    if not isinstance(tables, dict): raise Abort('"tables" must be an object')
    if set(tables) != set(EXPECTED_TABLES):
        raise Abort(f'Tables differ from the expected eight: missing {sorted(set(EXPECTED_TABLES) - set(tables))}, extra {sorted(set(tables) - set(EXPECTED_TABLES))}')
    for name in EXPECTED_TABLES:
        if not isinstance(tables[name], list) or not all(isinstance(r, dict) for r in tables[name]):
            raise Abort(f'"{name}" must be a list of objects')
    try: return parse_instant(payload['exported_at'])
    except ValueError: raise Abort('exported_at is not an instant') from None


def convert(column: sa.Column, value, where: str):
    """JSON value -> Python value for the column, or Abort. Never coerces a wrong value."""
    if value is None:
        if not column.nullable: raise Abort(f'{where}: NULL in NOT NULL column')
        return None
    kind = column.type
    try:
        if isinstance(kind, sa.Boolean):
            if type(value) is not bool: raise TypeError
            return value
        if isinstance(kind, sa.Integer):
            if type(value) is not int: raise TypeError
            return value
        if isinstance(kind, sa.Float):
            if type(value) not in (int, float) or not math.isfinite(value): raise TypeError
            return float(value)
        if isinstance(kind, sa.DateTime):
            if not isinstance(value, str): raise TypeError
            return parse_instant(value)
        if isinstance(kind, sa.Date):
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value: raise ValueError
            return parsed
        if isinstance(kind, sa.Time):
            if not isinstance(value, str): raise TypeError
            return time.fromisoformat(value)
        if isinstance(kind, sa.String):
            if not isinstance(value, str): raise TypeError
            if kind.length is not None and len(value) > kind.length: raise Abort(f'{where}: longer than {kind.length} characters')
            return value
    except (TypeError, ValueError):
        raise Abort(f'{where}: value of type {type(value).__name__} is not valid for {kind}')
    raise Abort(f'{where}: unsupported column type {kind}')


def validate(tables_json: dict, metadata: MetaData) -> dict[str, list[dict]]:
    """Every row must have exactly the columns of the 008 table; returns converted rows."""
    converted = {}
    for name in EXPECTED_TABLES:
        table = metadata.tables[name]
        columns = {c.name: c for c in table.columns}
        rows = []
        for index, row in enumerate(tables_json[name]):
            if set(row) != set(columns):
                raise Abort(f'{name}[{index}]: columns differ from the 008 schema: missing {sorted(set(columns) - set(row))}, extra {sorted(set(row) - set(columns))}')
            rows.append({c: convert(columns[c], row[c], f'{name}[{index}].{c}') for c in columns})
        pk = [c.name for c in table.primary_key.columns]
        keys = [tuple(r[c] for c in pk) for r in rows]
        if len(set(keys)) != len(keys): raise Abort(f'{name}: duplicated primary key in the JSON')
        converted[name] = rows
    return converted


def comparable(value):
    if isinstance(value, datetime): return value.astimezone(timezone.utc)
    return value


def compare_with_json(conn, metadata: MetaData, rows_by_table: dict, rename: dict | None = None) -> list[tuple]:
    """(table, json rows, db rows, differing rows). Only the JSON's columns are compared."""
    out = []
    for name in EXPECTED_TABLES:
        table = metadata.tables[name]
        db_name = (rename or {}).get(name, name)
        pk = [c.name for c in table.primary_key.columns]
        columns = [c.name for c in table.columns]
        db_rows = conn.execute(text(f'SELECT {", ".join(columns)} FROM {db_name}')).mappings().all()
        db_index = {tuple(r[c] for c in pk): {c: comparable(r[c]) for c in columns} for r in db_rows}
        json_index = {tuple(r[c] for c in pk): {c: comparable(r[c]) for c in columns} for r in rows_by_table[name]}
        differing = sum(1 for k in set(db_index) | set(json_index) if db_index.get(k) != json_index.get(k))
        out.append((db_name, len(json_index), len(db_index), differing))
    return out


# =============================================================================== report helpers
class Report:
    def __init__(self):
        self.lines: list[str] = []

    def add(self, *lines: str):
        self.lines.extend(lines)

    def table(self, title, columns, rows, limit=60):
        keep = [i for i, c in enumerate(columns) if c not in PERSONAL_COLUMNS]
        columns = [columns[i] for i in keep]
        self.lines.append(f'**{title}** ({len(rows)})\n' if title else '')
        if not rows: self.lines.append('_ninguno_\n'); return
        self.lines.append('| ' + ' | '.join(map(str, columns)) + ' |')
        self.lines.append('|' + '---|' * len(columns))
        for row in list(rows)[:limit]:
            self.lines.append('| ' + ' | '.join('' if row[i] is None else str(row[i]) for i in keep) + ' |')
        if len(rows) > limit: self.lines.append(f'\n… {len(rows) - limit} más')
        self.lines.append('')

    def write(self, path: Path):
        path.write_text('\n'.join(self.lines) + '\n', encoding='utf-8')


def query(engine, sql, **params):
    with engine.connect() as conn:
        result = conn.execute(text(sql), params)
        return list(result.keys()), result.all()


def alembic(url: str, *args: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, 'DATABASE_URL': url, **(extra_env or {})}
    return subprocess.run([sys.executable, '-m', 'alembic', *args], cwd=BACKEND_DIR, env=env, capture_output=True, text=True)


def revision(engine):
    with engine.connect() as conn:
        if not inspect(conn).has_table('alembic_version'): return None
        return conn.execute(text('SELECT version_num FROM alembic_version')).scalar()


# =============================================================================== the clock override
CLOCK_DEPENDENTS = f"""
    SELECT 'pg_depend' AS source, classid::regclass::text AS catalog, objid, deptype FROM pg_depend
    WHERE (refobjid IN (SELECT p.oid FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = '{CLOCK_SCHEMA}')
           OR refobjid IN (SELECT oid FROM pg_namespace WHERE nspname = '{CLOCK_SCHEMA}'))
      AND NOT (classid = 'pg_proc'::regclass AND objid IN (SELECT p.oid FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = '{CLOCK_SCHEMA}'))"""

CLOCK_TEXT_REFERENCES = f"""
    SELECT 'function body' AS kind, p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND p.prosrc ILIKE '%{CLOCK_SCHEMA}%'
    UNION ALL SELECT 'function setting', p.oid::regprocedure::text FROM pg_proc p WHERE array_to_string(p.proconfig, ',') ILIKE '%{CLOCK_SCHEMA}%'
    UNION ALL SELECT 'column default', d.adrelid::regclass::text FROM pg_attrdef d WHERE pg_get_expr(d.adbin, d.adrelid) ILIKE '%{CLOCK_SCHEMA}%'
    UNION ALL SELECT 'constraint', c.conname FROM pg_constraint c WHERE pg_get_constraintdef(c.oid) ILIKE '%{CLOCK_SCHEMA}%'
    UNION ALL SELECT 'index', i.indexrelid::regclass::text FROM pg_index i WHERE pg_get_indexdef(i.indexrelid) ILIKE '%{CLOCK_SCHEMA}%'
    UNION ALL SELECT 'trigger', t.tgname FROM pg_trigger t WHERE NOT t.tgisinternal AND pg_get_triggerdef(t.oid) ILIKE '%{CLOCK_SCHEMA}%'
    UNION ALL SELECT 'view', v.viewname FROM pg_views v WHERE v.schemaname = 'public' AND v.definition ILIKE '%{CLOCK_SCHEMA}%'
    UNION ALL SELECT 'db/role setting', array_to_string(s.setconfig, ',') FROM pg_db_role_setting s WHERE array_to_string(s.setconfig, ',') ILIKE '%{CLOCK_SCHEMA}%'
    UNION ALL SELECT 'schema', nspname FROM pg_namespace WHERE nspname = '{CLOCK_SCHEMA}'"""


def install_clock(engine, instant: datetime):
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA {CLOCK_SCHEMA}'))
        conn.execute(text(f"CREATE FUNCTION {CLOCK_SCHEMA}.now() RETURNS timestamptz LANGUAGE sql STABLE "
                          f"AS $$ SELECT timestamptz '{instant.isoformat()}' $$"))
        conn.execute(text(f"COMMENT ON SCHEMA {CLOCK_SCHEMA} IS 'Temporary rehearsal clock for migration 010; dropped right after it'"))


def remove_clock(engine) -> list:
    """Drops the override RESTRICT (fails if anything depends on it) and returns the
    dependencies seen just before dropping."""
    with engine.begin() as conn:
        exists = conn.execute(text(f"SELECT count(*) FROM pg_namespace WHERE nspname = '{CLOCK_SCHEMA}'")).scalar()
        if not exists: return []
        dependents = conn.execute(text(CLOCK_DEPENDENTS)).all()
        conn.execute(text(f'DROP FUNCTION {CLOCK_SCHEMA}.now() RESTRICT'))
        conn.execute(text(f'DROP SCHEMA {CLOCK_SCHEMA} RESTRICT'))
    return dependents


# =============================================================================== constraint probes
# Each statement must be REJECTED by the database; all run inside one transaction that is
# rolled back, each under its own savepoint. (title, sql, expected text in the error)
PROBES = [
    ('TRUNCATE duty_assignments', 'TRUNCATE duty_assignments', 'cannot be truncated'),
    ('TRUNCATE absences', 'TRUNCATE absences CASCADE', 'cannot be truncated'),
    ('DELETE de una asignación', 'DELETE FROM duty_assignments WHERE id = (SELECT min(id) FROM duty_assignments)', 'cannot be deleted'),
    ('DELETE de una ausencia LEGACY', "DELETE FROM absences WHERE id = (SELECT min(id) FROM absences WHERE source = 'LEGACY')", 'cannot be deleted'),
    ('DELETE de un puesto de pasillo', 'DELETE FROM hallway_posts WHERE id = (SELECT min(id) FROM hallway_posts)', 'cannot be deleted'),
    ('UPDATE de un saldo de apertura', 'UPDATE load_adjustments SET amount = amount + 1 WHERE id = (SELECT min(id) FROM load_adjustments)', 'append-only'),
    ('UPDATE de la operación de migración', "UPDATE operations SET reason = 'x' WHERE kind = 'LEGACY_MIGRATION'", 'append-only'),
    ('Nueva asignación LEGACY tras la migración', """
        INSERT INTO duty_assignments (academic_year_id, activity_type, hallway_post_id, session_date, timeslot_id, teacher_id, mode, weight,
            status, opened_operation_id)
        SELECT h.academic_year_id, 'HALLWAY', h.id, h.date, h.timeslot_id, (SELECT min(id) FROM teachers), 'LEGACY', 1, 'ASSIGNED',
               (SELECT id FROM operations WHERE kind = 'LEGACY_MIGRATION')
        FROM hallway_posts h WHERE h.teacher_id IS NULL ORDER BY h.id LIMIT 1""", 'LEGACY assignments can only be created'),
    ('Segundo curso ACTIVE', "INSERT INTO academic_years (code, name, starts_on, ends_on, status, activated_at) VALUES ('2027-2028', 'x', DATE '2027-09-01', DATE '2028-08-31', 'ACTIVE', now())",
     'uq_academic_years_single_active'),
    ('Curso solapado con 2026/27', "INSERT INTO academic_years (code, name, starts_on, ends_on) VALUES ('X', 'x', DATE '2027-01-01', DATE '2027-12-31')", 'ex_academic_years_no_overlap'),
    ('Cambiar a mano el curso de una ausencia', 'UPDATE absences SET academic_year_id = NULL WHERE id = (SELECT min(id) FROM absences)', 'derived from the date'),
    ('Cambiar el origen (source) de una ausencia', "UPDATE absences SET source = 'MANUAL' WHERE id = (SELECT min(id) FROM absences)", 'provenance'),
]


def run_probes(engine) -> list[tuple]:
    results = []
    with engine.connect() as conn:
        transaction = conn.begin()
        try:
            for title, sql, expected in PROBES:
                savepoint = conn.begin_nested()
                try:
                    conn.execute(text(sql))
                    savepoint.rollback()
                    results.append((title, 'ACEPTADA (no debía)', 'FALLO'))
                except sa.exc.DBAPIError as error:
                    savepoint.rollback()
                    message = str(error.orig).splitlines()[0]
                    results.append((title, message[:110], 'OK' if expected in message else 'RECHAZADA POR OTRA CAUSA'))
        finally:
            transaction.rollback()
    return results


# =============================================================================== the run
CLASSIFICATION = """
    SELECT d.id, d.activity_type, d.status, d.completion_evidence, d.end_reason, d.closed_operation_id, d.closed_at,
           d.session_date, ts.end_time,
           ((d.session_date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= CAST(:export AS timestamptz) AS ended_at_export
    FROM duty_assignments d JOIN timeslots ts ON ts.id = d.timeslot_id ORDER BY d.id"""


def run(args) -> int:
    started = datetime.now(timezone.utc)
    guard_url(args.database_url)
    os.environ['DATABASE_URL'] = args.database_url          # app.database must never default to another database
    from app.history_rehearsal import BLOCKING, WARNINGS, Rehearsal  # noqa: E402

    json_path = Path(args.json)
    digest_before = sha256(json_path)
    engine = create_engine(args.database_url, future=True)
    server = guard_server(engine, require_empty=True)
    payload, export_instant = load_payload(json_path)
    report, result = Report(), {'label': args.label, 'clock': args.clock, 'export_instant': export_instant.isoformat(), 'ok': True,
                                'warnings': [], 'failures': []}

    def fail(message):
        result['ok'] = False; result['failures'].append(message)

    def warn(message):
        result['warnings'].append(message)

    authoritative = args.clock == 'export'
    report.add(f'# Ensayo Fase 1B desde JSON — ejecución {args.label}', '',
               f'**{"EJECUCIÓN AUTORITATIVA" if authoritative else "EJECUCIÓN DIAGNÓSTICA (no se evalúa para aprobar)"}** — '
               f'reloj de la migración 010: {"instante de exportación" if authoritative else "reloj real del servidor"}.', '',
               f'Fecha del ensayo (UTC): {started:%Y-%m-%d %H:%M:%S}', '')

    # 1 ---------------------------------------------------------------- configuration
    report.add('## 1. Configuración de PostgreSQL', '',
               f'- Servidor: PostgreSQL {server["server_version"]} (`postgres:16-alpine`, proyecto Compose `sustituye-rehearsal`, almacenamiento tmpfs)',
               f'- URL: `{make_url(args.database_url).render_as_string(hide_password=True)}`',
               f'- Base: `{server["database"]}` · usuario `{server["user"]}` (superusuario: {server["superuser"]}) · TimeZone de sesión `{server["timezone"]}`',
               f'- Bases del clúster: {", ".join(f"`{d}`" for d in server["databases_in_cluster"])} (ninguna de producción)',
               f'- Python {sys.version.split()[0]}; SQLAlchemy {sa.__version__}', '',
               '**Comprobaciones de aislamiento superadas:** host local, puerto explícito distinto de 5432, nombre `_rehearsal`/`_test`, '
               'PostgreSQL 16, sin base `substitutions` en el clúster, base vacía al empezar.', '')

    # 2 ---------------------------------------------------------------- 008
    initial = revision(engine)
    done = alembic(args.database_url, 'upgrade', IMPORT_REVISION)
    if done.returncode: raise Abort(f'alembic upgrade {IMPORT_REVISION} failed:\n{done.stderr[-2000:]}')
    at_import = revision(engine)
    if at_import != IMPORT_REVISION: raise Abort(f'Expected revision {IMPORT_REVISION} before importing, found {at_import}')
    metadata = MetaData(); metadata.reflect(engine, only=list(EXPECTED_TABLES))
    with engine.connect() as conn:
        not_empty = [(t, n) for t in EXPECTED_TABLES if (n := conn.execute(text(f'SELECT count(*) FROM {t}')).scalar())]
    if not_empty: raise Abort(f'Tables not empty at {IMPORT_REVISION}: {not_empty}')

    # 3 ---------------------------------------------------------------- validate + import
    rows = validate(payload['tables'], metadata)
    counts_json = {name: len(rows[name]) for name in EXPECTED_TABLES}
    if args.expected_counts:
        expected = dict(item.split('=') for item in args.expected_counts.split(','))
        mismatch = {k: (int(v), counts_json.get(k)) for k, v in expected.items() if counts_json.get(k) != int(v)}
        if mismatch: raise Abort(f'Row counts differ from the expected manifest: {mismatch}')
    sequences = []
    with engine.begin() as conn:                                  # single transaction: all or nothing
        for name in EXPECTED_TABLES:
            if rows[name]: conn.execute(metadata.tables[name].insert(), rows[name])
        for name in EXPECTED_TABLES:
            if 'id' not in metadata.tables[name].columns: continue
            sequence = conn.execute(text(f"SELECT pg_get_serial_sequence('{name}', 'id')")).scalar()
            if not sequence: continue
            conn.execute(text(f"SELECT setval('{sequence}', COALESCE((SELECT max(id) FROM {name}), 1), (SELECT max(id) FROM {name}) IS NOT NULL)"))
            last, called, max_id = conn.execute(text(f'SELECT last_value, is_called, (SELECT max(id) FROM {name}) FROM {sequence}')).one()
            sequences.append((name, sequence, max_id, last, called))
            if max_id is not None and not (called and last == max_id): raise Abort(f'Sequence of {name} not past the imported ids')
        readback = compare_with_json(conn, metadata, rows)
        if any(r[1] != r[2] or r[3] for r in readback): raise Abort(f'Read-back differs from the JSON, import rolled back: {readback}')
    report.add('## 2. Revisión Alembic', '', f'- Inicial: `{initial}` (base vacía)', f'- Antes de importar: `{at_import}`', '')
    report.add('## 3. Importación', '',
               f'- Archivo: `{json_path.name}` · formato v{payload["version"]} · `exported_at` = `{payload["exported_at"]}` '
               f'→ interpretado como **{export_instant.isoformat()}** (UTC; {export_instant.astimezone(MADRID):%Y-%m-%d %H:%M:%S %Z} en Madrid)',
               f'- SHA-256 del archivo: `{digest_before}`',
               '- Validación: 8 tablas exactas, columnas idénticas al esquema 008, tipos, NOT NULL, longitudes, números finitos, fechas ISO. '
               'Ningún valor se ha corregido ni completado.',
               '- Una sola transacción (INSERT con los identificadores originales, secuencias, relectura y comparación con el JSON antes del COMMIT).', '')
    report.table('Secuencias ajustadas', ['tabla', 'secuencia', 'max(id)', 'last_value', 'is_called'], sequences)

    # 4 ---------------------------------------------------------------- counts + relations
    with engine.connect() as conn:
        db_counts = {t: conn.execute(text(f'SELECT count(*) FROM {t}')).scalar() for t in EXPECTED_TABLES}
        fks = []
        for name in EXPECTED_TABLES:
            for fk in inspect(conn).get_foreign_keys(name):
                child, parent = fk['constrained_columns'][0], fk['referred_columns'][0]
                orphans = conn.execute(text(f'SELECT count(*) FROM {name} c LEFT JOIN {fk["referred_table"]} p ON p.{parent} = c.{child} '
                                            f'WHERE c.{child} IS NOT NULL AND p.{parent} IS NULL')).scalar()
                filled = conn.execute(text(f'SELECT count(*) FROM {name} WHERE {child} IS NOT NULL')).scalar()
                fks.append((f'{name}.{child} → {fk["referred_table"]}.{parent}', filled, orphans))
    report.add('## 4. Recuentos originales e importados', '')
    count_rows = [(t, counts_json[t], db_counts[t], 'igual' if counts_json[t] == db_counts[t] else 'DIFERENTE') for t in EXPECTED_TABLES]
    report.table('Filas por tabla', ['tabla', 'JSON', 'importadas', 'resultado'], count_rows)
    report.table('Comparación valor a valor con el JSON (antes del COMMIT)', ['tabla', 'filas JSON', 'filas BD', 'filas distintas'], readback)
    report.table('Relaciones (claves foráneas)', ['relación', 'filas con valor', 'huérfanas'], fks)
    if any(r[3] != 'igual' for r in count_rows) or any(f[2] for f in fks): fail('recuentos o relaciones tras la importación')

    # 5 ---------------------------------------------------------------- diagnostics before migrating
    rehearsal = Rehearsal(args.database_url)
    report.add('## 5. Diagnóstico previo (app.history_rehearsal)', '')
    blocking = False
    for title, sql in BLOCKING.items():
        columns, found = query(engine, sql.format(hallway='hallway_duties'))
        blocking |= bool(found)
        report.table(f'Bloqueante — {title}', columns, found, limit=20)
    for title, sql in WARNINGS.items():
        columns, found = query(engine, sql.format(hallway='hallway_duties'))
        report.table(f'Aviso — {title}', columns, found, limit=20)
        if found: warn(f'{title}: {len(found)}')
    preview_cols, preview = query(engine, """
        SELECT kind, count(*) FILTER (WHERE holder IS NOT NULL) AS con_titular, count(*) FILTER (WHERE holder IS NULL) AS sin_titular,
               count(*) FILTER (WHERE holder IS NOT NULL AND ended_export) AS terminadas_en_exportacion,
               count(*) FILTER (WHERE holder IS NOT NULL AND NOT ended_export) AS futuras_en_exportacion,
               count(*) FILTER (WHERE holder IS NOT NULL AND ended_now) AS terminadas_hoy, min(date) AS primera, max(date) AS ultima
        FROM (SELECT 'absences' AS kind, a.date, a.substitute_teacher_id AS holder,
                     ((a.date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= CAST(:export AS timestamptz) AS ended_export,
                     ((a.date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= now() AS ended_now
              FROM absences a JOIN timeslots ts ON ts.id = a.timeslot_id
              UNION ALL SELECT 'hallway_duties', h.date, h.teacher_id,
                     ((h.date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= CAST(:export AS timestamptz),
                     ((h.date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= now()
              FROM hallway_duties h JOIN timeslots ts ON ts.id = h.timeslot_id) x GROUP BY kind ORDER BY kind""", export=export_instant)
    report.table('Situación de cada necesidad respecto al instante de exportación y a hoy', preview_cols, preview)
    before = rehearsal.checksums()

    # 6 ---------------------------------------------------------------- migrations
    report.add('## 6. Migraciones 009 y 010', '')
    migrated = False
    if blocking:
        fail('bloqueantes previos: no se migra')
        report.add('**No se migra: hay bloqueantes.** No se ha corregido ningún dato.', '')
    else:
        step = alembic(args.database_url, 'upgrade', SCHEMA_REVISION)
        if step.returncode:
            fail('009 falló'); report.add('**009 falló**', '```', *step.stderr.splitlines()[-8:], '```', '')
        else:
            report.add(f'- 009: aplicada (revisión `{revision(engine)}`), reloj real.')
            extra_env = {}
            if authoritative:
                install_clock(engine, export_instant)
                extra_env = {'PGOPTIONS': f'-c search_path={CLOCK_SCHEMA},pg_catalog,public'}
            try:
                # Only 010 runs under the clock override; later revisions (011, temporal
                # guards) run afterwards with the real clock and a normal search_path.
                step = alembic(args.database_url, 'upgrade', FINAL_REVISION, extra_env=extra_env)
            finally:
                dependents = remove_clock(engine) if authoritative else []
            if not step.returncode:
                later = alembic(args.database_url, 'upgrade', 'head')
                if later.returncode:
                    fail('revisiones posteriores a 010 fallaron')
                    report.add('- **Revisiones posteriores a 010 (011) fallaron**', '```', *later.stderr.splitlines()[-8:], '```')
            if step.returncode:
                fail('010 abortó')
                report.add('- **010 abortó**; la transacción se deshizo.', '```', *[l for l in step.stderr.splitlines() if 'abort' in l or 'Error' in l][-5:], '```')
                report.add(f'- Copia intacta tras el aborto: {"sí" if rehearsal.checksums() == before else "NO"}', '')
            else:
                migrated = True
                report.add(f'- 010: aplicada con el reloj del ensayo; después, sin anulación, las revisiones posteriores (revisión final `{revision(engine)}`).', '')
            # proof about the override
            with engine.connect() as conn:
                leftovers = conn.execute(text(CLOCK_TEXT_REFERENCES)).all()
                real_now = conn.execute(text('SELECT now(), current_setting(\'search_path\')')).one()
                op_time = conn.execute(text("SELECT occurred_at FROM operations WHERE kind = 'LEGACY_MIGRATION'")).scalar() if migrated else None
            report.add('### Reloj de la migración 010', '')
            if authoritative:
                report.add(f'- Anulación temporal: `{CLOCK_SCHEMA}.now()` → `{export_instant.isoformat()}`, delante de `pg_catalog` solo en la sesión de '
                           'Alembic de 010 (variable `PGOPTIONS`; no se cambia ninguna configuración de base de datos ni de rol).',
                           f'- Objetos que dependían de la anulación antes de eliminarla: **{len(dependents)}**',
                           f'- `operations.occurred_at` de LEGACY_MIGRATION: `{op_time}` '
                           f'({"= instante de exportación: la anulación estuvo activa" if op_time == export_instant else "DISTINTO del instante de exportación"})')
                if dependents or (migrated and op_time != export_instant): fail('anulación del reloj')
            else:
                report.add(f'- Sin anulación: `now()` real. `operations.occurred_at` = `{op_time}`.')
                if migrated and abs((op_time - datetime.now(timezone.utc)).total_seconds()) > 3600: fail('reloj real no usado')
            report.add(f'- Referencias a `{CLOCK_SCHEMA}` que quedan en la base (esquema, funciones, defaults, restricciones, índices, triggers, vistas, ajustes): **{len(leftovers)}**',
                       f'- Sesión nueva tras la migración: `now()` = `{real_now[0]:%Y-%m-%d %H:%M:%S%z}`, `search_path` = `{real_now[1]}`', '')
            if leftovers: fail('restos de la anulación del reloj')

    if migrated:
        verify_after(engine, args, rehearsal, before, rows, metadata, export_instant, report, result, fail, warn)

    # 13 --------------------------------------------------------------- conclusion
    digest_after = sha256(json_path)
    if digest_after != digest_before: fail('el archivo JSON ha cambiado durante el ensayo')
    report.add('## 12. Advertencias y limitaciones', '',
               f'- Archivo JSON sin cambios: SHA-256 antes y después {"idénticos" if digest_after == digest_before else "DISTINTOS"}.',
               '- La exportación JSON no contiene `email_logs` (no interviene en 009/010) ni las columnas que no existían en 008.',
               '- El JSON es la única fuente: no hay manifiesto del servidor ni volcado `pg_dump` con el que contrastarlo.',
               '- La zona de `exported_at` (sin desfase) se ha establecido por el código: `datetime.utcnow()` en todas las revisiones del repositorio; '
               'depende de que el reloj del servidor estuviera en hora.',
               '- Python local ' + sys.version.split()[0] + ' (la imagen de producción usa 3.13); mismas versiones fijadas de SQLAlchemy, psycopg y Alembic. '
               'Las migraciones son SQL ejecutado por PostgreSQL 16.',
               '- Usuario de ensayo superusuario del contenedor desechable (los roles separados de la sección 3 de la guía no están aplicados).',
               *(f'- Aviso de datos: {w}' for w in result['warnings']), '')
    if authoritative:
        verdict = 'BLOQUEADO' if not result['ok'] else ('APROBADO CON ADVERTENCIAS' if result['warnings'] else 'APROBADO')
    else:
        verdict = 'DIAGNÓSTICO (no evaluable)'
    result['verdict'] = verdict
    report.add('## 13. Conclusión', '', f'**{verdict}**', '')
    if result['failures']: report.add('Fallos:', *(f'- {f}' for f in result['failures']), '')
    report.write(Path(args.report))
    Path(args.report).with_suffix('.json').write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str), encoding='utf-8')
    print(f'{args.label}: {verdict} — report {args.report}')
    return 0 if result['ok'] else 1


def verify_after(engine, args, rehearsal, before, rows, metadata, export_instant, report, result, fail, warn):
    authoritative = args.clock == 'export'
    # 7 history tables
    with engine.connect() as conn:
        history = [(t, conn.execute(text(f'SELECT count(*) FROM {t}')).scalar()) for t in HISTORY_TABLES]
    report.add('## 7. Registros creados en las tablas históricas', '')
    report.table('Filas', ['tabla', 'filas'], history)
    result['history_counts'] = dict(history)
    report.table('Asignaciones por curso, tipo, estado y evidencia', *query(engine, """
        SELECT y.code, d.activity_type, d.mode, d.status, d.completion_evidence, d.end_reason, count(*), sum(d.weight) AS suma_pesos
        FROM duty_assignments d JOIN academic_years y ON y.id = d.academic_year_id GROUP BY 1,2,3,4,5,6 ORDER BY 1,2,4"""))
    report.table('Cursos', *query(engine, 'SELECT code, name, starts_on, ends_on, status, is_legacy, activated_at, closed_at FROM academic_years ORDER BY starts_on'))

    # 8 invariants: existing mechanisms
    rehearsal.lines = []
    rehearsal.ok = True
    rehearsal.verify(before)
    report.add('## 8. Invariantes de la Fase 1B', '', '### 8.1 app.history_rehearsal (comparación antes/después, invariantes, history_check)', '')
    report.add(*[line.replace('## ', '#### ') for line in rehearsal.lines])
    if not rehearsal.ok: fail('invariantes de app.history_rehearsal')
    cli = subprocess.run([sys.executable, '-m', 'app.history_check'], cwd=BACKEND_DIR, env={**os.environ, 'DATABASE_URL': args.database_url},
                         capture_output=True, text=True)
    report.add('### 8.2 `python -m app.history_check` (CLI, transacción de solo lectura)', '', f'Código de salida: **{cli.returncode}**', '',
               '```', *cli.stdout.strip().splitlines()[:40], '```', '')
    if cli.returncode: fail('history_check')

    # 8.3 extra invariants of this rehearsal
    checks = []
    with engine.connect() as conn:
        years = conn.execute(text('SELECT code, name, starts_on, ends_on, status, is_legacy FROM academic_years')).all()
        checks.append(('Único curso: 2026-2027 «Curso 2026/27» 2026-09-01..2027-08-31 ACTIVE, sin curso LEGACY',
                       years == [(ACTIVE['code'], ACTIVE['name'], ACTIVE['starts_on'], ACTIVE['ends_on'], 'ACTIVE', False)]))
        balances = conn.execute(text("SELECT teacher_id, timeslot_id, amount, kind, activity_type, academic_year_id = (SELECT id FROM academic_years WHERE code = '2026-2027') "
                                     'FROM load_adjustments')).all()
        expected_balances = {(r['teacher_id'], r['timeslot_id']): r['assignment_count'] for r in rows['assignment_statistics']}
        got_balances = {(b[0], b[1]): b[2] for b in balances}
        checks.append(('Saldos de apertura = assignment_statistics del JSON, fila a fila y valor exacto',
                       got_balances == expected_balances and len(balances) == len(expected_balances)
                       and all(b[3] == 'LEGACY_OPENING_BALANCE' and b[4] == 'SUBSTITUTION' and b[5] for b in balances)))
        checks.append((f'Suma de saldos = {sum(expected_balances.values())} (JSON)', sum(got_balances.values()) == sum(expected_balances.values())))
        post = compare_with_json(conn, metadata, rows, rename=AFTER_009)
        checks.append(('Datos originales tras la migración = JSON (todas las columnas del formato, todas las filas)', all(p[1] == p[2] and not p[3] for p in post)))
        holders = (sum(1 for r in rows['absences'] if r['substitute_teacher_id'] is not None)
                   + sum(1 for r in rows['hallway_duties'] if r['teacher_id'] is not None))
        assignments = conn.execute(text('SELECT count(*) FROM duty_assignments')).scalar()
        checks.append((f'Una asignación por titular conocido en el JSON ({holders}), ninguna más', assignments == holders))
        checks.append(('Ninguna asignación con fecha de asignación, disponibilidad o evidencia distinta de LEGACY_RECORD inventada', not conn.execute(text(
            "SELECT 1 FROM duty_assignments WHERE assigned_at IS NOT NULL OR availability_type IS NOT NULL OR closed_at IS NOT NULL "
            "OR (completion_evidence IS NOT NULL AND completion_evidence <> 'LEGACY_RECORD') OR mode <> 'LEGACY'")).first()))
        checks.append(('Sin registros de record_changes (no se inventan cambios)', conn.execute(text('SELECT count(*) FROM record_changes')).scalar() == 0))
        checks.append(('Una sola operación (LEGACY_MIGRATION)', conn.execute(text("SELECT array_agg(kind) FROM operations")).scalar() == ['LEGACY_MIGRATION']))
    report.add('### 8.3 Invariantes adicionales de este ensayo (contra el JSON original)', '')
    report.table('', ['comprobación', 'resultado'], [(c, 'OK' if ok else 'FALLO') for c, ok in checks])
    report.table('Datos originales tras la migración frente al JSON', ['tabla', 'filas JSON', 'filas BD', 'filas distintas'], post)
    for c, ok in checks:
        if not ok: fail(c)

    # 9 constraints
    report.add('## 9. Restricciones de PostgreSQL', '')
    report.table('Restricciones no validadas', *query(engine, "SELECT conrelid::regclass, conname FROM pg_constraint WHERE NOT convalidated AND connamespace = 'public'::regnamespace"))
    report.table('Triggers de usuario desactivados', *query(engine, "SELECT tgrelid::regclass, tgname FROM pg_trigger WHERE NOT tgisinternal AND tgenabled = 'D'"))
    with engine.connect() as conn:
        invalid = conn.execute(text("SELECT count(*) FROM pg_constraint WHERE NOT convalidated AND connamespace = 'public'::regnamespace")).scalar()
        disabled = conn.execute(text("SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND tgenabled = 'D'")).scalar()
    probes = run_probes(engine)
    report.table('Sondas (cada una debe ser rechazada; todo dentro de una transacción deshecha)', ['intento', 'respuesta de PostgreSQL', 'resultado'], probes)
    if invalid or disabled or any(p[2] != 'OK' for p in probes): fail('restricciones PostgreSQL')

    # 10 classification
    _, classified = query(engine, CLASSIFICATION, export=export_instant)
    future = [r for r in classified if not r.ended_at_export]
    ended = [r for r in classified if r.ended_at_export]
    wrong_future = [r for r in future if r.status != 'ASSIGNED' or r.completion_evidence or r.end_reason or r.closed_operation_id]
    wrong_ended = [r for r in ended if r.status != 'COMPLETED' or r.completion_evidence != 'LEGACY_RECORD' or r.end_reason != 'LEGACY_SESSION_ENDED' or r.closed_at]
    result['classification'] = {str(r.id): [r.activity_type, r.status, r.completion_evidence] for r in classified}
    result['future_at_export'] = len(future); result['ended_at_export'] = len(ended)
    result['future_misclassified'] = len(wrong_future); result['ended_misclassified'] = len(wrong_ended)
    report.add('## 10. Asignaciones futuras en la fecha de exportación', '',
               f'Criterio: una asignación es *terminada en la exportación* si `fecha + hora de fin` (Europe/Madrid) ≤ {export_instant.isoformat()}. '
               'Solo para esas existe un registro de la sesión ya pasada; para las demás la copia no informa de lo ocurrido después y la incertidumbre '
               'debe conservarse (ASSIGNED, sin evidencia).', '')
    summary = {}
    for r in classified:
        key = (r.activity_type, 'terminada' if r.ended_at_export else 'futura', r.status, r.completion_evidence)
        summary[key] = summary.get(key, 0) + 1
    report.table('Clasificación', ['tipo', 'en la exportación', 'estado', 'evidencia', 'asignaciones'], [(*k, v) for k, v in sorted(summary.items(), key=str)])
    report.table('Futuras en la exportación por fecha', ['fecha', 'tipo', 'estado', 'asignaciones'],
                 [(d, t, s, sum(1 for r in future if (r.session_date, r.activity_type, r.status) == (d, t, s)))
                  for d, t, s in sorted({(r.session_date, r.activity_type, r.status) for r in future})])
    report.add(f'- Futuras en la exportación clasificadas como realizadas (COMPLETED/evidencia): **{len(wrong_future)}** de {len(future)}',
               f'- Terminadas en la exportación no clasificadas como COMPLETED/LEGACY_RECORD: **{len(wrong_ended)}** de {len(ended)}', '')
    if wrong_future or wrong_ended:
        fail(f'clasificación respecto a la exportación: {len(wrong_future)} futuras como realizadas, {len(wrong_ended)} terminadas sin cerrar')

    # 11 legacy
    report.add('## 11. Datos LEGACY y anomalías', '',
               '- No hay registros anteriores al 2026-09-01: 010 no crea curso LEGACY (comprobado en 8.3) ni se ha inventado un rango de fechas.',
               '- Todas las ausencias y puestos quedan `source = LEGACY`, `status = ACTIVE`, curso 2026-2027; `created_operation_id`/`generated_at` NULL (autor y momento desconocidos).',
               '- Sustituciones LEGACY con `weight` NULL: su carga está en los saldos de apertura (no se cuenta dos veces). Pasillos con el peso heredado (1.0).',
               '- La disponibilidad pasa al curso activo con `valid_from`/`valid_to` NULL (inicio desconocido).', '')
    report.table('Procedencia tras la migración', *query(engine, """
        SELECT 'absences' AS tabla, source, status, count(*), count(created_operation_id) AS con_autor FROM absences GROUP BY 1,2,3
        UNION ALL SELECT 'hallway_posts', source, status, count(*), count(generated_operation_id) FROM hallway_posts GROUP BY 1,2,3
        UNION ALL SELECT 'availability', 'valid_from=' || coalesce(valid_from::text, 'NULL'), 'valid_to=' || coalesce(valid_to::text, 'NULL'), count(*), NULL
        FROM availability GROUP BY 1,2,3 ORDER BY 1"""))
    report.table('Anomalía: fechas en fin de semana', *query(engine, """
        SELECT 'absence' AS tipo, x.id, x.date, to_char(x.date, 'FMDay') AS dia_real, ts.weekday AS dia_sesion FROM absences x JOIN timeslots ts ON ts.id = x.timeslot_id
        WHERE extract(isodow FROM x.date) > 5
        UNION ALL SELECT 'hallway_post', x.id, x.date, to_char(x.date, 'FMDay'), ts.weekday FROM hallway_posts x JOIN timeslots ts ON ts.id = x.timeslot_id
        WHERE extract(isodow FROM x.date) > 5 ORDER BY 3, 2"""))


# =============================================================================== comparison
def compare(args) -> int:
    for url in (args.a_url, args.b_url): guard_url(url)
    engines = {k: create_engine(u, future=True) for k, u in (('A', args.a_url), ('B', args.b_url))}
    for engine in engines.values(): guard_server(engine, require_empty=False)
    _, export_instant = load_payload(Path(args.json))
    need = """SELECT d.activity_type, coalesce(d.absence_id, d.hallway_post_id) AS need, d.teacher_id, d.status, d.completion_evidence, d.end_reason,
                     d.session_date, ((d.session_date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= CAST(:export AS timestamptz) AS ended_at_export
              FROM duty_assignments d JOIN timeslots ts ON ts.id = d.timeslot_id"""
    data = {k: {(r.activity_type, r.need): r for r in query(e, need, export=export_instant)[1]} for k, e in engines.items()}
    same_keys = set(data['A']) == set(data['B'])
    changed = [(k, data['A'][k], data['B'][k]) for k in sorted(set(data['A']) & set(data['B']), key=str)
               if (data['A'][k].status, data['A'][k].completion_evidence, data['A'][k].end_reason) != (data['B'][k].status, data['B'][k].completion_evidence, data['B'][k].end_reason)]
    same_teacher = all(data['A'][k].teacher_id == data['B'][k].teacher_id for k in set(data['A']) & set(data['B']))
    other = {}
    for title, sql in (('load_adjustments', 'SELECT teacher_id, timeslot_id, amount, kind FROM load_adjustments ORDER BY 1, 2'),
                       ('academic_years', 'SELECT code, name, starts_on, ends_on, status, is_legacy FROM academic_years ORDER BY 1'),
                       ('absences', 'SELECT id, date, timeslot_id, absent_teacher_id, substitute_teacher_id, source, status, academic_year_id FROM absences ORDER BY id'),
                       ('hallway_posts', 'SELECT id, date, timeslot_id, post, teacher_id, weight, source, status FROM hallway_posts ORDER BY id')):
        other[title] = query(engines['A'], sql)[1] == query(engines['B'], sql)[1]
    report = Report()
    report.add('# Comparación de ejecuciones A (autoritativa) y B (diagnóstica)', '',
               f'Mismo JSON, mismas migraciones; solo cambia el reloj de 010. Instante de exportación: {export_instant.isoformat()}.', '')
    report.table('Datos idénticos en ambas ejecuciones', ['dato', 'idéntico'], [('conjunto de asignaciones (necesidades)', same_keys), ('titular de cada asignación', same_teacher),
                                                                               *other.items()])
    groups = {}
    for _, a, b in changed:
        key = (a.activity_type, 'terminada' if a.ended_at_export else 'futura', f'{a.status}/{a.completion_evidence}', f'{b.status}/{b.completion_evidence}')
        groups[key] = groups.get(key, 0) + 1
    report.table('Asignaciones que cambian de clasificación (A → B)', ['tipo', 'en la exportación', 'A', 'B', 'asignaciones'], [(*k, v) for k, v in sorted(groups.items())])
    report.table('Por fecha', ['fecha', 'tipo', 'asignaciones'],
                 [(d, t, sum(1 for _, a, _b in changed if (a.session_date, a.activity_type) == (d, t))) for d, t in sorted({(a.session_date, a.activity_type) for _, a, _b in changed})])
    total = len(data['A'])
    report.add(f'**{len(changed)} de {total} asignaciones cambian de clasificación**; todas las que cambian eran futuras en la exportación: '
               f'{all(not a.ended_at_export for _, a, _b in changed)}.', '')
    report.write(Path(args.report))
    print(f'{len(changed)} of {total} assignments change classification — report {args.report}')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    r = sub.add_parser('run')
    r.add_argument('--json', required=True)
    r.add_argument('--database-url', required=True)
    r.add_argument('--clock', choices=('export', 'real'), required=True,
                   help='export: 010 sees now() = exported_at (authoritative); real: actual clock (diagnostic)')
    r.add_argument('--label', required=True)
    r.add_argument('--report', required=True)
    r.add_argument('--expected-counts', help='e.g. class_groups=54,classrooms=53,... (abort if the JSON differs)')
    c = sub.add_parser('compare')
    c.add_argument('--json', required=True)
    c.add_argument('--a-url', required=True)
    c.add_argument('--b-url', required=True)
    c.add_argument('--report', required=True)
    args = parser.parse_args()
    return run(args) if args.command == 'run' else compare(args)


if __name__ == '__main__':
    sys.exit(main())

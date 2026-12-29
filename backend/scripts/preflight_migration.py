"""Preflight of the history migrations (design v3.1, 9.5; step b09). Read-only.

29 codes in four phases. Each run evaluates ONE phase; the codes of the other phases are
reported as not evaluated, never as correct:

* PRE   the restored copy before migrating (revision 007 or 008), with its owner's URL.
* POST  the same copy after roles, ownership transfer, ``upgrade head`` and grants. Run
        before ``upgrade head`` it still answers E-02, E-03 and E-14 (E-01 blocks the rest).
* HOST  the configuration of THIS process and the pending sync answers. No database.
* PROD  production in the deployment window. Only with ``--allow-production``.

    cd backend
    PREFLIGHT_DATABASE_URL=postgresql+psycopg://...@127.0.0.1:55433/sustituye_rehearsal \\
        python -m scripts.preflight_migration --phase PRE --output-dir C:/SustituyeEnsayo/informes

It always works in a REPEATABLE READ READ ONLY transaction, never writes to the database and
never repairs. ``preflight-<phase>-<date>.json`` and ``.md`` hold internal ids, dates and
counts: no names, no e-mail addresses, no credentials.

Exit codes: 0 deployable; 1 warnings (W) or known LEGACY anomalies (L), signature needed;
2 blocking (E); 3 manual intervention (M); 4 execution error. Priority: 4, 2, 3, 1, 0.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path: sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from app.core.startup_checks import (EXPECTED_ALEMBIC_REVISION, KNOWN_JWT_SECRETS, MIN_JWT_SECRET_LENGTH,  # noqa: E402
                                     collect_problems)
from app.auth import MIN_SYNC_API_TOKEN_LENGTH  # noqa: E402
from app.core.temporal import assignment_queries, temporal_queries  # noqa: E402
from app.history_rehearsal import (ACCEPTED_START_REVISIONS, BLOCKING, SQL_AFTER_ACTIVE_YEAR, SQL_DOUBLE_COMMITMENT,  # noqa: E402
                                   SQL_DUPLICATED_ABSENCES, SQL_SELF_SUBSTITUTION, WARNINGS)
from scripts.diagnose_seed_traces import (DETECTED as INDICATOR_DETECTED, EXIT_BLOCKING, EXIT_ERROR, EXIT_MANUAL, EXIT_OK,  # noqa: E402
                                          EXIT_WARNING, MAX_IDS, NOTICE, Parser, ToolError, _cell, describe_error, diagnose,
                                          diagnosis_exit_code, file_stamp, has_table, make_engine, markdown_table,
                                          read_only_transaction, require_rehearsal_target, rows, run_tool, write_reports)

TOOL_VERSION = '1.1'
PRE, POST, HOST, PROD = PHASES = ('PRE', 'POST', 'HOST', 'PROD')
URL_VARIABLE, APP_URL_VARIABLE = 'PREFLIGHT_DATABASE_URL', 'PREFLIGHT_APP_DATABASE_URL'
MIGRATOR, APPLICATION = 'sustituye_migrator', 'sustituye_app'

CLEAR, DETECTED, OUT_OF_PHASE, NOT_EVALUABLE, ERROR = 'CORRECTO', 'DETECTADO', 'NO_EVALUADO', 'NO_EVALUABLE', 'ERROR'
SEVERITY = {'E': ('Bloqueante', EXIT_BLOCKING), 'M': ('Intervención manual', EXIT_MANUAL),
            'W': ('Advertencia', EXIT_WARNING), 'L': ('LEGACY conocida', EXIT_WARNING)}
LOWER = 'posible corrección manual; revisar'

# Values published in this repository (docker-compose.yml, .env.example, sync/README.md).
# O-2: nobody types these two; the API refuses a SYNC_API_TOKEN under this length (app/auth.py).
SERVICE_TOKENS, MIN_TOKEN_LENGTH = ('SYNC_TRIGGER_TOKEN', 'SYNC_API_TOKEN'), MIN_SYNC_API_TOKEN_LENGTH
PUBLIC_VALUES = {
    'SYNC_TRIGGER_TOKEN': frozenset({'change-this-token-in-production', 'replace-with-a-long-random-secret', 'un-secreto-largo-y-aleatorio'}),
    'SYNC_API_TOKEN': frozenset({'replace-with-a-long-random-secret'}),  # Phase 1C.3 (D-17)
    'ADMIN_PASSWORD': frozenset({'admin123'}),
}

# Known LEGACY anomalies: condition and count per category and date, without ids
# (preflight-codigos.md, section 5; reports of 2026-12-07 on the copy of 2026-09-23).
_KNOWN = {
    'L-01 absence WEEKEND 2026-09-12': 1, 'L-01 hallway_post WEEKEND 2026-09-12': 3,
    'L-01 absence WEEKDAY_MISMATCH 2026-09-15': 5, 'L-01 hallway_post WEEKDAY_MISMATCH 2026-09-15': 15,
    'L-01 absence WEEKDAY_MISMATCH 2026-09-16': 3, 'L-01 hallway_post WEEKDAY_MISMATCH 2026-09-16': 12,
    'L-01 absence WEEKDAY_MISMATCH 2026-09-17': 1, 'L-01 hallway_post WEEKDAY_MISMATCH 2026-09-17': 3,
    'L-01 hallway_post WEEKDAY_MISMATCH 2026-09-24': 6, 'L-01 hallway_post WEEKDAY_MISMATCH 2026-09-25': 3,
    'L-02 DOUBLE_ACTIVITY 2026-09-15': 3, 'L-02 DOUBLE_ACTIVITY 2026-09-16': 1, 'L-02 DOUBLE_ACTIVITY 2026-09-25': 1,
    'L-03 ABSENT_AND_WORKING 2026-09-16': 1,
    'L-03 DUPLICATED_ABSENCES grupos 2026-09-17': 1, 'L-03 DUPLICATED_ABSENCES ausencias 2026-09-17': 2,
}
# 'vacia' is for a database that never held LEGACY anomalies: any anomaly is then new.
BASELINES = {
    'centro-2026-09-23': {'anomalies': _KNOWN, 'balances': {'pares_exceso': 13, 'exceso': 13, 'exceso_maximo': 1, 'pares_defecto': 0}},
    'vacia': {'anomalies': {}, 'balances': {'pares_exceso': 0, 'exceso': 0, 'exceso_maximo': 0, 'pares_defecto': 0}},
}
DEFAULT_BASELINE = 'centro-2026-09-23'


@dataclass
class Finding:
    """``found`` decides the code; ``ids`` are internal identifiers; ``data`` explains it."""
    found: bool
    ids: list = field(default_factory=list)
    data: dict = field(default_factory=dict)
    count: int | None = None


@dataclass
class Context:
    phase: str
    connection: object = None
    hallway: str = 'hallway_duties'
    baseline: str = DEFAULT_BASELINE
    app_url: str | None = None
    main_url: str | None = None
    operator_pids: tuple = ()
    environ: dict = field(default_factory=dict)
    pending_responses: Path | None = None
    diagnosis: dict | None = None
    _anomalies: dict | None = None
    _balances: list | None = None

    def rows(self, sql: str, **params):
        return rows(self.connection, sql.format(hallway=self.hallway), **params)

    def queries(self) -> dict:
        return temporal_queries(hallway=self.hallway, history=self.phase == POST)

    def anomalies(self) -> dict:
        """category and date -> ids of the records (L-01, L-02, L-03). Read once."""
        if self._anomalies is None:
            found: dict = {}
            for row in rows(self.connection, f"SELECT * FROM ({self.queries()['sessions']}) t ORDER BY date, kind, id"):
                found.setdefault(f'L-01 {row.kind} {row.problem} {row.date}', []).append(f'{row.kind} {row.id}')
            for row in rows(self.connection, f"SELECT * FROM ({self.queries()['overlaps']}) t ORDER BY date, teacher_id, first, second"):
                code = 'L-02' if row.conflict == 'DOUBLE_ACTIVITY' else 'L-03'
                found.setdefault(f'{code} {row.conflict} {row.date}', []).append(f'teacher {row.teacher_id}: {row.first} + {row.second}')
            for row in self.rows(SQL_DUPLICATED_ABSENCES):
                ids = row.absences.split(', ')
                found.setdefault(f'L-03 DUPLICATED_ABSENCES grupos {row.date}', []).append(f'teacher {row.absent_teacher_id}: absences {row.absences}')
                found.setdefault(f'L-03 DUPLICATED_ABSENCES ausencias {row.date}', []).extend(f'absence {i}' for i in ids)
            self._anomalies = found
        return self._anomalies

    def balances(self) -> list:
        if self._balances is None: self._balances = self.rows(SQL_BALANCES)
        return self._balances


def ids_finding(ids, **data) -> Finding:
    ids = list(ids)
    return Finding(bool(ids), ids, data)


# ------------------------------------------------------------------ pure logic
def revision_accepted(phase: str, versions: list[str]) -> bool:
    expected = ACCEPTED_START_REVISIONS if phase == PRE else (EXPECTED_ALEMBIC_REVISION,)
    return len(versions) == 1 and versions[0] in expected


def extension_problems(major: int, available: bool, installed: bool, trusted: bool, can_create: bool | None) -> list[str]:
    """E-02. ``can_create`` is None when the migrations role does not exist yet (PRE)."""
    problems = []
    if major != 16: problems.append(f'PostgreSQL {major} en lugar de 16')
    if not available: problems.append('btree_gist no está disponible en el servidor')
    elif not installed:
        if not trusted: problems.append('btree_gist no es una extensión de confianza: solo la puede crear un superusuario')
        elif can_create is False: problems.append(f'{MIGRATOR} no puede crear btree_gist (falta CREATE en la base)')
    return problems


def compare_with_baseline(observed: dict[str, int], known: dict[str, int]) -> tuple[dict, dict]:
    """(above, below): the combinations that exceed the baseline or are not in it, and those
    with fewer cases. Values are [observed, baseline]."""
    above, below = {}, {}
    for key in sorted(observed.keys() | known.keys()):
        pair = [observed.get(key, 0), known.get(key, 0)]
        if pair[0] > pair[1]: above[key] = pair
        elif pair[0] < pair[1]: below[key] = pair
    return above, below


def balance_figures(deviations) -> dict:
    """The four figures of L-04 from (deviation, live substitutions) pairs. Excluded on purpose:
    totals that grow with normal use."""
    over = [d for d, _ in deviations if d > 0 and math.isfinite(d)]
    return {'pares_exceso': len(over), 'exceso': round(sum(over), 6), 'exceso_maximo': max(over, default=0),
            'pares_defecto': sum(1 for d, _ in deviations if d < 0)}


def balance_mismatch(figures: dict, expected: dict, finite: bool = True) -> list[str]:
    problems = [f'{key}: {figures[key]:g} (línea base {expected[key]:g})' + (f'; {LOWER}' if figures[key] < expected[key] else '')
                for key in expected if figures[key] != expected[key]]
    return problems if finite else problems + ['hay saldos no finitos (NaN o infinito)']


def secret_states(environ) -> dict[str, str]:
    """E-15: variable -> what is wrong with it, or 'propio'. NEVER the value."""
    states = {}
    secret = (environ.get('JWT_SECRET') or '').strip()  # same rule as startup_checks, check 7
    states['JWT_SECRET'] = ('ausente' if not secret else 'por defecto' if secret.lower() in KNOWN_JWT_SECRETS
                            else f'menos de {MIN_JWT_SECRET_LENGTH} caracteres' if len(secret) < MIN_JWT_SECRET_LENGTH else 'propio')
    for name, public in PUBLIC_VALUES.items():
        value = (environ.get(name) or '').strip()
        # docker-compose.yml applies the default value to a missing or empty variable.
        states[name] = ('ausente (Compose aplica el valor por defecto)' if not value else 'por defecto' if value.lower() in public
                        else f'menos de {MIN_TOKEN_LENGTH} caracteres' if name in SERVICE_TOKENS and len(value) < MIN_TOKEN_LENGTH else 'propio')
    return states


def foreign_connections(sessions, operator_pids=()) -> list[str]:
    """E-13: every other connection, except the operator's, identified by its pid."""
    return [f'pid {pid} ({role or "sin rol: proceso interno, por ejemplo autovacuum; repetir"})' for pid, role in sessions if pid not in operator_pids]


def exit_code(checks: list[dict]) -> int:
    """4, 2, 3, 1, 0. A code of this phase without an answer never counts as correct."""
    codes = {SEVERITY[check['code'][0]][1] for check in checks if check['status'] == DETECTED}
    if any(check['status'] == ERROR for check in checks): return EXIT_ERROR
    for code in (EXIT_BLOCKING, EXIT_MANUAL):
        if code in codes: return code
    if any(check['status'] == NOT_EVALUABLE for check in checks): return EXIT_ERROR
    return EXIT_WARNING if EXIT_WARNING in codes else EXIT_OK


# ------------------------------------------------------------------ queries of this tool
SQL_EXTENSION = """
SELECT current_setting('server_version_num')::int / 10000 AS major,
       EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'btree_gist') AS available,
       EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'btree_gist') AS installed,
       coalesce((SELECT bool_or(trusted) FROM pg_available_extension_versions WHERE name = 'btree_gist'), false) AS trusted,
       (SELECT has_database_privilege(oid, current_database(), 'CREATE') FROM pg_roles WHERE rolname = :role) AS can_create"""

# The schema itself and every object in it, except those that belong to an extension.
SQL_FOREIGN_OWNERS = """
SELECT 'schema public' AS what FROM pg_namespace n WHERE n.nspname = 'public' AND pg_get_userbyid(n.nspowner) <> :role
UNION ALL
SELECT 'relation ' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f') AND pg_get_userbyid(c.relowner) <> :role
   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
UNION ALL
SELECT 'function ' || p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'public' AND pg_get_userbyid(p.proowner) <> :role
   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e')
ORDER BY 1"""

SQL_INVALID_SESSIONS = """
SELECT 'timeslot ' || id AS what FROM timeslots
 WHERE weekday IS NULL OR weekday NOT IN ('Monday','Tuesday','Wednesday','Thursday','Friday')
    OR start_time IS NULL OR end_time IS NULL OR start_time >= end_time
UNION ALL
SELECT 'timeslots ' || string_agg(id::text, ', ' ORDER BY id) FROM timeslots GROUP BY weekday, period_number HAVING count(*) > 1
ORDER BY 1"""

SQL_OVERLAPPING_SESSIONS = """
SELECT a.id AS first, b.id AS second FROM timeslots a JOIN timeslots b ON b.weekday = a.weekday AND a.id < b.id
 WHERE a.start_time < b.end_time AND b.start_time < a.end_time ORDER BY 1, 2"""

# 'IS NOT TRUE' also finds a null weight, which 'NOT (weight > 0)' would miss.
SQL_INVALID_WEIGHT = 'SELECT id FROM {hallway} WHERE teacher_id IS NOT NULL AND (weight > 0) IS NOT TRUE ORDER BY id'

HISTORY_TABLES = ('academic_years', 'operations', 'record_changes', 'duty_assignments', 'load_adjustments')

# (table, key used as identifier, column, referenced table)
REFERENCES = (('absences', 'id', 'timeslot_id', 'timeslots'), ('absences', 'id', 'absent_teacher_id', 'teachers'),
              ('absences', 'id', 'substitute_teacher_id', 'teachers'),
              ('{hallway}', 'id', 'timeslot_id', 'timeslots'), ('{hallway}', 'id', 'teacher_id', 'teachers'),
              ('availability', 'id', 'timeslot_id', 'timeslots'), ('availability', 'id', 'teacher_id', 'teachers'),
              ('assignment_statistics', "teacher_id || '/' || x.timeslot_id", 'timeslot_id', 'timeslots'),
              ('assignment_statistics', "teacher_id || '/' || x.timeslot_id", 'teacher_id', 'teachers'))
SQL_ORPHANS = '\nUNION ALL\n'.join(
    f"SELECT '{table} ' || x.{key} || ' ({column})' AS what FROM {table} x LEFT JOIN {target} y ON y.id = x.{column} WHERE x.{column} IS NOT NULL AND y.id IS NULL"
    for table, key, column, target in REFERENCES) + """
UNION ALL
SELECT 'foreign key ' || conname FROM pg_constraint WHERE contype = 'f' AND NOT convalidated AND connamespace = 'public'::regnamespace
ORDER BY 1"""

SQL_NULL_SOURCE = """
SELECT 'absence ' || id AS what FROM absences WHERE source IS NULL
UNION ALL SELECT 'hallway_post ' || id FROM hallway_posts WHERE source IS NULL ORDER BY 1"""

# 010 refuses it: the LEGACY year would start and end on the same day. The condition is the one
# of its _preflight(): the EARLIEST record before 2026-09-01 is dated 2026-08-31 (records of the
# active year do not matter).
ONE_DAY_HISTORY = 'Histórico LEGACY de un único día (2026-08-31): no representable'
SQL_LAST_LEGACY_DAY = """
SELECT 'absence ' || id AS what FROM absences WHERE date = DATE '2026-08-31'
UNION ALL SELECT 'hallway_post ' || id FROM {hallway} WHERE date = DATE '2026-08-31' ORDER BY 1"""

SQL_ZERO_COUNTERS = 'SELECT teacher_id, timeslot_id FROM assignment_statistics WHERE assignment_count = 0 ORDER BY 1, 2'

# 010 marks COMPLETED what has ended in Madrid when it runs, ASSIGNED everything else.
NOT_ENDED = "((x.date + ts.end_time) AT TIME ZONE 'Europe/Madrid') > now()"
SQL_STILL_ASSIGNED = f"""
SELECT x.date, count(*) AS n FROM (
    SELECT date, timeslot_id FROM absences WHERE substitute_teacher_id IS NOT NULL
    UNION ALL SELECT date, timeslot_id FROM {{hallway}} WHERE teacher_id IS NOT NULL) x
JOIN timeslots ts ON ts.id = x.timeslot_id WHERE {NOT_ENDED} GROUP BY x.date ORDER BY x.date"""

SQL_BALANCES = """
WITH vivas AS (SELECT substitute_teacher_id AS teacher_id, timeslot_id, count(*) AS n FROM absences
               WHERE substitute_teacher_id IS NOT NULL GROUP BY 1, 2)
SELECT teacher_id, timeslot_id, coalesce(s.assignment_count, 0) - coalesce(v.n, 0) AS deviation, coalesce(v.n, 0) AS n
FROM assignment_statistics s FULL JOIN vivas v USING (teacher_id, timeslot_id)
WHERE coalesce(s.assignment_count, 0) <> coalesce(v.n, 0) ORDER BY 1, 2"""


# ------------------------------------------------------------------ checks
def check_revision(ctx: Context) -> Finding:
    versions = [row[0] for row in ctx.rows('SELECT version_num FROM alembic_version ORDER BY 1')] if has_table(ctx.connection, 'alembic_version') else []
    expected = ACCEPTED_START_REVISIONS if ctx.phase == PRE else (EXPECTED_ALEMBIC_REVISION,)
    accepted = revision_accepted(ctx.phase, versions)
    return Finding(not accepted, [] if accepted else versions, {'revision': versions, 'admitidas': list(expected)}, 0 if accepted else 1)


def check_extension(ctx: Context) -> Finding:
    row = ctx.rows(SQL_EXTENSION, role=MIGRATOR)[0]
    problems = extension_problems(*row)
    data = {'problemas': problems}
    if row.can_create is None and not row.installed:
        data['aviso'] = f'{MIGRATOR} no existe todavía: su permiso para crear btree_gist se comprueba en POST'
    return Finding(bool(problems), [], data, len(problems))


def check_migrator(ctx: Context) -> Finding:
    privilege = ctx.rows("SELECT has_database_privilege(oid, current_database(), 'CREATE') FROM pg_roles WHERE rolname = :role", role=MIGRATOR)
    if not privilege: return Finding(True, [], {'problemas': [f'no existe el rol {MIGRATOR}']}, 1)
    foreign = [row.what for row in ctx.rows(SQL_FOREIGN_OWNERS, role=MIGRATOR)]
    problems = [] if privilege[0][0] else [f'{MIGRATOR} no tiene CREATE en la base']
    if foreign: problems.append(f'{len(foreign)} objetos de public no son de {MIGRATOR}')
    return Finding(bool(problems), foreign, {'problemas': problems}, len(foreign) + (not privilege[0][0]))


def check_sessions(ctx: Context) -> Finding:
    return ids_finding(row.what for row in ctx.rows(SQL_INVALID_SESSIONS))


def check_overlapping_sessions(ctx: Context) -> Finding:
    return ids_finding(f'timeslots {row.first} + {row.second}' for row in ctx.rows(SQL_OVERLAPPING_SESSIONS))


def check_after_year(ctx: Context) -> Finding:
    return ids_finding(f'{row.kind} {row.id}' for row in ctx.rows(SQL_AFTER_ACTIVE_YEAR))


def check_self_substitution(ctx: Context) -> Finding:
    return ids_finding(f'absence {row.id}' for row in ctx.rows(SQL_SELF_SUBSTITUTION))


def check_weight(ctx: Context) -> Finding:
    return ids_finding(f'hallway_post {row.id}' for row in ctx.rows(SQL_INVALID_WEIGHT))


def check_commitments(ctx: Context) -> Finding:
    return ids_finding(f'teacher {row.teacher_id} {row.date}: {row.activities}' for row in ctx.rows(SQL_DOUBLE_COMMITMENT))


def check_previous_history(ctx: Context) -> Finding:
    counts = {t: ctx.rows(f'SELECT count(*) FROM {t}')[0][0] for t in HISTORY_TABLES if has_table(ctx.connection, t)}
    filled = {table: n for table, n in counts.items() if n}
    data = {'filas': filled}
    if empty := sorted(counts.keys() - filled.keys()): data['aviso'] = f'existen vacías y 009 fallaría al crearlas: {", ".join(empty)}'
    return Finding(bool(filled), sorted(filled), data)


def check_orphans(ctx: Context) -> Finding:
    return ids_finding(row.what for row in ctx.rows(SQL_ORPHANS))


def check_live_overlaps(ctx: Context) -> Finding:
    """POST only (the schema is at the expected revision, E-01): the old columns and, since
    014, the occupying assignments of duty_assignments by their real interval."""
    found = [*rows(ctx.connection, f"SELECT * FROM ({ctx.queries()['overlaps']}) t WHERE NOT legacy ORDER BY date, teacher_id, first, second"),
             *rows(ctx.connection, f"SELECT * FROM ({assignment_queries()['assignment_overlaps']}) t WHERE NOT legacy ORDER BY date, teacher_id, first, second")]
    return ids_finding(f'teacher {row.teacher_id} {row.date}: {row.first} + {row.second}' for row in found)


def check_connections(ctx: Context) -> Finding:
    # No filter by backend_type: it is hidden from unprivileged roles, and the filter would
    # silently drop real connections.
    sessions = ctx.rows('SELECT pid, usename FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() ORDER BY pid')
    return ids_finding(foreign_connections([tuple(row) for row in sessions], ctx.operator_pids), pids_operador=list(ctx.operator_pids))


def check_application_role(ctx: Context) -> Finding:
    app, main = make_url(ctx.app_url), make_url(ctx.main_url)
    if app.username != APPLICATION: raise ToolError(f'La URL de la aplicación debe usar el rol {APPLICATION}.')
    if (app.host, app.port or 5432, app.database) != (main.host, main.port or 5432, main.database):
        raise ToolError('La URL de la aplicación apunta a otra base.')
    # collect_problems() opens its own transactions: read-only by default from the connection.
    engine = make_engine(ctx.app_url, connect_args={'connect_timeout': 10, 'options': (
        r'-c default_transaction_read_only=on -c default_transaction_isolation=repeatable\ read')})
    try:
        problems = collect_problems(engine)
    finally:
        engine.dispose()
    if any(problem.startswith('[0]') for problem in problems): raise ToolError(f'No se puede conectar o consultar con el rol {APPLICATION}.')
    return Finding(bool(problems), [], {'problemas': problems}, len(problems))


def check_secrets(ctx: Context) -> Finding:
    states = secret_states(ctx.environ)
    wrong = [name for name, state in states.items() if state != 'propio']
    return Finding(bool(wrong), wrong, {**states, 'POSTGRES_PASSWORD': 'PENDIENTE: no se comprueba (un volumen existente conserva su contraseña)'})


def check_source(ctx: Context) -> Finding:
    return ids_finding(row.what for row in ctx.rows(SQL_NULL_SOURCE))


def check_one_day_history(ctx: Context) -> Finding:
    if not ctx.rows(BLOCKING[ONE_DAY_HISTORY]): return Finding(False)
    return ids_finding((row.what for row in ctx.rows(SQL_LAST_LEGACY_DAY)), fecha='2026-08-31')


def check_time_zone(ctx: Context) -> Finding:
    zone = ctx.rows("SELECT current_setting('TimeZone')")[0][0]
    wrong = zone.upper() not in ('UTC', 'ETC/UTC')
    return Finding(wrong, [], {'zona': zone}, int(wrong))


def check_zero_counters(ctx: Context) -> Finding:
    return ids_finding(f'teacher {row.teacher_id} / timeslot {row.timeslot_id}' for row in ctx.rows(SQL_ZERO_COUNTERS))


def check_still_assigned(ctx: Context) -> Finding:
    per_day = {str(row.date): row.n for row in ctx.rows(SQL_STILL_ASSIGNED)}
    return Finding(bool(per_day), [], {'por_dia': per_day}, sum(per_day.values()))


def check_seed_traces(ctx: Context) -> Finding:
    result = ctx.diagnosis = diagnose(ctx.connection)
    found = [item['code'] for item in result['indicators'] if item['status'] == INDICATOR_DETECTED]
    return Finding(diagnosis_exit_code(result) != EXIT_OK, found, {'clasificacion': result['classification'],
                   'no_evaluables': result['not_evaluable'], 'aviso': NOTICE})


def check_pending_answers(ctx: Context) -> Finding:
    path = ctx.pending_responses
    if not path.parent.is_dir(): raise ToolError('No existe la carpeta de las respuestas pendientes del sync: indique --pending-responses.')
    if not path.exists(): return Finding(False, [], {'aviso': 'el archivo no existe: ninguna respuesta pendiente'}, 0)
    try:
        pending = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise ToolError(f'No se puede leer el archivo de respuestas pendientes ({type(error).__name__}).') from None
    if not isinstance(pending, dict): raise ToolError('El archivo de respuestas pendientes no contiene un objeto JSON.')
    return Finding(bool(pending), [], {}, len(pending))  # the answers hold personal data: only their number


def known_anomaly(code: str) -> Callable[[Context], Finding]:
    def check(ctx: Context) -> Finding:
        found = {key: ids for key, ids in ctx.anomalies().items() if key.startswith(code)}
        # Pairs, not records, for the duplicated absences: they are listed twice otherwise.
        ids = [i for key, values in found.items() if ' ausencias ' not in key for i in values]
        return ids_finding(ids, recuentos={key.removeprefix(f'{code} '): len(values) for key, values in found.items()})
    return check


def check_balances(ctx: Context) -> Finding:
    figures = balance_figures([(row.deviation, row.n) for row in ctx.balances()])
    data = {**figures, 'exceso_sin_sustitucion': sum(1 for row in ctx.balances() if row.deviation > 0 and not row.n)}
    weighted = ctx.rows('SELECT count(*) FROM teachers WHERE duty_weight <> 1')[0][0]
    if weighted: data['aviso'] = f'{weighted} profesores con peso distinto de 1: contador y número de sustituciones no son comparables'
    ids = [f'teacher {row.teacher_id} / timeslot {row.timeslot_id}' for row in ctx.balances() if row.deviation > 0]
    return ids_finding(ids, **data)


def check_new_anomalies(ctx: Context) -> Finding:
    observed = ctx.anomalies()
    above, below = compare_with_baseline({key: len(ids) for key, ids in observed.items()}, BASELINES[ctx.baseline]['anomalies'])
    ids = list(dict.fromkeys(i for key in above for i in observed[key]))
    data = {'linea_base': ctx.baseline}
    if above: data['por_encima [observado, base]'] = above
    if below: data['por_debajo [observado, base]'] = below; data['aviso'] = LOWER
    return Finding(bool(above or below), ids, data, len(above) + len(below))


def check_new_balances(ctx: Context) -> Finding:
    deviations = [(row.deviation, row.n) for row in ctx.balances()]
    problems = balance_mismatch(balance_figures(deviations), BASELINES[ctx.baseline]['balances'], all(math.isfinite(d) for d, _ in deviations))
    ids = [f'teacher {row.teacher_id} / timeslot {row.timeslot_id}' for row in ctx.balances()] if problems else []
    return Finding(bool(problems), ids, {'linea_base': ctx.baseline, 'problemas': problems}, len(problems))


def check_absent_and_assigned(ctx: Context) -> Finding:
    found = rows(ctx.connection, f"""
        SELECT x.* FROM (SELECT o.*, CASE WHEN first LIKE 'ABSENT %' THEN second_session ELSE first_session END AS working_session
                         FROM ({ctx.queries()['overlaps']}) o WHERE conflict = 'ABSENT_AND_WORKING') x
        JOIN timeslots ts ON ts.id = x.working_session WHERE {NOT_ENDED} ORDER BY x.date, x.teacher_id, x.first, x.second""")
    return ids_finding(f'teacher {row.teacher_id} {row.date}: {row.first} + {row.second}' for row in found)


@dataclass(frozen=True)
class Check:
    code: str
    phases: tuple
    title: str
    query_id: str
    run: Callable[[Context], Finding]
    any_revision: bool = False  # still meaningful when E-01 blocks (catalogue only)


CHECKS = (
    Check('E-01', (PRE, POST), 'Revisión de Alembic distinta de la esperada', 'alembic_version', check_revision, True),
    Check('E-02', (PRE, POST), 'PostgreSQL distinto de 16 o btree_gist no instalable', 'SQL_EXTENSION', check_extension, True),
    Check('E-03', (POST,), 'Privilegios del rol de migraciones tras la transferencia', 'SQL_FOREIGN_OWNERS', check_migrator, True),
    Check('E-04', (PRE,), 'Sesiones no válidas', 'SQL_INVALID_SESSIONS', check_sessions),
    Check('E-05', (PRE,), 'Sesiones solapadas el mismo día', 'SQL_OVERLAPPING_SESSIONS', check_overlapping_sessions),
    Check('E-06', (PRE,), 'Fechas posteriores al curso activo', 'history_rehearsal.SQL_AFTER_ACTIVE_YEAR', check_after_year),
    Check('E-07', (PRE,), 'Sustituto igual al ausente', 'history_rehearsal.SQL_SELF_SUBSTITUTION', check_self_substitution),
    Check('E-08', (PRE,), 'Pasillo con profesor y peso no positivo o nulo', 'SQL_INVALID_WEIGHT', check_weight),
    Check('E-09', (PRE,), 'Dos compromisos en la misma fecha y sesión', 'history_rehearsal.SQL_DOUBLE_COMMITMENT', check_commitments),
    Check('E-10', (PRE,), 'Tablas históricas con datos antes de migrar', 'HISTORY_TABLES', check_previous_history),
    Check('E-11', (PRE,), 'Referencias huérfanas o claves foráneas sin validar', 'SQL_ORPHANS', check_orphans),
    Check('E-12', (POST,), 'Solapamiento real con algún registro no LEGACY', 'temporal.overlaps', check_live_overlaps),
    Check('E-13', (PROD,), 'Conexiones ajenas durante la ventana', 'pg_stat_activity', check_connections),
    Check('E-14', (POST,), 'El rol de la aplicación no pasa la autocomprobación de arranque', 'startup_checks.collect_problems', check_application_role, True),
    Check('E-15', (HOST,), 'Secretos por defecto en el entorno del proceso', 'secret_states', check_secrets),
    Check('E-16', (POST,), 'Procedencia nula después de 010', 'SQL_NULL_SOURCE', check_source),
    Check('E-17', (PRE,), 'Histórico anterior al curso en un único día (2026-08-31): 010 abortaría', 'history_rehearsal.BLOCKING + SQL_LAST_LEGACY_DAY', check_one_day_history),
    Check('W-01', (PROD,), 'Zona horaria del servidor distinta de UTC', 'TimeZone', check_time_zone),
    Check('W-02', (PRE,), 'Contadores a cero', 'SQL_ZERO_COUNTERS', check_zero_counters),
    Check('W-03', (PRE,), 'Asignaciones que quedarán LEGACY ASSIGNED, por día', 'SQL_STILL_ASSIGNED', check_still_assigned),
    Check('W-04', (PRE,), 'Indicios de datos de la semilla', 'diagnose_seed_traces.diagnose', check_seed_traces),
    Check('W-05', (HOST,), 'Respuestas del sync pendientes', 'pending_responses.json', check_pending_answers),
    Check('L-01', (PRE,), 'Fecha incompatible con la sesión', 'temporal.sessions', known_anomaly('L-01')),
    Check('L-02', (PRE,), 'Doble actividad en tiempo real', 'temporal.overlaps', known_anomaly('L-02')),
    Check('L-03', (PRE,), 'Ausente que trabaja o ausencia duplicada', 'temporal.overlaps + history_rehearsal.SQL_DUPLICATED_ABSENCES', known_anomaly('L-03')),
    Check('L-04', (PRE,), 'Desviación de los saldos', 'SQL_BALANCES', check_balances),
    Check('M-01', (PRE,), 'Anomalías L-01 a L-03 distintas de la línea base', 'BASELINES', check_new_anomalies),
    Check('M-02', (PRE,), 'Saldos distintos de la línea base o con defecto', 'SQL_BALANCES + BASELINES', check_new_balances),
    Check('M-03', (PRE,), 'Asignación futura de un profesor ausente', 'temporal.overlaps', check_absent_and_assigned),
)

# Conditions of the rehearsal without a code of their own (preflight-codigos.md, section 7):
# counted for the reader, with no effect on the exit code.
OBSERVATIONS = {title: {**BLOCKING, **WARNINGS}[title] for title in (
    'Saldos no finitos en assignment_statistics',
    'Profesores con duty_weight <= 0', 'Contadores negativos en assignment_statistics',
    'Datos muy antiguos (anteriores a 2020): ¿datos de prueba? Determinarán el inicio del curso LEGACY')}


def evaluate(ctx: Context, checks=CHECKS) -> list[dict]:
    """Runs the checks of the phase. Each one in its savepoint: a failed query is reported
    as ERROR (exit code 4) and does not spoil the others."""
    results, wrong_revision = [], False
    for check in checks:
        entry = {'code': check.code, 'severity': SEVERITY[check.code[0]][0], 'phases': list(check.phases), 'title': check.title,
                 'query_id': check.query_id, 'status': OUT_OF_PHASE, 'count': None, 'ids': [], 'data': {}}
        results.append(entry)
        if ctx.phase not in check.phases: continue
        if wrong_revision and not check.any_revision:
            entry.update(status=NOT_EVALUABLE, data={'motivo': 'la base no está en la revisión esperada (E-01)'})
            continue
        try:
            if ctx.connection is None:
                finding = check.run(ctx)
            else:
                with ctx.connection.begin_nested(): finding = check.run(ctx)
        except ToolError as error:
            entry.update(status=ERROR, data={'motivo': str(error)})
            continue
        except Exception as error:
            entry.update(status=ERROR, data={'motivo': f'error inesperado ({describe_error(error)})'})
            continue
        entry.update(status=DETECTED if finding.found else CLEAR, ids=finding.ids[:MAX_IDS], data=finding.data,
                     count=len(finding.ids) if finding.count is None else finding.count)
        if check.code == 'E-01': wrong_revision = finding.found
    return results


def observations(ctx: Context) -> dict[str, int]:
    return {title: len(ctx.rows(sql)) for title, sql in OBSERVATIONS.items()}


def fingerprint(connection) -> dict:
    """What was examined: revision, rows per table and SHA-256 of the schema definition."""
    # A table left out of the ownership transfer may be unreadable: that is for E-03 to say.
    tables = rows(connection, """
        SELECT c.relname AS name, has_any_column_privilege(c.oid, 'SELECT') AS readable FROM pg_class c
         WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND c.relname <> 'alembic_version' ORDER BY 1""")
    quote = connection.dialect.identifier_preparer.quote
    schema = rows(connection, """
        SELECT 'column', c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull::text
          FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
         WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
        UNION ALL SELECT 'constraint', conrelid::regclass::text, conname, pg_get_constraintdef(oid), ''
          FROM pg_constraint WHERE connamespace = 'public'::regnamespace
        UNION ALL SELECT 'trigger', tgrelid::regclass::text, tgname, pg_get_triggerdef(oid), tgenabled::text
          FROM pg_trigger WHERE NOT tgisinternal
        ORDER BY 1, 2, 3""")
    digest = hashlib.sha256(json.dumps(sorted(list(row) for row in schema)).encode('utf-8')).hexdigest()
    versions = [row[0] for row in rows(connection, 'SELECT version_num FROM alembic_version ORDER BY 1')] if has_table(connection, 'alembic_version') else []
    return {'database': connection.engine.url.database, 'revision': versions, 'schema_sha256': digest,
            'rows': {table.name: connection.execute(text(f'SELECT count(*) FROM {quote(table.name)}')).scalar() if table.readable else 'sin permiso de lectura'
                     for table in tables}}


def build_report(ctx: Context, checks: list[dict], **extra) -> dict:
    return {'tool': 'preflight_migration', 'tool_version': TOOL_VERSION, 'phase': ctx.phase, **extra,
            'checks': checks, 'diagnosis': ctx.diagnosis, 'exit_code': exit_code(checks)}


MEANING = {EXIT_OK: 'desplegable (en lo que cubre esta fase)', EXIT_WARNING: 'desplegable con firma: advertencias o LEGACY conocidas',
           EXIT_BLOCKING: 'no desplegable: hay bloqueantes', EXIT_MANUAL: 'no desplegable hasta decidir y documentar',
           EXIT_ERROR: 'error de ejecución: no hay resultado válido'}


def report_markdown(report: dict) -> str:
    lines = [f'# Preflight de migración: fase {report["phase"]}', '', f'- Resultado: **código {report["exit_code"]}**, {MEANING[report["exit_code"]]}',
             f'- Instante de los datos: {report.get("snapshot_at") or "no aplicable (sin base de datos)"}']
    if report.get('baseline'): lines.append(f'- Línea base: {report["baseline"]}')
    if mark := report.get('database_fingerprint'):
        lines += [f'- Base: {mark["database"]}, revisión {_cell(mark["revision"])}', f'- SHA-256 del esquema: {mark["schema_sha256"]}', f'- Filas: {_cell(mark["rows"])}']
    lines += ['', '## Comprobaciones', '']
    lines += markdown_table(('Código', 'Severidad', 'Fases', 'Estado', 'Recuento', 'Condición', f'Ids (hasta {MAX_IDS})', 'Datos', 'Consulta'),
                            [[c['code'], c['severity'], c['phases'], c['status'], '-' if c['count'] is None else c['count'], c['title'], c['ids'], c['data'], c['query_id']]
                             for c in report['checks']])
    if report.get('observations'):
        lines += ['## Observaciones sin código (no cambian el resultado)', ''] + markdown_table(('Condición', 'Recuento'), report['observations'].items())
    if report['diagnosis']:
        lines += ['## Indicios de semilla (W-04)', '', f'> {NOTICE}', ''] + markdown_table(
            ('Indicio', 'Peso', 'Resultado', 'Recuento', 'Ids', 'Datos'),
            [[i['code'], i['weight'], i['status'], i['count'], i['ids'], i['data']] for i in report['diagnosis']['indicators']])
    return '\n'.join(lines)


def run_phase(args, environ) -> dict:
    ctx = Context(phase=args.phase, baseline=args.baseline, environ=environ, pending_responses=args.pending_responses, operator_pids=tuple(args.operator_pid))
    if args.phase == HOST: return build_report(ctx, evaluate(ctx))
    if args.phase == PROD and not args.allow_production: raise ToolError('La fase PROD solo se ejecuta con --allow-production, en la ventana de despliegue autorizada.')
    if args.phase != PROD and args.allow_production: raise ToolError('--allow-production solo es válido con --phase PROD.')
    ctx.main_url = args.database_url or environ.get(URL_VARIABLE)
    if not ctx.main_url: raise ToolError(f'Falta la URL de la base: --database-url o {URL_VARIABLE}.')
    if args.phase != PROD: require_rehearsal_target(ctx.main_url)
    if args.phase == POST:
        ctx.app_url = args.app_database_url or environ.get(APP_URL_VARIABLE)
        if not ctx.app_url: raise ToolError(f'La fase POST necesita la URL de {APPLICATION}: --app-database-url o {APP_URL_VARIABLE}.')
    with read_only_transaction(ctx.main_url) as connection:
        ctx.connection = connection
        ctx.hallway = 'hallway_posts' if has_table(connection, 'hallway_posts') else 'hallway_duties'
        extra = {'snapshot_at': connection.execute(text("SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')")).scalar()}
        if args.phase == PROD: return build_report(ctx, evaluate(ctx), **extra)  # connections and time zone only: reads no table
        extra['database_fingerprint'] = fingerprint(connection)
        checks = evaluate(ctx)
        if args.phase == PRE:
            extra['baseline'] = ctx.baseline
            if checks[0]['status'] == CLEAR and not any(c['status'] == ERROR for c in checks): extra['observations'] = observations(ctx)
        return build_report(ctx, checks, **extra)


def main(argv: list[str] | None = None) -> int:
    parser = Parser(prog='python -m scripts.preflight_migration', description='Preflight de la migración del historial. Solo lectura.')
    parser.add_argument('--phase', required=True, choices=PHASES)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--database-url', help=f'copia restaurada (mejor en la variable {URL_VARIABLE}: un argumento se ve en la lista de procesos)')
    parser.add_argument('--app-database-url', help=f'la misma copia con el rol {APPLICATION}, solo POST (mejor en {APP_URL_VARIABLE})')
    parser.add_argument('--baseline', choices=tuple(BASELINES), default=DEFAULT_BASELINE, help='anomalías LEGACY conocidas (PRE)')
    parser.add_argument('--pending-responses', type=Path, default=BACKEND_DIR.parent / 'sync' / 'data' / 'pending_responses.json', help='archivo del sync (HOST)')
    parser.add_argument('--allow-production', action='store_true', help='obligatorio con --phase PROD')
    parser.add_argument('--operator-pid', type=int, action='append', default=[], help='conexión del operador, admitida por E-13 (PROD)')
    args = parser.parse_args(argv)

    def work() -> int:
        report = run_phase(args, os.environ)
        paths = write_reports(args.output_dir, f'preflight-{args.phase.lower()}-{file_stamp()}', report, report_markdown(report))
        pending = [f'{c["code"]} {c["status"]}' for c in report['checks'] if c['status'] not in (CLEAR, OUT_OF_PHASE)]
        print(f'Fase {args.phase} - código {report["exit_code"]}: {MEANING[report["exit_code"]]}\n' + '\n'.join(pending + [str(p) for p in paths]))
        return report['exit_code']

    return run_tool(work)


if __name__ == '__main__':
    sys.exit(main())

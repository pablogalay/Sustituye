"""Rehearsal of the history migrations (009/010) on a restored copy of production.

    python -m app.history_rehearsal --database-url postgresql+psycopg://sustituye:sustituye@localhost:55433/sustituye_rehearsal \\
        [--load-json copia.json] --report informe.md

The target must be a disposable database whose name ends in ``_rehearsal`` or ``_test``
(never the production database). Steps:

1. (optional) ``--load-json``: the database must be empty; it is built at revision 008
   and filled with a JSON file produced by Administración > Copia de seguridad > Exportar.
   Otherwise the database must already hold a pg_restore'd dump at revision 007 or 008.
2. Initial state and diagnostics: everything that would make 010 abort (blocking) and
   everything worth reviewing even if it does not (warnings).
3. Snapshot (row counts and checksums of every original column, instants in UTC).
4. ``alembic upgrade head`` (real CLI, one transaction: an abort leaves the copy untouched).
5. ``app.history_check`` and the counter/weight invariants.
6. Before/after comparison and classification summary.
7. Markdown report; exit code 0 only if the migration succeeded with no inconsistency.

Nothing here invents or corrects data: problems are reported, never fixed.
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path

from sqlalchemy import MetaData, create_engine, inspect, text
from sqlalchemy.engine import make_url
from .core.temporal import temporal_queries

BACKEND_DIR = Path(__file__).resolve().parents[1]
ACTIVE_START, ACTIVE_END = date(2026, 9, 1), date(2027, 8, 31)
ACCEPTED_START_REVISIONS = ('007_email_logs', '008_utc_timestamps')
JSON_TABLE_ORDER = ('class_groups', 'classrooms', 'teachers', 'timeslots', 'availability', 'assignment_statistics', 'absences', 'hallway_duties')

# (key, columns) of the original data compared before/after; instants are normalised to UTC
# text so the 007 -> 008 timestamptz conversion does not count as a change.
ORIGINAL = {
    'teachers': 'id, first_name, last_name, email, active, password_hash, duty_weight',
    'timeslots': 'id, weekday, period_number, start_time, end_time',
    'class_groups': 'id, name',
    'classrooms': 'id, name',
    'availability': 'id, teacher_id, timeslot_id, duty_type',
    'assignment_statistics': 'teacher_id, timeslot_id, assignment_count',
    'absences': 'id, date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, observations, substitute_teacher_id, {created_at}',
    'hallway': 'id, date, timeslot_id, post, teacher_id, weight',
    'email_logs': 'id, recipient_email, subject, {sent_at}, status, error_message',
}

# Shared with scripts/preflight_migration.py (codes E-06, E-07, E-09 and L-03), which needs each
# query by name; '{hallway}' is a placeholder for the table (hallway_duties before 009).
SQL_AFTER_ACTIVE_YEAR = """
        SELECT 'absence' AS kind, id, date FROM absences WHERE date > DATE '2027-08-31'
        UNION ALL SELECT 'hallway_post', id, date FROM {hallway} WHERE date > DATE '2027-08-31' ORDER BY 3, 2"""
SQL_DOUBLE_COMMITMENT = """
        WITH live AS (SELECT substitute_teacher_id AS teacher_id, date, timeslot_id, 'absence ' || id AS what FROM absences WHERE substitute_teacher_id IS NOT NULL
                      UNION ALL SELECT teacher_id, date, timeslot_id, 'hallway_post ' || id FROM {hallway} WHERE teacher_id IS NOT NULL)
        SELECT teacher_id, date, timeslot_id, string_agg(what, ', ' ORDER BY what) AS activities FROM live
        GROUP BY teacher_id, date, timeslot_id HAVING count(*) > 1 ORDER BY date, timeslot_id, teacher_id"""
SQL_SELF_SUBSTITUTION = 'SELECT id, date, timeslot_id, absent_teacher_id FROM absences WHERE substitute_teacher_id = absent_teacher_id ORDER BY id'
SQL_DUPLICATED_ABSENCES = """
        SELECT absent_teacher_id, date, timeslot_id, string_agg(id::text, ', ' ORDER BY id) AS absences FROM absences
        GROUP BY absent_teacher_id, date, timeslot_id HAVING count(*) > 1 ORDER BY date, timeslot_id"""

BLOCKING = {
    'Registros con fecha posterior al curso activo (> 2027-08-31)': SQL_AFTER_ACTIVE_YEAR,
    'Profesor con más de una actividad en la misma fecha y sesión': SQL_DOUBLE_COMMITMENT,
    'Sustitución de un profesor por sí mismo': SQL_SELF_SUBSTITUTION,
    'Puesto de pasillo con profesor y peso no válido (<= 0 o nulo)': 'SELECT id, date, timeslot_id, post, teacher_id, weight FROM {hallway} WHERE teacher_id IS NOT NULL AND NOT (weight > 0) ORDER BY id',
    'Histórico LEGACY de un único día (2026-08-31): no representable': """
        SELECT min(date) FROM (SELECT date FROM absences UNION ALL SELECT date FROM {hallway}) d WHERE date < DATE '2026-09-01'
        HAVING min(date) = DATE '2026-08-31'""",
    'Saldos no finitos en assignment_statistics': "SELECT teacher_id, timeslot_id, assignment_count FROM assignment_statistics WHERE assignment_count IN ('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
}

# Pre-009 variant (no status/source yet); '{hallway}' stays a placeholder for rows().
_PRE = temporal_queries(hallway='{hallway}', history=False)

WARNINGS = {
    'Profesor ausente que figura cubriendo una sustitución o un pasillo en esa misma sesión (se conservará tal cual)': """
        SELECT a.absent_teacher_id AS teacher_id, a.date, a.timeslot_id, 'absence ' || a.id AS absent_in, w.what AS working_in
        FROM absences a JOIN (SELECT substitute_teacher_id AS teacher_id, date, timeslot_id, 'absence ' || id AS what FROM absences WHERE substitute_teacher_id IS NOT NULL
                              UNION ALL SELECT teacher_id, date, timeslot_id, 'hallway_post ' || id FROM {hallway} WHERE teacher_id IS NOT NULL) w
          ON w.teacher_id = a.absent_teacher_id AND w.date = a.date AND w.timeslot_id = a.timeslot_id ORDER BY a.date, a.timeslot_id""",
    'Ausencias duplicadas del mismo profesor en la misma sesión': SQL_DUPLICATED_ABSENCES,
    # Phase 1B.1 (extract(isodow), independent of lc_time). Kept as LEGACY history: 011
    # only rejects new or changed records, so these never block the migration.
    'Fecha en fin de semana o cuyo día de la semana no coincide con el de la sesión': f"SELECT * FROM ({_PRE['sessions']}) t ORDER BY date, kind, id",
    'Mismo profesor con dos actividades que se solapan en tiempo real (misma fecha)':
        f"SELECT * FROM ({_PRE['overlaps']}) t WHERE conflict = 'DOUBLE_ACTIVITY' ORDER BY date, teacher_id, first",
    'Profesor ausente que trabaja en una sesión que se solapa en tiempo real':
        f"SELECT * FROM ({_PRE['overlaps']}) t WHERE conflict = 'ABSENT_AND_WORKING' ORDER BY date, teacher_id, first",
    'Profesores con duty_weight <= 0': 'SELECT id, first_name, last_name, duty_weight FROM teachers WHERE NOT (duty_weight > 0)',
    'Contadores negativos en assignment_statistics': 'SELECT teacher_id, timeslot_id, assignment_count FROM assignment_statistics WHERE assignment_count < 0',
    'Contadores de profesores sin ninguna sustitución actual registrada (saldo no explicable por asignaciones conocidas; se migra como saldo de apertura)': """
        SELECT s.teacher_id, s.timeslot_id, s.assignment_count FROM assignment_statistics s
        WHERE s.assignment_count > 0 AND NOT EXISTS (SELECT 1 FROM absences a WHERE a.substitute_teacher_id = s.teacher_id AND a.timeslot_id = s.timeslot_id)
        ORDER BY 1, 2""",
    'Datos muy antiguos (anteriores a 2020): ¿datos de prueba? Determinarán el inicio del curso LEGACY': """
        SELECT 'absence' AS kind, id, date FROM absences WHERE date < DATE '2020-01-01'
        UNION ALL SELECT 'hallway_post', id, date FROM {hallway} WHERE date < DATE '2020-01-01' ORDER BY 3""",
}

PREVIEW = """
    SELECT kind,
           count(*) FILTER (WHERE date < DATE '2026-08-01') AS legacy_before_august,
           count(*) FILTER (WHERE date BETWEEN DATE '2026-08-01' AND DATE '2026-08-31') AS legacy_august_2026,
           count(*) FILTER (WHERE date BETWEEN DATE '2026-09-01' AND DATE '2027-08-31') AS active_2026_27,
           count(*) FILTER (WHERE date > DATE '2027-08-31') AS unclassifiable,
           count(*) FILTER (WHERE holder IS NOT NULL AND ended) AS held_and_ended,
           count(*) FILTER (WHERE holder IS NOT NULL AND NOT ended) AS held_pending,
           count(*) FILTER (WHERE holder IS NULL) AS without_holder,
           min(date) AS first_date, max(date) AS last_date
    FROM (SELECT 'absences' AS kind, a.date, a.substitute_teacher_id AS holder,
                 ((a.date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= now() AS ended
          FROM absences a JOIN timeslots ts ON ts.id = a.timeslot_id
          UNION ALL
          SELECT 'hallway_posts', h.date, h.teacher_id, ((h.date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= now()
          FROM {hallway} h JOIN timeslots ts ON ts.id = h.timeslot_id) x
    GROUP BY kind ORDER BY kind"""

POST_INVARIANTS = {
    'Contadores de sustitución = saldos de apertura + pesos de asignaciones vigentes': """
        WITH expected AS (
            SELECT teacher_id, timeslot_id, sum(amount) AS total FROM (
                SELECT teacher_id, timeslot_id, amount FROM load_adjustments WHERE activity_type = 'SUBSTITUTION'
                UNION ALL SELECT teacher_id, timeslot_id, weight FROM duty_assignments
                WHERE activity_type = 'SUBSTITUTION' AND status IN ('ASSIGNED','COMPLETED') AND weight IS NOT NULL) x
            GROUP BY teacher_id, timeslot_id)
        SELECT coalesce(s.teacher_id, e.teacher_id), coalesce(s.timeslot_id, e.timeslot_id), s.assignment_count, e.total
        FROM assignment_statistics s FULL JOIN expected e ON e.teacher_id = s.teacher_id AND e.timeslot_id = s.timeslot_id
        WHERE s.assignment_count IS DISTINCT FROM e.total""",
    'Carga de pasillo por profesor = pesos heredados': """
        WITH b AS (SELECT teacher_id, sum(weight) AS total FROM hallway_posts WHERE teacher_id IS NOT NULL GROUP BY 1),
             a AS (SELECT teacher_id, sum(weight) AS total FROM duty_assignments WHERE activity_type = 'HALLWAY' AND status IN ('ASSIGNED','COMPLETED') GROUP BY 1)
        SELECT coalesce(b.teacher_id, a.teacher_id), b.total, a.total FROM b FULL JOIN a ON a.teacher_id = b.teacher_id WHERE b.total IS DISTINCT FROM a.total""",
    'Agosto de 2026 fuera del curso LEGACY': """
        SELECT 'absence', x.id FROM absences x JOIN academic_years y ON y.id = x.academic_year_id
        WHERE x.date BETWEEN DATE '2026-08-01' AND DATE '2026-08-31' AND NOT y.is_legacy
        UNION ALL SELECT 'hallway_post', x.id FROM hallway_posts x JOIN academic_years y ON y.id = x.academic_year_id
        WHERE x.date BETWEEN DATE '2026-08-01' AND DATE '2026-08-31' AND NOT y.is_legacy""",
    'Registros sin curso': "SELECT 'absence', id FROM absences WHERE academic_year_id IS NULL UNION ALL SELECT 'hallway_post', id FROM hallway_posts WHERE academic_year_id IS NULL",
    'Actividades inventadas (asignación sin titular en los datos originales)': """
        SELECT d.id FROM duty_assignments d LEFT JOIN absences a ON a.id = d.absence_id LEFT JOIN hallway_posts h ON h.id = d.hallway_post_id
        WHERE d.mode <> 'LEGACY' OR (d.activity_type = 'SUBSTITUTION' AND a.substitute_teacher_id IS DISTINCT FROM d.teacher_id)
           OR (d.activity_type = 'HALLWAY' AND h.teacher_id IS DISTINCT FROM d.teacher_id)
           OR d.completion_evidence NOT IN ('LEGACY_RECORD') OR d.assigned_at IS NOT NULL OR d.availability_type IS NOT NULL
           OR (d.activity_type = 'SUBSTITUTION' AND d.weight IS NOT NULL)""",
    'Curso activo 2026-2027 incorrecto': """
        SELECT code FROM academic_years WHERE code = '2026-2027'
        AND NOT (name = 'Curso 2026/27' AND starts_on = DATE '2026-09-01' AND ends_on = DATE '2027-08-31' AND status = 'ACTIVE' AND NOT is_legacy)
        UNION ALL SELECT 'missing' WHERE NOT EXISTS (SELECT 1 FROM academic_years WHERE code = '2026-2027')""",
}

SUMMARY = {
    'Cursos': 'SELECT code, name, starts_on, ends_on, status, is_legacy FROM academic_years ORDER BY starts_on',
    'Asignaciones por curso, tipo, estado y evidencia': """
        SELECT y.code, d.activity_type, d.status, d.completion_evidence, count(*), sum(d.weight) AS weight_sum
        FROM duty_assignments d JOIN academic_years y ON y.id = d.academic_year_id GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3""",
    'Saldos de apertura': "SELECT y.code, l.kind, l.activity_type, count(*), sum(l.amount) FROM load_adjustments l JOIN academic_years y ON y.id = l.academic_year_id GROUP BY 1, 2, 3",
    'Necesidades por curso': """
        SELECT y.code, 'absences' AS kind, count(*) FROM absences x JOIN academic_years y ON y.id = x.academic_year_id GROUP BY 1
        UNION ALL SELECT y.code, 'hallway_posts', count(*) FROM hallway_posts x JOIN academic_years y ON y.id = x.academic_year_id GROUP BY 1 ORDER BY 1, 2""",
}


def refuse_target(url: str) -> str | None:
    """Reason to refuse ``url`` as a disposable rehearsal database, or None when it is one."""
    parsed = make_url(url)
    name = parsed.database or ''
    if not parsed.get_backend_name().startswith('postgresql'): return 'Only PostgreSQL databases can be rehearsed'
    if not (name.endswith('_rehearsal') or name.endswith('_test')) or name == 'substitutions' or parsed.host == 'db':
        return f'Refusing to touch database {name!r} on {parsed.host!r}: use a disposable copy whose name ends in "_rehearsal" or "_test"'
    # The rehearsal database always runs on this machine (docker-compose.rehearsal.yml
    # publishes it on 127.0.0.1 only); any other host could be a real installation.
    if parsed.host not in ('localhost', '127.0.0.1', '::1'):
        return f'Refusing to connect to {parsed.host!r}: the rehearsal database must be local (localhost/127.0.0.1)'
    return None


class Rehearsal:
    def __init__(self, url: str):
        refusal = refuse_target(url)
        if refusal: raise SystemExit(refusal)
        self.url = url
        self.engine = create_engine(url, future=True)
        self.lines: list[str] = []
        self.ok = True

    # -------------------------------------------------------------- helpers
    def alembic(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, '-m', 'alembic', *args], cwd=BACKEND_DIR, env={**os.environ, 'DATABASE_URL': self.url},
                              capture_output=True, text=True)

    def rows(self, sql: str, **fmt):
        with self.engine.connect() as conn:
            result = conn.execute(text(sql.format(**fmt)))
            return list(result.keys()), result.all()

    def table(self, title: str, columns, rows, limit=50):
        self.lines.append(f'**{title}** ({len(rows)})\n')
        if not rows: self.lines.append('_ninguno_\n'); return
        self.lines.append('| ' + ' | '.join(map(str, columns)) + ' |')
        self.lines.append('|' + '---|' * len(columns))
        for row in rows[:limit]: self.lines.append('| ' + ' | '.join('' if v is None else str(v) for v in row) + ' |')
        if len(rows) > limit: self.lines.append(f'\n… {len(rows) - limit} más')
        self.lines.append('')

    def revision(self):
        with self.engine.connect() as conn:
            if not inspect(conn).has_table('alembic_version'): return None
            return conn.execute(text('SELECT version_num FROM alembic_version')).scalar()

    def hallway_table(self):
        with self.engine.connect() as conn:
            return 'hallway_posts' if inspect(conn).has_table('hallway_posts') else 'hallway_duties'

    def checksums(self):
        hallway = self.hallway_table()
        result = {}
        with self.engine.connect() as conn:
            for key, columns in ORIGINAL.items():
                table = hallway if key == 'hallway' else key
                types = {c['name']: c['type'] for c in inspect(conn).get_columns(table)}
                instants = {name: (f"to_char({name} AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US')" if getattr(types.get(name), 'timezone', False)
                                   else f"to_char({name}, 'YYYY-MM-DD HH24:MI:SS.US')") for name in ('created_at', 'sent_at')}
                cols = columns.format(**instants)
                order = 'teacher_id, timeslot_id' if key == 'assignment_statistics' else 'id'
                count, digest = conn.execute(text(f'SELECT count(*), md5(coalesce(string_agg(r::text, chr(10) ORDER BY {order}), \'\')) '
                                                  f'FROM (SELECT {cols} FROM {table}) r')).one()
                result[key] = (count, digest)
            result['statistics_total'] = (conn.execute(text('SELECT coalesce(sum(assignment_count), 0) FROM assignment_statistics')).scalar(), '')
            result['hallway_weight_total'] = (conn.execute(text(f'SELECT coalesce(sum(weight), 0) FROM {hallway} WHERE teacher_id IS NOT NULL')).scalar(), '')
        return result

    # -------------------------------------------------------------- steps
    def load_json(self, path: Path):
        with self.engine.connect() as conn:
            if [t for t in inspect(conn).get_table_names()]:
                raise SystemExit('--load-json needs an empty database (no tables)')
        done = self.alembic('upgrade', '008_utc_timestamps')
        if done.returncode: raise SystemExit(f'alembic upgrade 008 failed:\n{done.stderr}')
        payload = json.loads(path.read_text(encoding='utf-8'))
        tables = payload.get('tables') if isinstance(payload, dict) else None
        if not isinstance(tables, dict): raise SystemExit('The JSON file is not a Sustituye backup')
        metadata = MetaData(); metadata.reflect(self.engine)
        loaded = {}
        with self.engine.begin() as conn:
            for name in JSON_TABLE_ORDER:
                table = metadata.tables[name]
                rows = [{c.name: self._value(c, row.get(c.name)) for c in table.columns if c.name in row} for row in tables.get(name) or []]
                if rows: conn.execute(table.insert(), rows)
                loaded[name] = len(rows)
                if 'id' in table.columns:
                    conn.execute(text(f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), COALESCE((SELECT MAX(id) FROM {name}), 1), (SELECT MAX(id) FROM {name}) IS NOT NULL)"))
        self.lines += ['## 1. Carga de la copia JSON', '', f'Archivo: `{path.name}` (exportado el {payload.get("exported_at", "?")}, formato v{payload.get("version", "?")}).',
                       'La copia JSON no incluye `email_logs` (no interviene en la migración).', '']
        self.table('Filas cargadas', ['tabla', 'filas'], list(loaded.items()))

    @staticmethod
    def _value(column, value):
        if value is None or not isinstance(value, str): return value
        python_type = column.type.python_type
        if python_type is datetime:
            parsed = datetime.fromisoformat(value)
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
        if python_type in (date, time): return python_type.fromisoformat(value)
        return value

    def diagnose(self) -> bool:
        revision = self.revision()
        self.lines += ['## 2. Estado inicial', '', f'- Revisión Alembic: `{revision}`', f'- Fecha y hora del ensayo (UTC): {datetime.now(timezone.utc):%Y-%m-%d %H:%M}',
                       '- La clasificación COMPLETED/ASSIGNED depende de este momento: en producción se recalculará al migrar.', '']
        if revision not in ACCEPTED_START_REVISIONS:
            self.lines.append(f'**Revisión de partida no admitida** (se esperaba una de {ACCEPTED_START_REVISIONS}). No se migra.')
            self.ok = False
            return False
        hallway = self.hallway_table()
        with self.engine.connect() as conn:
            counts = [(t, conn.execute(text(f'SELECT count(*) FROM {t}')).scalar())
                      for t in ('teachers', 'timeslots', 'class_groups', 'classrooms', 'availability', 'assignment_statistics', 'absences', hallway, 'email_logs')]
        self.table('Filas por tabla', ['tabla', 'filas'], counts)
        self.table('Clasificación prevista', *self.rows(PREVIEW, hallway=hallway))
        self.lines += ['## 3. Diagnóstico previo', '', '### Bloqueantes (010 abortaría sin modificar nada)', '']
        blocking = False
        for title, sql in BLOCKING.items():
            columns, rows = self.rows(sql, hallway=hallway)
            blocking |= bool(rows)
            self.table(title, columns, rows)
        self.lines += ['### Avisos (no bloquean; revisar)', '']
        for title, sql in WARNINGS.items():
            self.table(title, *self.rows(sql, hallway=hallway))
        return not blocking

    def migrate(self, before) -> bool:
        self.lines += ['## 4. Migración 009 + 010', '']
        done = self.alembic('upgrade', 'head')
        if done.returncode:
            reason = [line for line in done.stderr.splitlines() if 'aborted' in line or 'Error' in line][-3:]
            self.lines += ['**La migración abortó.** La transacción se deshizo; la copia queda en su revisión original.', '', '```', *reason, '```', '']
            unchanged = self.checksums() == before and self.revision() in ACCEPTED_START_REVISIONS
            self.lines.append(f'Copia intacta tras el aborto: {"sí" if unchanged else "NO"}\n')
            self.ok = False
            return False
        self.lines += [f'Migración aplicada. Revisión final: `{self.revision()}`', '']
        return True

    def verify(self, before):
        from .history_check import LEGACY_ANOMALIES, run
        after = self.checksums()
        self.lines += ['## 5. Comparación antes / después (columnas originales)', '']
        comparison = [(k, before[k][0], after[k][0], 'igual' if before[k] == after[k] else 'DIFERENTE') for k in before]
        self.table('Recuento y suma de control por tabla', ['dato', 'antes', 'después', 'resultado'], comparison)
        if any(row[3] != 'igual' for row in comparison): self.ok = False
        self.lines += ['## 6. Invariantes', '']
        for title, sql in POST_INVARIANTS.items():
            columns, rows = self.rows(sql)
            self.table(f'{"OK" if not rows else "FALLO"} — {title}', columns, rows)
            if rows: self.ok = False
        with self.engine.connect() as conn:
            failures, drift = run(conn)
        self.lines += ['### app.history_check', '']
        self.lines.append('- Integridad: ' + ('sin fallos' if not failures else ', '.join(failures)))
        self.lines.append('- Desfase con columnas antiguas: ' + ('ninguno' if not drift else ', '.join(f'{k} ({len(v)})' for k, v in drift.items())))
        self.lines.append('')
        if failures or drift: self.ok = False
        self.lines += ['### Anomalías LEGACY conservadas (Fase 1B.1, informativas)', '']
        for title, sql in LEGACY_ANOMALIES.items():
            self.table(title, *self.rows(sql.replace('{', '{{').replace('}', '}}')))
        self.lines += ['## 7. Clasificación resultante', '']
        for title, sql in SUMMARY.items():
            self.table(title, *self.rows(sql))

    def run(self, json_path: Path | None, report: Path) -> int:
        self.lines += ['# Ensayo de migración del historial (Fase 1B)', '',
                       f'Base de datos: `{make_url(self.url).render_as_string(hide_password=True)}`', '']
        if json_path: self.load_json(json_path)
        if self.diagnose():
            before = self.checksums()
            if self.migrate(before): self.verify(before)
        elif self.revision() in ACCEPTED_START_REVISIONS:
            self.lines += ['## 4. Migración', '', 'No se ha ejecutado: hay problemas bloqueantes que exigen una decisión. No se ha corregido ningún dato.', '']
            self.ok = False
        self.lines += ['## Resultado', '', '**ENSAYO CORRECTO: sin inconsistencias.**' if self.ok else '**ENSAYO CON INCIDENCIAS: revisar las secciones anteriores.**', '']
        report.write_text('\n'.join(self.lines), encoding='utf-8')
        print(f'Report written to {report} — {"OK" if self.ok else "ISSUES FOUND"}')
        return 0 if self.ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--database-url', required=True)
    parser.add_argument('--load-json', type=Path)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    return Rehearsal(args.database_url).run(args.load_json, args.report)


if __name__ == '__main__':
    sys.exit(main())

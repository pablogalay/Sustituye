"""Restoring a backup (design v3.1, 8.5; test B-05; step b12), on SYNTHETIC data only.

Follows the procedure of docs/restauracion.md with the real programs and roles:

1. ``pg_dump -Fc`` of the populated test database as sustituye_backup;
2. a NEW database, created by the superuser and owned by sustituye_migrator, and
   ops/roles/create_roles.sql in it (its database-level part);
3. ``pg_restore --no-owner --no-privileges --single-transaction --exit-on-error`` as
   sustituye_migrator;
4. ``ALTER SCHEMA public OWNER TO sustituye_migrator`` and ops/roles/grants_1c0.sql, as
   sustituye_migrator;
5. the same rows, sequences, objects and privileges; app.history_check; the startup checks
   and the real API; the preflight in its POST phase.

The database is always dropped afterwards. The superuser only creates, prepares and drops it.
"""
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from app.core import startup_checks
from scripts import preflight_migration as preflight

from .conftest import BACKEND_DIR, ROLES_DIR, admin_engine, reset_schema, role_url, run_alembic, run_sql_file, superuser_engine, truncate_all
from .history_helpers import absence, assign, one, operation
from .test_history_backfill import FUTURE, build_school
from .test_ownership_transfer_pg import autocommit, url_for
from .test_startup_checks_pg import no_secret_in, start_api

RESTORE_DB = 'sustituye_restore_test'
PROCEDURE = BACKEND_DIR.parent / 'docs' / 'restauracion.md'
OWN_SCHEMA = 'ALTER SCHEMA public OWNER TO sustituye_migrator'
# The command of step 6c of the procedure, word for word.
STARTUP_COMMAND = ("from app.database import engine; from app.core.startup_checks import collect_problems; problems = collect_problems(engine); "
                   "print(*problems, sep='\\n'); raise SystemExit(bool(problems))")
PROGRAMS = {name: Path(os.getenv('PG_BIN_DIR') or '.') / (f'{name}.exe' if os.name == 'nt' else name) for name in ('pg_dump', 'pg_restore')}

pytestmark = pytest.mark.skipif(not os.getenv('PG_BIN_DIR') or not all(p.is_file() for p in PROGRAMS.values()),
                                reason='PG_BIN_DIR does not point to the PostgreSQL programs: pg_dump and pg_restore are needed to test a restore')


def program(name: str, url: str, *args: str) -> subprocess.CompletedProcess:
    """Runs a PostgreSQL program. The password travels in its environment, never as an argument."""
    parsed = make_url(url)
    done = subprocess.run([str(PROGRAMS[name]), '-h', parsed.host, '-p', str(parsed.port), '-U', parsed.username, '-d', parsed.database, '--no-password', *args],
                          capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300, env={**os.environ, 'PGPASSWORD': parsed.password})
    no_secret_in(done.stdout + done.stderr)
    return done


# ------------------------------------------------------------------ the database that is copied
@pytest.fixture()
def populated(pg_engine):
    """Schema at 013 with history: LEGACY records migrated from 008 (one of them on a weekday
    that migration 011 refuses today) and an assignment of the new kind with its operation."""
    reset_schema(admin_engine())
    run_alembic('upgrade', '008_utc_timestamps')
    with pg_engine.begin() as conn:
        ids = build_school(conn)
        one(conn, "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left) "
                  "VALUES (DATE '2026-10-06',:s,:t,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x') RETURNING id",
            s=ids['slots'][0], t=ids['t'][0])  # a Tuesday, on a Monday session
        one(conn, "INSERT INTO email_logs (recipient_email,subject,status,error_message) VALUES ('l1@x.test','Aviso con eñe','FAILED','línea 1\nlínea 2') RETURNING id")
    run_alembic('upgrade', 'head')  # and the grants, as after every migration
    with pg_engine.begin() as conn:
        day, slot = FUTURE + timedelta(days=7), ids['slots'][0]
        need = absence(conn, day, slot, ids['t'][0], source='MANUAL')
        opened = operation(conn)
        assign(conn, opened, ids['t'][1], absence_id=need)
        conn.execute(text('UPDATE absences SET substitute_teacher_id = :t WHERE id = :i'), {'t': ids['t'][1], 'i': need})
        conn.execute(text('UPDATE assignment_statistics SET assignment_count = assignment_count + 1 WHERE teacher_id = :t AND timeslot_id = :s'), {'t': ids['t'][1], 's': slot})
        conn.execute(text("INSERT INTO record_changes (operation_id, entity_type, entity_id, action, \"after\") VALUES (:o, 'ABSENCE', :i, 'CREATE', '{\"synthetic\": true}')"),
                     {'o': opened, 'i': need})
        conn.execute(text("INSERT INTO idempotency_keys (actor_scope, route, key, request_hash, operation_id, response_status, response_body, completed_at) "
                          "VALUES ('admin', 'POST /absences', 'synthetic', repeat('a', 64), :o, 201, '{\"id\": 1}', now())"), {'o': opened})
    yield pg_engine
    truncate_all()


@pytest.fixture()
def new_database(pg_roles):
    assert RESTORE_DB.endswith('_test')
    autocommit(f'DROP DATABASE IF EXISTS {RESTORE_DB} WITH (FORCE)')
    try:
        autocommit(f'CREATE DATABASE {RESTORE_DB} OWNER sustituye_migrator')
        superuser = superuser_engine(RESTORE_DB)  # every connection verifies the cluster identity
        run_sql_file(superuser, ROLES_DIR / 'create_roles.sql')
        yield superuser
        superuser.dispose()
    finally:
        autocommit(f'DROP DATABASE IF EXISTS {RESTORE_DB} WITH (FORCE)')


# ------------------------------------------------------------------ what is compared
def contents(conn) -> dict:
    """table -> (rows, checksum of every column of every row)."""
    tables = [row[0] for row in conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"))]
    return {table: tuple(conn.execute(text(f"SELECT count(*), md5(coalesce(string_agg(r::text, chr(10) ORDER BY r::text COLLATE \"C\"), '')) FROM {table} r")).one())
            for table in tables}


def sequences(conn) -> dict:
    """sequence -> (table, last value, already used, greatest id of the table)."""
    found = conn.execute(text("""
        SELECT s.relname AS name, t.relname AS of_table, a.attname AS of_column FROM pg_class s
          JOIN pg_depend d ON d.classid = 'pg_class'::regclass AND d.objid = s.oid AND d.deptype IN ('a', 'i') AND d.refobjsubid > 0
          JOIN pg_class t ON t.oid = d.refobjid JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
         WHERE s.relkind = 'S' AND s.relnamespace = 'public'::regnamespace ORDER BY 1""")).all()
    return {row.name: (row.of_table, *conn.execute(text(f'SELECT last_value, is_called, (SELECT max({row.of_column}) FROM {row.of_table}) FROM {row.name}')).one())
            for row in found}


def objects(conn) -> list:
    """Constraints, triggers (and whether they fire), indexes, columns and functions. Names and
    states rather than full definitions: PostgreSQL may print an equivalent expression another way."""
    return sorted(tuple(row) for row in conn.execute(text("""
        SELECT 'constraint', conrelid::regclass::text, conname::text, contype::text || convalidated::text FROM pg_constraint WHERE connamespace = 'public'::regnamespace
        UNION ALL SELECT 'trigger', tgrelid::regclass::text, tgname::text, tgenabled::text FROM pg_trigger WHERE NOT tgisinternal
        UNION ALL SELECT 'index', tablename::text, indexname::text, '' FROM pg_indexes WHERE schemaname = 'public'
        UNION ALL SELECT 'column', c.relname::text, a.attname::text, format_type(a.atttypid, a.atttypmod) || a.attnotnull::text
          FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
         WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
        UNION ALL SELECT 'function', p.proname::text, pg_get_function_identity_arguments(p.oid), md5(p.prosrc) || coalesce(p.proconfig::text, '')
          FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
        UNION ALL SELECT 'extension', extname::text, extversion::text, '' FROM pg_extension""")))


def privileges(conn) -> list:
    """Everything the application and diagnostics roles hold on tables, sequences and columns."""
    return sorted(tuple(row) for row in conn.execute(text("""
        SELECT c.relname::text, '' AS col, g.rolname::text, x.privilege_type FROM pg_class c, aclexplode(c.relacl) x JOIN pg_roles g ON g.oid = x.grantee
         WHERE c.relnamespace = 'public'::regnamespace AND g.rolname IN ('sustituye_app', 'sustituye_diag')
        UNION ALL
        SELECT c.relname::text, a.attname::text, g.rolname::text, x.privilege_type FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid, aclexplode(a.attacl) x JOIN pg_roles g ON g.oid = x.grantee
         WHERE c.relnamespace = 'public'::regnamespace AND g.rolname IN ('sustituye_app', 'sustituye_diag')""")))


def examine(engine) -> dict:
    with engine.connect() as conn:
        conn.execute(text("SET LOCAL TimeZone = 'UTC'"))
        return {'contents': contents(conn), 'sequences': sequences(conn), 'objects': objects(conn), 'privileges': privileges(conn)}


def application_problems() -> list[str]:
    engine = create_engine(url_for(RESTORE_DB, 'sustituye_app'), poolclass=NullPool, hide_parameters=True)
    try: return startup_checks.collect_problems(engine)
    finally: engine.dispose()


def restore(dump: Path):
    """Step 3 of the procedure. Returns an engine of the migrations role on the new database."""
    done = program('pg_restore', url_for(RESTORE_DB, 'sustituye_migrator'), '--no-owner', '--no-privileges', '--single-transaction', '--exit-on-error', str(dump))
    assert done.returncode == 0, done.stderr
    return create_engine(url_for(RESTORE_DB, 'sustituye_migrator'), poolclass=NullPool, hide_parameters=True)


def own_schema(migrator) -> None:
    """Step 4, with the role the procedure names: the superuser is not needed."""
    with migrator.begin() as conn: conn.execute(text(OWN_SCHEMA))


def run_post_preflight(monkeypatch, folder: Path) -> dict:
    monkeypatch.setenv(preflight.URL_VARIABLE, url_for(RESTORE_DB, 'sustituye_migrator'))
    monkeypatch.setenv(preflight.APP_URL_VARIABLE, url_for(RESTORE_DB, 'sustituye_app'))
    code = preflight.main(['--phase', 'POST', '--output-dir', str(folder)])
    report = json.loads(next(folder.glob('*.json')).read_text(encoding='utf-8'))
    assert report['exit_code'] == code
    return {'code': code, 'checks': {c['code']: c for c in report['checks'] if c['status'] != 'NO_EVALUADO'}}


# ------------------------------------------------------------------ B-05
def test_b05_a_backup_is_restored_complete_and_serves_the_api(populated, new_database, tmp_path):
    original = examine(admin_engine())
    assert len(original['contents']) == 16 and all(rows > 0 for rows, _ in original['contents'].values()), original['contents']

    dump = tmp_path / 'backup.dump'
    done = program('pg_dump', role_url('sustituye_backup'), '-Fc', '-f', str(dump))
    assert done.returncode == 0, done.stderr
    migrator = restore(dump)
    own_schema(migrator)

    # Without the grants the application cannot even read the revision: step 5 of the procedure is needed.
    before_grants = application_problems()
    assert any(problem.startswith('[1]') and '42501' in problem for problem in before_grants), before_grants
    run_sql_file(migrator, ROLES_DIR / 'grants_1c0.sql')

    restored = examine(new_database)
    assert restored['contents'] == original['contents']
    assert restored['objects'] == original['objects']
    assert restored['privileges'] == original['privileges'] != []
    assert restored['sequences'] == original['sequences'] and len(restored['sequences']) == 14
    for name, (table, last, used, greatest) in restored['sequences'].items(): assert used and last >= greatest, (name, table)

    with new_database.connect() as conn:
        assert conn.execute(text('SELECT version_num FROM alembic_version')).scalar() == startup_checks.EXPECTED_ALEMBIC_REVISION == '015_projection_and_ledgers'
        owners = conn.execute(text("""SELECT DISTINCT pg_get_userbyid(c.relowner) FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'S')""")).scalars().all()
        assert owners == ['sustituye_migrator']
        assert conn.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'")).scalar() == 'sustituye_migrator'

    history = subprocess.run([sys.executable, '-m', 'app.history_check'], cwd=BACKEND_DIR, capture_output=True, text=True, encoding='utf-8', timeout=120,
                             env={**os.environ, 'DATABASE_URL': url_for(RESTORE_DB, 'sustituye_diag'), 'PYTHONIOENCODING': 'utf-8'})
    assert history.returncode == 0 and '== INTEGRITY FAILURES: 0' in history.stdout and '== DRIFT (to reconcile in Phase 1C): 0' in history.stdout, history.stdout + history.stderr
    assert '== LEGACY ANOMALIES (kept as history, informative): 1' in history.stdout  # the impossible date was restored as it was

    problems = application_problems()
    assert problems == []
    # The documented command, with the password outside the URL as the procedure asks.
    assert STARTUP_COMMAND in PROCEDURE.read_text(encoding='utf-8')
    app_url = make_url(url_for(RESTORE_DB, 'sustituye_app'))
    checked = subprocess.run([sys.executable, '-c', STARTUP_COMMAND], cwd=BACKEND_DIR, capture_output=True, text=True, encoding='utf-8', timeout=120,
                             env={**os.environ, 'DATABASE_URL': app_url.set(password=None).render_as_string(hide_password=False), 'PGPASSWORD': app_url.password, 'PYTHONIOENCODING': 'utf-8'})
    assert (checked.returncode, checked.stdout.strip()) == (0, ''), checked.stdout + checked.stderr
    started, _, output = start_api(url_for(RESTORE_DB, 'sustituye_app'))
    assert started, output
    no_secret_in(output)
    assert examine(new_database)['contents'] == original['contents']  # neither the checks nor the API wrote anything


def test_b05_the_restored_database_accepts_new_records_and_still_protects_the_history(populated, new_database, tmp_path):
    dump = tmp_path / 'backup.dump'
    assert program('pg_dump', role_url('sustituye_backup'), '-Fc', '-f', str(dump)).returncode == 0
    migrator = restore(dump)
    own_schema(migrator)
    run_sql_file(migrator, ROLES_DIR / 'grants_1c0.sql')

    app = create_engine(url_for(RESTORE_DB, 'sustituye_app'), poolclass=NullPool, hide_parameters=True)
    with app.begin() as conn:
        greatest = conn.execute(text('SELECT max(id) FROM class_groups')).scalar()
        assert one(conn, "INSERT INTO class_groups (name) VALUES ('Grupo nuevo') RETURNING id") > greatest
    # The triggers were created after loading the rows, but they are active from then on.
    with migrator.connect() as conn, pytest.raises(IntegrityError):
        conn.execute(text("UPDATE timeslots SET end_time = end_time + interval '1 minute' WHERE id = (SELECT min(timeslot_id) FROM absences)"))
    with migrator.connect() as conn, pytest.raises(IntegrityError):
        conn.execute(text('INSERT INTO hallway_posts (date, timeslot_id, post) SELECT :d, min(id), :p FROM timeslots'), {'d': date(2026, 10, 6), 'p': 'GROUND'})


def test_b05_the_preflight_passes_on_the_restored_database_only_once_the_schema_has_its_owner(populated, new_database, tmp_path, monkeypatch):
    """Why step 4 of the procedure exists. --no-owner leaves the schema to pg_database_owner:
    E-03, and nothing else, blocks. With step 4 the result is 0, not 1: POST has no warnings nor
    known LEGACY codes (they belong to PRE), the LEGACY anomaly of these data blocks nothing
    (E-12 looks only at other records), and every record has its source (E-16)."""
    dump = tmp_path / 'backup.dump'
    assert program('pg_dump', role_url('sustituye_backup'), '-Fc', '-f', str(dump)).returncode == 0
    migrator = restore(dump)
    run_sql_file(migrator, ROLES_DIR / 'grants_1c0.sql')

    without = run_post_preflight(monkeypatch, tmp_path / 'without')
    assert without['code'] == 2 and {code for code, check in without['checks'].items() if check['status'] != 'CORRECTO'} == {'E-03'}
    assert without['checks']['E-03']['ids'] == ['schema public']
    # The query the procedure gives for a database where the preflight cannot run, word for word.
    procedure = PROCEDURE.read_text(encoding='utf-8')
    owners_query = text(procedure.split('```sql\n')[1].split('```')[0])
    with new_database.connect() as conn:
        assert conn.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'")).scalar() == 'pg_database_owner'
        assert conn.execute(owners_query).scalars().all() == ['schema public']

    assert OWN_SCHEMA in procedure
    own_schema(migrator)
    with new_database.connect() as conn: assert conn.execute(owners_query).all() == []
    complete = run_post_preflight(monkeypatch, tmp_path / 'complete')
    assert complete['code'] == 0, complete['checks']
    assert {code: check['status'] for code, check in complete['checks'].items()} == dict.fromkeys(('E-01', 'E-02', 'E-03', 'E-12', 'E-14', 'E-16'), 'CORRECTO')

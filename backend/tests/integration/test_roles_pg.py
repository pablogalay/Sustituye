"""PostgreSQL roles and EFFECTIVE privileges (design v3, 6 and 13.8; Phase 1C.0a).

Everything is checked by connecting with the real role and trying the operation, or by
asking PostgreSQL for the effective privileges (has_*_privilege), never by reading what a
configuration file declares. The bootstrap superuser is not used here at all.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from .conftest import BACKEND_DIR, role_url, run_alembic

DENIED = '42501'  # insufficient_privilege
MONDAY = '2099-09-07'


@pytest.fixture(scope='module')
def diag_engine(pg_roles):
    engine = create_engine(role_url('sustituye_diag'), poolclass=NullPool)  # CONNECTION LIMIT 2
    yield engine
    engine.dispose()


@pytest.fixture(scope='module')
def backup_engine(pg_roles):
    engine = create_engine(role_url('sustituye_backup'), poolclass=NullPool)
    yield engine
    engine.dispose()


def sqlstate(error):
    return getattr(error.orig, 'sqlstate', None)


def denied(engine, sql, params=None, *, code=DENIED):
    """The statement must fail with ``code`` (permission denied by default). Rolled back."""
    with engine.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin():
                conn.execute(text(sql), params or {})
    assert sqlstate(error.value) == code, f'{sql!r} -> {error.value.orig!r}'


@pytest.fixture()
def school(clean_db):
    """One session, three teachers, a group and a classroom (prepared by the migrations role)."""
    with clean_db.begin() as conn:
        slot = conn.execute(text("INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Monday',1,'08:25','09:20') RETURNING id")).scalar()
        teachers = [conn.execute(text("INSERT INTO teachers (first_name,last_name,email,active) VALUES ('R',:l,:e,true) RETURNING id"),
                                 {'l': f'Role{i}', 'e': f'role{i}@x.test'}).scalar() for i in range(3)]
        conn.execute(text("INSERT INTO class_groups (name) VALUES ('RG')")); conn.execute(text("INSERT INTO classrooms (name) VALUES ('RR')"))
    return slot, teachers


# --- test 3 / R-01..R-04, R-07: the application role cannot change the schema nor bypass the triggers
@pytest.mark.parametrize('sql', [
    'ALTER TABLE absences DISABLE TRIGGER ALL',
    'ALTER TABLE absences DISABLE TRIGGER trg_absences_no_delete',
    'ALTER TABLE duty_assignments DISABLE TRIGGER USER',
    'ALTER TABLE absences ADD COLUMN x integer',
    'ALTER TABLE absences DROP CONSTRAINT uq_absences_external_ref',
    'DROP TABLE absences',
    'DROP TRIGGER trg_operations_append_only ON operations',
    'DROP FUNCTION history_reject_modification()',
    'CREATE TABLE intruder (id integer)',
    'CREATE TEMP TABLE intruder (id integer)',
    'CREATE FUNCTION public.intruder() RETURNS integer LANGUAGE sql AS $$ SELECT 1 $$',
    'CREATE TRIGGER intruder BEFORE INSERT ON absences FOR EACH ROW EXECUTE FUNCTION history_reject_modification()',
    'CREATE SCHEMA intruder',
    'SET session_replication_role = replica',
    'SET ROLE sustituye_migrator',
    'ALTER ROLE sustituye_app SUPERUSER',
    'TRUNCATE absences',
    'TRUNCATE operations',
    'TRUNCATE assignment_statistics',
    "COPY (SELECT 1) TO PROGRAM 'echo x'",
])
def test_application_role_cannot_alter_the_schema_nor_bypass_protections(clean_db, app_engine, sql):
    denied(app_engine, sql)


@pytest.mark.parametrize('table', ['operations', 'record_changes', 'duty_assignments', 'load_adjustments', 'academic_years', 'timeslots',
                                   'absences', 'hallway_posts', 'assignment_statistics', 'email_logs', 'class_groups', 'classrooms'])
def test_application_role_cannot_delete_history_nor_catalogues(clean_db, app_engine, table):
    denied(app_engine, f'DELETE FROM {table}')


@pytest.mark.parametrize('table', ['operations', 'record_changes', 'load_adjustments', 'email_logs'])
def test_application_role_cannot_update_append_only_tables(clean_db, app_engine, table):
    denied(app_engine, f'UPDATE {table} SET id = id')


@pytest.mark.parametrize('sql', [
    "INSERT INTO academic_years (code, name, starts_on, ends_on, status) VALUES ('x', 'x', '2099-09-01', '2100-08-31', 'PLANNED')",
    'INSERT INTO assignment_statistics (teacher_id, timeslot_id, assignment_count) VALUES (1, 1, 1)',
    'UPDATE assignment_statistics SET assignment_count = 0',
    "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Friday',9,'20:00','21:00')",
])
def test_application_role_cannot_insert_or_delete_outside_its_grants(clean_db, app_engine, sql):
    denied(app_engine, sql)


@pytest.mark.parametrize('sql', [
    "UPDATE absences SET source = 'LEGACY'",
    'UPDATE absences SET academic_year_id = NULL',
    'UPDATE absences SET substitute_teacher_id = NULL',
    'UPDATE absences SET replaces_absence_id = NULL',
    'UPDATE absences SET created_operation_id = NULL',
    "UPDATE absences SET external_ref = 'x'",
    'UPDATE absences SET updated_at = now()',
    "UPDATE hallway_posts SET source = 'GENERATED'",
    'UPDATE hallway_posts SET generated_operation_id = NULL',
    'UPDATE hallway_posts SET generated_at = NULL',
    'UPDATE hallway_posts SET academic_year_id = NULL',
    'UPDATE hallway_posts SET teacher_id = NULL',
    'UPDATE hallway_posts SET weight = 2',
    'INSERT INTO absences (substitute_teacher_id) VALUES (1)',
    'INSERT INTO absences (academic_year_id) VALUES (1)',
    'INSERT INTO hallway_posts (teacher_id) VALUES (1)',
    'INSERT INTO hallway_posts (weight) VALUES (1)',
])
def test_application_role_cannot_write_provenance_or_history_columns(clean_db, app_engine, sql):
    """R-05 (definitive form): neither the provenance columns nor the old columns, a projection
    of the live assignment that only the trigger of duty_assignments writes (015)."""
    denied(app_engine, sql)


def test_columns_set_by_before_triggers_need_no_privilege(school, app_engine):
    """R-06: academic_year_id (trigger) and updated_at (trigger) are written although the
    application role has no privilege on them."""
    slot, teachers = school
    with app_engine.begin() as conn:
        absence = conn.execute(text(
            "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,created_at) "
            "VALUES (:d,:s,:t,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x',now()) RETURNING id"),
            {'d': MONDAY, 's': slot, 't': teachers[0]}).scalar()
        conn.execute(text("UPDATE absences SET task_left = 'y' WHERE id = :id"), {'id': absence})
        updated_at = conn.execute(text('SELECT updated_at FROM absences WHERE id = :id'), {'id': absence}).scalar()
    assert updated_at is not None


# --- Effective privileges of the application role: exactly the matrix of design 6.3 -------------
EXPECTED_TABLE_PRIVILEGES = {
    # table: privileges held at TABLE level (column-level grants are checked separately)
    'absences': {'SELECT'},
    'academic_years': {'SELECT', 'UPDATE'},
    'alembic_version': {'SELECT'},
    'assignment_statistics': {'SELECT'},
    'availability': {'SELECT', 'INSERT', 'UPDATE', 'DELETE'},
    'class_groups': {'SELECT', 'INSERT', 'UPDATE'},
    'classrooms': {'SELECT', 'INSERT', 'UPDATE'},
    'duty_assignments': {'SELECT', 'INSERT', 'UPDATE'},
    'email_logs': {'SELECT', 'INSERT'},
    'hallway_posts': {'SELECT'},
    'idempotency_keys': {'SELECT', 'INSERT', 'UPDATE', 'DELETE'},
    'load_adjustments': {'SELECT', 'INSERT'},
    'operations': {'SELECT', 'INSERT'},
    'record_changes': {'SELECT', 'INSERT'},
    'teachers': {'SELECT', 'INSERT', 'UPDATE', 'DELETE'},
    'timeslots': {'SELECT', 'UPDATE'},
}
EXPECTED_COLUMN_WRITES = {
    ('absences', 'INSERT'): {'date', 'timeslot_id', 'absent_teacher_id', 'class_group_id', 'classroom_id', 'task_left', 'observations', 'created_at',
                             'status', 'source', 'external_ref', 'created_operation_id', 'replaces_absence_id'},
    ('absences', 'UPDATE'): {'date', 'timeslot_id', 'absent_teacher_id', 'class_group_id', 'classroom_id', 'task_left', 'observations',
                             'status', 'cancelled_operation_id'},
    ('hallway_posts', 'INSERT'): {'date', 'timeslot_id', 'post', 'status', 'source', 'generated_operation_id', 'generated_at'},
    ('hallway_posts', 'UPDATE'): {'status'},
}


def orm_insert_columns(model) -> set[str]:
    """Columns a plain ORM INSERT of ``model`` carries: every column except the
    autoincrement primary key and those with a server default (FetchedValue included). The
    ORM sends an explicit NULL for a column with no value and no default (it does not leave
    it out), so each of these needs the INSERT privilege."""
    table = model.__table__
    return {c.name for c in table.columns if c is not table.autoincrement_column and c.server_default is None}


def test_orm_inserts_only_columns_the_application_role_may_insert():
    """No database: the mapped models against the column-level INSERT grants above. It fails
    when a mapped column without a server default is not granted (cause A of 2026-12-08:
    the ORM sent NULL for the provenance columns and PostgreSQL refused every INSERT)."""
    from app.database import Base
    models = {mapper.local_table.name: mapper.class_ for mapper in Base.registry.mappers}
    for (table, privilege), granted in EXPECTED_COLUMN_WRITES.items():
        if privilege != 'INSERT': continue
        sent = orm_insert_columns(models[table])
        assert sent <= granted, (table, sorted(sent - granted))
    # availability has INSERT on the whole table, so no grant would reveal it: its history
    # columns are filled by the trigger and the ORM must leave them out as well.
    history = {'academic_year_id', 'valid_from', 'valid_to'}
    assert not history & orm_insert_columns(models['availability']), sorted(history & orm_insert_columns(models['availability']))


def test_availability_written_by_the_orm_gets_its_history_from_the_trigger(school, app_sessionmaker, clean_db):
    """Leaving the columns out stores the same values as the NULLs sent before: start on the
    Madrid date of the insertion, the year containing it and no end."""
    from app.models import Availability
    slot, teachers = school
    with clean_db.begin() as conn:  # a year that contains today, whatever the date of the run
        year = conn.execute(text("INSERT INTO academic_years (code, name, starts_on, ends_on, status) VALUES ('orm-probe', 'ORM probe', "
                                 "(now() AT TIME ZONE 'Europe/Madrid')::date - 30, (now() AT TIME ZONE 'Europe/Madrid')::date + 30, 'PLANNED') RETURNING id")).scalar()
    with app_sessionmaker() as db:
        row = Availability(teacher_id=teachers[0], timeslot_id=slot, duty_type='GUARD')
        db.add(row); db.flush()
        stored = db.execute(text("SELECT academic_year_id, valid_from = (now() AT TIME ZONE 'Europe/Madrid')::date, valid_to FROM availability WHERE id = :id"),
                            {'id': row.id}).one()
        db.commit()
    assert tuple(stored) == (year, True, None)


def test_application_role_has_exactly_the_privileges_of_the_design(clean_db, app_engine):
    with app_engine.connect() as conn:
        tables = [r[0] for r in conn.execute(text("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                                  "WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY 1"))]
        assert set(tables) == set(EXPECTED_TABLE_PRIVILEGES), 'a table was added: decide its privileges in grants.sql'
        for table in tables:
            held = {p for p in ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER')
                    if conn.execute(text('SELECT has_table_privilege(:t, :p)'), {'t': f'public.{table}', 'p': p}).scalar()}
            assert held == EXPECTED_TABLE_PRIVILEGES[table], table
        for (table, privilege), expected in EXPECTED_COLUMN_WRITES.items():
            columns = {r[0] for r in conn.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"), {'t': table})}
            writable = {c for c in columns if conn.execute(text('SELECT has_column_privilege(:t, :c, :p)'),
                                                             {'t': f'public.{table}', 'c': c, 'p': privilege}).scalar()}
            assert writable == expected, (table, privilege)
        # CASE: PostgreSQL does not promise to evaluate the WHERE conditions in order, and
        # has_sequence_privilege() raises an error on a relation that is not a sequence.
        sequences = {r[0] for r in conn.execute(text(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind = 'S' "
            "AND CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid, 'USAGE') ELSE false END"))}
        assert sequences == {r[0] for r in conn.execute(text("SELECT sequencename FROM pg_sequences WHERE schemaname = 'public'"))} and len(sequences) == len(SEQUENCE_TABLES)
        assert conn.execute(text("SELECT has_table_privilege('public.v_teacher_load', 'SELECT')")).scalar()
        assert not conn.execute(text("SELECT has_table_privilege('public.v_teacher_load', 'INSERT, UPDATE, DELETE')")).scalar()
        assert not conn.execute(text("SELECT has_schema_privilege('public', 'CREATE')")).scalar()
        assert not conn.execute(text("SELECT has_database_privilege(current_database(), 'CREATE')")).scalar()
        assert not conn.execute(text("SELECT has_database_privilege(current_database(), 'TEMPORARY')")).scalar()
        role = conn.execute(text("SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolreplication, rolinherit FROM pg_roles WHERE rolname = current_user")).one()
        assert tuple(role) == (False, False, False, False, False, False)
        assert conn.execute(text("SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = current_user")).scalar() == 0


# --- T9 (step 025) and design 6.3: nextval for the INSERTs and last_value for the version 2
# export, which reads it through pg_sequences. Never setval (UPDATE).
SEQUENCE_TABLES = ('timeslots', 'academic_years', 'operations', 'record_changes', 'duty_assignments', 'load_adjustments',
                   'teachers', 'class_groups', 'classrooms', 'availability', 'absences', 'hallway_posts', 'email_logs', 'idempotency_keys')


def _sequence_privileges(conn, table):
    sequence = conn.execute(text("SELECT pg_get_serial_sequence(:t, 'id')"), {'t': f'public.{table}'}).scalar()
    assert sequence, table
    return sequence, {p: conn.execute(text('SELECT has_sequence_privilege(:s, :p)'), {'s': sequence, 'p': p}).scalar()
                      for p in ('SELECT', 'USAGE', 'UPDATE')}


def test_application_role_uses_and_reads_every_sequence_but_cannot_set_it(clean_db, app_engine):
    with app_engine.connect() as conn:
        for table in SEQUENCE_TABLES:
            sequence, held = _sequence_privileges(conn, table)
            assert held == {'SELECT': True, 'USAGE': True, 'UPDATE': False}, sequence
    denied(app_engine, "SELECT setval(pg_get_serial_sequence('public.operations', 'id'), 1000)")


def test_every_security_definer_function_is_closed(clean_db, app_engine):
    """Design 6.3 and 6.4: owned by the migrations role, with a fixed search_path and executable by
    nobody else; only the triggers reach them."""
    with clean_db.connect() as conn:
        found = conn.execute(text("SELECT p.oid, p.proname, pg_get_userbyid(p.proowner), p.proconfig FROM pg_proc p "
                                  "WHERE p.pronamespace = 'public'::regnamespace AND p.prosecdef")).all()
        assert {f[1] for f in found} == {'project_assignment'}
        for oid, name, owner, config in found:
            assert (owner, config) == ('sustituye_migrator', ['search_path=pg_catalog, public']), name
            for role in ('sustituye_app', 'sustituye_diag', 'sustituye_backup'):
                assert not conn.execute(text("SELECT has_function_privilege(:r, CAST(:o AS oid), 'EXECUTE')"), {'r': role, 'o': oid}).scalar(), (name, role)


def test_application_role_owns_nothing(clean_db, app_engine):
    with app_engine.connect() as conn:
        owned = conn.execute(text(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relowner = "
            "(SELECT oid FROM pg_roles WHERE rolname = current_user)")).scalar()
        functions = conn.execute(text("SELECT count(*) FROM pg_proc WHERE proowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)")).scalar()
    assert (owned, functions) == (0, 0)


# --- test 4: the migrations role performs the planned schema changes ---------------------------
def test_migrations_role_is_not_superuser_and_owns_the_schema(clean_db):
    with clean_db.connect() as conn:
        assert conn.execute(text('SELECT current_user')).scalar() == 'sustituye_migrator'
        assert tuple(conn.execute(text('SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls FROM pg_roles WHERE rolname = current_user')).one()) == (False,) * 4
        not_owned = conn.execute(text(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r','S','v') "
            "AND pg_get_userbyid(c.relowner) <> 'sustituye_migrator'")).scalar()
        assert not_owned == 0
        assert conn.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'")).scalar() == 'sustituye_migrator'
        # The queries above autobegan a transaction: end it before begin(). The DDL probe is
        # rolled back explicitly: leaving the block normally would COMMIT it, and an error
        # inside the block rolls it back as well.
        conn.rollback()
        with conn.begin() as probe:
            conn.execute(text('CREATE TABLE ddl_probe (id integer)')); conn.execute(text('ALTER TABLE ddl_probe ADD COLUMN x text'))
            conn.execute(text('DROP TABLE ddl_probe'))
            probe.rollback()
        # It cannot become superuser nor bypass the triggers with replication mode.
        with pytest.raises(DBAPIError) as error:
            with conn.begin(): conn.execute(text('SET session_replication_role = replica'))
        assert sqlstate(error.value) == DENIED


def test_migrations_role_downgrades_and_upgrades_012(clean_db, app_engine):
    run_alembic('downgrade', '011_temporal_guards')
    try:
        with clean_db.connect() as conn:
            assert conn.execute(text("SELECT to_regclass('public.idempotency_keys')")).scalar() is None
            assert conn.execute(text('SELECT version_num FROM alembic_version')).scalar() == '011_temporal_guards'
    finally:
        run_alembic('upgrade', 'head')
    with app_engine.begin() as conn:
        key_id = conn.execute(text("INSERT INTO idempotency_keys (actor_scope, route, key, request_hash) VALUES ('S','R','downgrade-probe-0001',:h) RETURNING id"),
                              {'h': 'd' * 64}).scalar()
        conn.execute(text("UPDATE idempotency_keys SET response_status = 201, response_body = '{}', completed_at = now() WHERE id = :id"), {'id': key_id})
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_alembic('downgrade', '011_temporal_guards')
    assert 'idempotency_keys is not empty' in error.value.stderr
    with clean_db.connect() as conn:  # nothing was dropped: the downgrades of 014 and 013 ran in the same transaction and were undone too
        assert conn.execute(text('SELECT version_num FROM alembic_version')).scalar() == '015_projection_and_ledgers'
        assert conn.execute(text("SELECT count(*) FROM pg_constraint WHERE conname = 'ck_timeslots_weekday'")).scalar() == 1
        assert conn.execute(text('SELECT count(*) FROM idempotency_keys')).scalar() == 1


# --- test 5: the diagnostics role cannot modify data nor read personal data ---------------------
@pytest.mark.parametrize('sql', [
    "INSERT INTO teachers (first_name,last_name,email) VALUES ('x','y','z@x.test')",
    "UPDATE absences SET task_left = 'x'",
    'DELETE FROM availability',
    "INSERT INTO operations (kind, actor_type) VALUES ('X', 'SYSTEM')",
    'TRUNCATE email_logs',
    'CREATE TABLE intruder (id integer)',
])
def test_diagnostics_role_cannot_modify_even_after_leaving_read_only_mode(clean_db, diag_engine, sql):
    """default_transaction_read_only is only a safety net: the barrier is the privileges."""
    with diag_engine.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin():
                conn.execute(text('SET LOCAL transaction_read_only = off'))
                conn.execute(text(sql))
        assert sqlstate(error.value) == DENIED, error.value.orig


@pytest.mark.parametrize('sql', ['SELECT password_hash FROM teachers', 'SELECT email FROM teachers', 'SELECT * FROM teachers',
                                 'SELECT recipient_email FROM email_logs', 'SELECT error_message FROM email_logs'])
def test_diagnostics_role_cannot_read_personal_data(clean_db, diag_engine, sql):
    denied(diag_engine, sql)


def test_diagnostics_role_reads_the_rest_and_is_bounded(clean_db, diag_engine):
    with diag_engine.connect() as conn:
        conn.execute(text('SELECT id, first_name, last_name, active, duty_weight FROM teachers')).all()
        conn.execute(text('SELECT id, subject, sent_at, status FROM email_logs')).all()
        for table in ('absences', 'hallway_posts', 'operations', 'duty_assignments', 'idempotency_keys', 'alembic_version'):
            conn.execute(text(f'SELECT * FROM {table}')).all()
        assert conn.execute(text('SHOW default_transaction_read_only')).scalar() == 'on'
        assert conn.execute(text('SHOW statement_timeout')).scalar() == '1min'
        assert conn.execute(text("SELECT rolconnlimit FROM pg_roles WHERE rolname = current_user")).scalar() == 2


def test_history_check_runs_with_the_diagnostics_role(clean_db):
    with clean_db.begin() as conn:  # prepared by the migrations role: the active year 010 creates
        conn.execute(text("INSERT INTO academic_years (code, name, starts_on, ends_on, status, is_legacy, activated_at) "
                          "VALUES ('2026-2027', 'Curso 2026-2027', '2026-09-01', '2027-08-31', 'ACTIVE', false, now())"))
    done = subprocess.run([sys.executable, '-m', 'app.history_check'], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=120,
                          env={**os.environ, 'DATABASE_URL': role_url('sustituye_diag')})
    assert 'permission denied' not in (done.stdout + done.stderr)
    assert done.returncode == 0, done.stdout + done.stderr


# --- test 6: the backup role reads everything and writes nothing --------------------------------
def test_backup_role_reads_everything_and_writes_nothing(school, backup_engine):
    with backup_engine.connect() as conn:
        assert tuple(conn.execute(text('SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls FROM pg_roles WHERE rolname = current_user')).one()) == (False,) * 4
        assert conn.execute(text("SELECT pg_has_role(current_user, 'pg_read_all_data', 'MEMBER')")).scalar()
        assert not conn.execute(text("SELECT pg_has_role(current_user, 'pg_write_all_data', 'MEMBER')")).scalar()
        conn.execute(text('SELECT password_hash, email FROM teachers')).all()  # full read, hashes included
    for sql in ("INSERT INTO class_groups (name) VALUES ('x')", 'DELETE FROM teachers', 'TRUNCATE absences', 'CREATE TABLE intruder (id integer)'):
        denied(backup_engine, sql)


def _pg_dump():
    candidate = Path(os.getenv('PG_BIN_DIR', '')) / ('pg_dump.exe' if os.name == 'nt' else 'pg_dump')
    return str(candidate) if os.getenv('PG_BIN_DIR') and candidate.exists() else shutil.which('pg_dump')


@pytest.mark.skipif(not _pg_dump(), reason='pg_dump not available (set PG_BIN_DIR)')
def test_pg_dump_with_the_backup_role_is_complete(school, tmp_path):
    from sqlalchemy.engine import make_url
    url = make_url(role_url('sustituye_backup'))
    target = tmp_path / 'backup.dump'
    done = subprocess.run([_pg_dump(), '-h', url.host, '-p', str(url.port), '-U', url.username, '-d', url.database, '-Fc', '--no-password',
                           '-f', str(target)], capture_output=True, text=True, timeout=300, env={**os.environ, 'PGPASSWORD': url.password})
    assert done.returncode == 0, done.stderr
    listing = subprocess.run([_pg_dump().replace('pg_dump', 'pg_restore'), '--list', str(target)], capture_output=True, text=True, timeout=60)
    assert listing.returncode == 0, listing.stderr
    for table in ('absences', 'teachers', 'duty_assignments', 'idempotency_keys', 'alembic_version'):
        assert f'TABLE DATA public {table} ' in listing.stdout, table

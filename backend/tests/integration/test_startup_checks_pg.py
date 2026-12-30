"""API startup on a real PostgreSQL 16 (design v3, 6.7, 9.1, R-08, SEED-01; Phase 1C.0a).

Starts the REAL server (``python -m uvicorn app.main:app``, the container command) as a
subprocess with each role and checks that it starts only with the application role at
the expected revision, that a refusal exits non-zero with a clear message that never
contains a password, and that starting writes nothing.
"""
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from app.core import startup_checks
from .conftest import BACKEND_DIR, TEST_DATABASE_URL, _PASSWORDS, role_url, run_alembic

STARTED = 'Application startup complete'
# Not a real secret: only long enough for check 7, which start_api triggers (production).
JWT_TEST_VALUE = 'startup-test-only-not-a-real-secret-0001'


def free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0)); return s.getsockname()[1]


def start_api(database_url: str, timeout: float = 60.0):
    """Returns (started, returncode, output). Stops the server if it started."""
    port = free_port()
    env = {**os.environ, 'DATABASE_URL': database_url, 'SUSTITUYE_ENV': 'production', 'JWT_SECRET': JWT_TEST_VALUE}
    process = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', str(port)],
                               cwd=BACKEND_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
    output, started, deadline = [], False, time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            line = process.stdout.readline()
            if line: output.append(line)
            if STARTED in line:
                started = True
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/openapi.json', timeout=10) as response:
                    assert response.status == 200
                break
            if not line and process.poll() is not None: break
    finally:
        if process.poll() is None:
            process.terminate()
            try: process.wait(15)
            except subprocess.TimeoutExpired: process.kill(); process.wait(15)
        rest = process.stdout.read() if process.stdout else ''
        output.append(rest or '')
    return started, process.returncode, ''.join(output)


def no_secret_in(output: str):
    secrets = list(_PASSWORDS.values())
    from sqlalchemy.engine import make_url
    secrets.append(make_url(TEST_DATABASE_URL).password or '')
    leaked = any(bool(s) and s in output for s in secrets)  # a boolean: a failure never shows the secret
    assert leaked is False, 'a password appears in the startup output'


def table_counts(engine) -> dict:
    with engine.connect() as conn:
        tables = [r[0] for r in conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"))]
        return {t: conn.execute(text(f'SELECT count(*) FROM {t}')).scalar() for t in tables}


# test 1 + SEED-01 ------------------------------------------------------------------------
def test_api_starts_with_the_application_role_and_writes_nothing(clean_db):
    before = table_counts(clean_db)
    started, _, output = start_api(role_url('sustituye_app'))
    assert started, output
    assert 'Startup checks passed' in output or STARTED in output
    assert table_counts(clean_db) == before  # neither migrations nor seed ran
    no_secret_in(output)


# test 2 / R-08 -----------------------------------------------------------------------------
@pytest.mark.parametrize('role,expected', [
    (None, '[2] El rol'),                    # bootstrap superuser
    ('sustituye_migrator', '[3] El rol'),    # owner of the schema and tables
])
def test_api_refuses_to_start_with_a_privileged_role(clean_db, role, expected):
    url = TEST_DATABASE_URL if role is None else role_url(role)
    started, returncode, output = start_api(url)
    assert not started and returncode not in (0, None), output
    assert 'La API no arranca' in output and expected in output, output
    no_secret_in(output)


def test_api_refuses_to_start_on_another_revision(clean_db):
    run_alembic('downgrade', '011_temporal_guards')
    try:
        started, returncode, output = start_api(role_url('sustituye_app'))
    finally:
        run_alembic('upgrade', 'head')
    assert not started and returncode not in (0, None), output
    assert '[1] La base está en la revisión 011_temporal_guards' in output, output
    no_secret_in(output)


def test_api_refuses_to_start_with_a_wrong_password(clean_db):
    from sqlalchemy.engine import make_url
    url = make_url(role_url('sustituye_app')).set(password='definitely-wrong-password').render_as_string(hide_password=False)
    started, returncode, output = start_api(url)
    assert not started and returncode not in (0, None)
    assert '[0] No se puede conectar' in output and 'definitely-wrong-password' not in output, output


# Each check, directly, with the real roles ---------------------------------------------------
def problems_for(url: str):
    engine = create_engine(url, poolclass=NullPool)
    try: return startup_checks.collect_problems(engine)
    finally: engine.dispose()


def test_checks_pass_for_the_application_role(clean_db):
    problems = problems_for(role_url('sustituye_app'))  # assigned first: a failure never shows the URL
    assert problems == []


def test_checks_flag_every_privilege_of_the_superuser(clean_db):
    problems = '\n'.join(problems_for(TEST_DATABASE_URL))
    assert 'SUPERUSER' in problems and 'CREATEROLE' in problems and 'CREATEDB' in problems


def test_checks_flag_ownership_and_ddl_privileges_of_the_migrations_role(clean_db):
    problems = '\n'.join(problems_for(role_url('sustituye_migrator')))
    assert '[3]' in problems and 'esquema public' in problems and 'más' in problems  # dozens of owned objects
    assert '[4]' in problems and 'TRUNCATE' in problems


def test_checks_flag_a_role_that_inherits_from_another(clean_db):
    """An application role granted membership of the migrations role is refused even if
    it owns nothing itself (check 2)."""
    from .conftest import admin_engine
    with admin_engine().begin() as conn:
        conn.execute(text('GRANT sustituye_diag TO sustituye_app'))
    try:
        problems = '\n'.join(problems_for(role_url('sustituye_app')))
        assert '[2]' in problems and 'sustituye_diag' in problems
    finally:
        with admin_engine().begin() as conn:
            conn.execute(text('REVOKE sustituye_diag FROM sustituye_app'))


def test_checks_flag_an_extra_truncate_grant(clean_db):
    with clean_db.begin() as conn:  # the owner grants it by mistake
        conn.execute(text('GRANT TRUNCATE ON email_logs TO sustituye_app'))
    try:
        problems = '\n'.join(problems_for(role_url('sustituye_app')))
        assert '[4]' in problems and 'email_logs: TRUNCATE' in problems
    finally:
        with clean_db.begin() as conn:
            conn.execute(text('REVOKE TRUNCATE ON email_logs FROM sustituye_app'))


# Check 5: the privileges are exactly those of design 6.3 (Phase 1C.2) ---------------------------
@pytest.mark.parametrize('statement, expected', [
    ('GRANT UPDATE (substitute_teacher_id) ON absences TO sustituye_app', 'UPDATE en absences.substitute_teacher_id'),
    ('GRANT UPDATE (teacher_id) ON hallway_posts TO sustituye_app', 'UPDATE en hallway_posts.teacher_id'),
    ('GRANT INSERT ON absences TO sustituye_app', 'INSERT en absences'),
    ('GRANT DELETE ON absences TO sustituye_app', 'DELETE en absences'),
    ('GRANT UPDATE ON assignment_statistics TO sustituye_app', 'UPDATE en assignment_statistics'),
    ('GRANT UPDATE ON record_changes TO sustituye_app', 'UPDATE en record_changes'),
    ('GRANT UPDATE ON SEQUENCE operations_id_seq TO sustituye_app', 'UPDATE en operations_id_seq'),
    ('GRANT EXECUTE ON FUNCTION project_assignment() TO PUBLIC', 'EXECUTE en project_assignment()'),  # as pg_restore without privileges leaves it
    ('GRANT DELETE ON operations TO PUBLIC', 'DELETE en operations'),  # effective, whoever it was granted to
])
def test_one_privilege_too_many_of_each_kind_is_refused(clean_db, statement, expected):
    from .conftest import apply_grants
    try:
        with clean_db.begin() as conn: conn.execute(text(statement))
        problems = problems_for(role_url('sustituye_app'))
        assert len(problems) == 1 and problems[0].startswith('[5]') and 'le sobran' in problems[0] and expected in problems[0], problems
    finally:
        with clean_db.begin() as conn: conn.execute(text(statement.replace('GRANT', 'REVOKE').replace(' TO ', ' FROM ')))
        apply_grants()
    assert problems_for(role_url('sustituye_app')) == []


def test_a_missing_privilege_is_refused_too(clean_db):
    from .conftest import apply_grants
    try:
        with clean_db.begin() as conn: conn.execute(text('REVOKE SELECT ON v_teacher_load FROM sustituye_app'))
        problems = problems_for(role_url('sustituye_app'))
        assert len(problems) == 1 and problems[0].startswith('[5]') and 'le faltan' in problems[0] and 'v_teacher_load' in problems[0], problems
    finally: apply_grants()


def test_the_diagnostics_role_finds_the_same_differences_with_history_check(clean_db):
    """Design 6.7: the same check is an INTEGRITY check of history_check."""
    from .conftest import apply_grants
    def check():
        return subprocess.run([sys.executable, '-m', 'app.history_check'], cwd=BACKEND_DIR, capture_output=True, text=True, encoding='utf-8', timeout=120,
                              env={**os.environ, 'DATABASE_URL': role_url('sustituye_diag'), 'PYTHONIOENCODING': 'utf-8'})
    with clean_db.begin() as conn:
        conn.execute(text("INSERT INTO academic_years (code, name, starts_on, ends_on, status, is_legacy, activated_at) "
                          "VALUES ('2026-2027', 'Curso 2026-2027', '2026-09-01', '2027-08-31', 'ACTIVE', false, now())"))
    assert check().returncode == 0
    try:
        with clean_db.begin() as conn: conn.execute(text('GRANT UPDATE (substitute_teacher_id) ON absences TO sustituye_app'))
        done = check()
        assert done.returncode == 1 and 'privileges of sustituye_app' in done.stdout and 'absences.substitute_teacher_id' in done.stdout, done.stdout + done.stderr
    finally:
        with clean_db.begin() as conn: conn.execute(text('REVOKE UPDATE (substitute_teacher_id) ON absences FROM sustituye_app'))
        apply_grants()

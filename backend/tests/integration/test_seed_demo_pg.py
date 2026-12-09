"""Demo seed on a real PostgreSQL 16 (design v3, 9.2, SEED-02; Phase 1C.0a), run as the
real CLI (``python -m app.devtools.seed_demo``) in a subprocess."""
import os
import subprocess
import sys

from sqlalchemy import text

from .conftest import BACKEND_DIR, _PASSWORDS, role_url


def seed(role: str, *args: str, environment='test'):
    # UTF-8 on both ends: the messages are Spanish ('no está vacía'), and on Windows the child
    # would otherwise write its stderr in the console code page (cp1252) while the parent
    # decodes with its own locale encoding.
    env = {**os.environ, 'DATABASE_URL': role_url(role), 'SUSTITUYE_ENV': environment, 'PYTHONIOENCODING': 'utf-8'}
    return subprocess.run([sys.executable, '-m', 'app.devtools.seed_demo', *args], cwd=BACKEND_DIR, env=env,
                          capture_output=True, text=True, encoding='utf-8', timeout=120)


def counts(engine):
    with engine.connect() as conn:
        return {t: conn.execute(text(f'SELECT count(*) FROM {t}')).scalar()
                for t in ('teachers', 'timeslots', 'availability', 'class_groups', 'classrooms', 'operations', 'record_changes')}


def test_seed_with_every_barrier_then_refuses_a_second_time(clean_db):
    done = seed('sustituye_migrator', '--confirm-demo-data')
    assert done.returncode == 0, done.stderr
    after = counts(clean_db)
    assert after['teachers'] == 20 and after['timeslots'] == 35 and after['operations'] == 1
    assert after['record_changes'] == after['availability'] > 0  # the deferred entity check passed at COMMIT
    with clean_db.connect() as conn:
        assert tuple(conn.execute(text('SELECT kind, actor_type FROM operations')).one()) == ('DEMO_SEED', 'SYSTEM')
    again = seed('sustituye_migrator', '--confirm-demo-data')
    assert again.returncode == 2 and 'no está vacía' in again.stderr
    assert counts(clean_db) == after


def test_seed_refuses_without_confirmation_or_outside_development(clean_db):
    before = counts(clean_db)
    for done in (seed('sustituye_migrator'), seed('sustituye_migrator', '--confirm-demo-data', environment='production')):
        assert done.returncode == 2, done.stderr
        assert 'RECHAZADA' in done.stderr
    assert counts(clean_db) == before


def test_seed_never_completes_a_database_with_real_data(clean_db):
    with clean_db.begin() as conn:
        conn.execute(text("INSERT INTO teachers (first_name,last_name,email,active) VALUES ('Real','Person','real@x.test',true)"))
    before = counts(clean_db)
    done = seed('sustituye_migrator', '--confirm-demo-data')
    assert done.returncode == 2 and 'teachers' in done.stderr
    assert counts(clean_db) == before


def test_application_role_cannot_run_the_seed(clean_db):
    """The seed needs to create sessions and lock tables: the application role has neither
    privilege, so it fails (exit 1) and writes nothing."""
    before = counts(clean_db)
    done = seed('sustituye_app', '--confirm-demo-data')
    assert done.returncode == 1 and '42501' in done.stderr, done.stderr
    assert counts(clean_db) == before
    password_printed = _PASSWORDS['sustituye_app'] in done.stderr + done.stdout
    assert password_printed is False, 'the application role password appears in the seed output'  # boolean only

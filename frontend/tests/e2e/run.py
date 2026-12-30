"""End-to-end test: the real browser, the built frontend, the real API and a real PostgreSQL.

    python frontend/tests/e2e/run.py            (with the Python of the backend tests)

Two suites: journey.spec.ts, the journey of an administrator with what is new, and
regression.spec.ts, one test for each feature of the version before the permanent history.
An argument chooses one of them (``run.py regression``).

It needs the same variables as the integration tests (backend/tests/integration/conftest.py:
TEST_DATABASE_URL, TEST_DATABASE_PASSWORD_FILE, TEST_EXPECTED_*), which name a disposable cluster
whose identity is verified before anything is written. In it, this script creates the database
sustituye_e2e with synthetic data, and drops it at the end whatever happens. The API and the
frontend listen on free ports of 127.0.0.1, with the mail server and the sync service of fakes.py
and without the public key of the backups. Nothing here reads .env."""
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time as clock
import urllib.error
import urllib.request
from datetime import date, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BACKEND, FRONTEND = ROOT / 'backend', ROOT / 'frontend'
sys.path.insert(0, str(BACKEND))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from tests.integration import conftest as pg  # noqa: E402  (takes the TEST_* variables out of the environment)
import fakes  # noqa: E402  (of this folder)

DATABASE = 'sustituye_e2e'
WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')
# What a process of Windows or Linux needs to start; no secret and no configuration of the app.
SYSTEM = ('PATH', 'PATHEXT', 'SYSTEMROOT', 'SYSTEMDRIVE', 'COMSPEC', 'TEMP', 'TMP', 'HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA',
          'PLAYWRIGHT_BROWSERS_PATH')


def drop_database(server) -> None:
    with server.connect() as connection: connection.execute(text(f'DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)'))


def seed() -> None:
    """Three teachers, one session a day and two people on duty in it, in the year of the journey."""
    from app.core.clock import now_utc, today_local
    from app.models import AcademicYear, Availability, Teacher, TimeSlot
    used = today_local() + timedelta(days=1)  # the first school day after today, as in the journey
    while used.weekday() > 4: used += timedelta(days=1)
    first = used.year - (used.month < 9)
    last = max(date(first + 1, 8, 31), used + timedelta(days=40))  # regression.spec.ts goes on for some weeks
    engine = create_engine(pg.migrator_url(), hide_parameters=True)
    with Session(engine) as db:
        db.add(AcademicYear(code=f'{first}-{first + 1}', name='Curso sintético', starts_on=date(first, 9, 1), ends_on=last,
                            status='ACTIVE', is_legacy=False, activated_at=now_utc()))
        slots = [TimeSlot(weekday=day, period_number=1, start_time=time(8, 25), end_time=time(9, 20)) for day in WEEKDAYS]
        people = [Teacher(first_name=name, last_name='Sintético', email=f'{name.lower()}@example.test', active=True) for name in ('Ausente', 'Primera', 'Segunda')]
        db.add_all(slots + people); db.flush()
        db.add_all([Availability(teacher_id=t.id, timeslot_id=s.id, duty_type='GUARD') for t in people[1:] for s in slots])
        db.commit()
        db.execute(text((Path(__file__).parent / 'regression.sql').read_text(encoding='utf-8')))
        db.commit()
    engine.dispose()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def wait_for(url: str, process: subprocess.Popen) -> None:
    for _ in range(120):
        if process.poll() is not None: raise SystemExit(f'the process of {url} ended with code {process.returncode}')
        try:
            with urllib.request.urlopen(url, timeout=2): return
        except urllib.error.HTTPError: return  # it answers, although nobody has logged in
        except OSError: clock.sleep(0.5)
    raise SystemExit(f'{url} does not answer')


def main() -> int:
    if not pg.TEST_DATABASE_URL: raise SystemExit('TEST_DATABASE_URL and its companions are required; see the documentation of this file')
    server = pg.superuser_engine(isolation_level='AUTOCOMMIT')  # bound to the maintenance database
    system = {name: os.environ[name] for name in SYSTEM if name in os.environ}
    api_port, web_port, mail_port, sync_port = (free_port() for _ in range(4))
    account = {'E2E_ADMIN_EMAIL': 'e2e-admin@example.test', 'E2E_ADMIN_PASSWORD': secrets.token_urlsafe(24)}
    started = []
    with tempfile.TemporaryDirectory(prefix='sustituye-e2e-') as folder:
        try:
            drop_database(server)
            with server.connect() as connection: connection.execute(text(f'CREATE DATABASE {DATABASE}'))
            pg.TEST_DATABASE_URL = make_url(pg.TEST_DATABASE_URL).set(database=DATABASE).render_as_string(hide_password=False)
            pg.prepare_roles(); pg.reset_schema(pg.admin_engine()); pg.run_alembic('upgrade', 'head')
            pg.truncate_all()  # the migrations leave an academic year of their own
            seed()

            node, vite = 'node', str(FRONTEND / 'node_modules' / 'vite' / 'bin' / 'vite.js')
            web = {**system, 'E2E_API': f'http://127.0.0.1:{api_port}', 'E2E_WEB': f'http://127.0.0.1:{web_port}', 'E2E_DIST': str(Path(folder) / 'dist'),
                   'E2E_RESULTS': str(Path(folder) / 'results'), **account}
            if 'E2E_SHOTS' in os.environ: web['E2E_SHOTS'] = os.environ['E2E_SHOTS']
            config = ['--config', 'tests/e2e/vite.config.ts']
            fakes.start(mail_port, sync_port)
            subprocess.run([node, vite, 'build', *config, '--logLevel', 'error'], cwd=FRONTEND, env=web, check=True)
            api = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', str(api_port), '--log-level', 'warning'],
                                   cwd=BACKEND, env={**system, 'DATABASE_URL': pg.role_url('sustituye_app'), 'JWT_SECRET': secrets.token_urlsafe(48),
                                                     'ADMIN_EMAIL': account['E2E_ADMIN_EMAIL'], 'ADMIN_PASSWORD': account['E2E_ADMIN_PASSWORD'],
                                                     'SMTP_HOST': '127.0.0.1', 'SMTP_PORT': str(mail_port), 'SMTP_USE_TLS': 'false',
                                                     'SMTP_FROM': 'sustituye@example.test', 'SYNC_SERVICE_URL': f'http://127.0.0.1:{sync_port}',
                                                     'SUSTITUYE_ENV': 'test', 'PYTHONDONTWRITEBYTECODE': '1'})
            started.append(api)
            preview = subprocess.Popen([node, vite, 'preview', *config, '--host', '127.0.0.1', '--port', str(web_port), '--strictPort'],
                                       cwd=FRONTEND, env=web, stdout=subprocess.DEVNULL)
            started.append(preview)
            wait_for(f'http://127.0.0.1:{api_port}/auth/me', api); wait_for(f'http://127.0.0.1:{web_port}/', preview)
            return subprocess.run([node, str(FRONTEND / 'node_modules' / '@playwright' / 'test' / 'cli.js'), 'test', '-c', 'tests/e2e/playwright.config.ts',
                                   *sys.argv[1:]], cwd=FRONTEND, env=web).returncode
        finally:
            for process in started: process.terminate(); process.wait(30)
            drop_database(server)


if __name__ == '__main__': raise SystemExit(main())

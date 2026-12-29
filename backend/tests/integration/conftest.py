"""Integration tests against a real PostgreSQL 16, with the REAL roles (Phase 1C.0a).

They run only when TEST_DATABASE_URL points at a disposable test database; otherwise the
whole package is skipped, so the fast SQLite suite keeps working on its own.

Safety: the URL must name a database ending in ``_test`` and must not be the production
database of docker-compose.yml. The schema is dropped and rebuilt with Alembic, so these
tests must never be pointed at real data. With TEST_DATABASE_URL, the expected identity of
the cluster is mandatory (TEST_EXPECTED_SYSTEM_IDENTIFIER, TEST_EXPECTED_DATA_DIRECTORY):
EVERY superuser connection, which is what drops schemas, truncates, drops databases and sets
role passwords, first checks that it reached that cluster (``superuser_engine``).

Roles (design v3, 6.2; ops/roles):
* TEST_DATABASE_URL is the cluster's BOOTSTRAP SUPERUSER. It is used ONLY to prepare and
  clean the environment: create the roles (ops/roles/create_roles.sql) and set random
  per-run passwords, rebuild the schema owned by sustituye_migrator, empty the tables
  between tests (TRUNCATE with session_replication_role = replica), and insert
  deliberately inconsistent LEGACY rows that the triggers would refuse (``admin_engine``).
* sustituye_migrator runs every migration (the real Alembic CLI) and applies
  ops/roles/grants.sql; ``pg_engine`` / ``pg_sessionmaker`` connect with it. It is the
  schema owner, NOT a superuser: the history triggers fire for it, so the 1B raw-SQL tests
  of triggers and constraints keep their meaning, and it prepares fixture data the
  application role may not write (sessions, history rows).
* sustituye_app serves every API request in these tests (``pg_client``) and is what the
  role/idempotency tests use (``app_engine`` / ``app_sessionmaker``).
* sustituye_diag and sustituye_backup are exercised in test_roles_pg.py.
"""
import os
import secrets
import subprocess
import sys
from functools import lru_cache
from pathlib import Path, PureWindowsPath

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

# Ephemeral JWT secret, new on every run, so a token signed during the tests is worthless
# outside it. Set before anything imports the application: app/auth.py reads JWT_SECRET
# once, at import time. None of the imports above loads the application, and pytest loads
# this conftest before importing any test module of this folder.
os.environ['JWT_SECRET'] = secrets.token_urlsafe(32)

BACKEND_DIR = Path(__file__).resolve().parents[2]
ROLES_DIR = BACKEND_DIR.parent / 'ops' / 'roles'
# These variables are REMOVED from this process's environment as soon as they are read, so
# no subprocess started by the tests (alembic, uvicorn, seed, history_check, pg_dump)
# inherits the superuser URL or the path of its password. With TEST_DATABASE_PASSWORD_FILE
# the password never travels in the environment at all (it is read from that file here).
TEST_DATABASE_URL = os.environ.pop('TEST_DATABASE_URL', '')
_PASSWORD_FILE = os.environ.pop('TEST_DATABASE_PASSWORD_FILE', '')
_EXPECTED_SYSTEM_IDENTIFIER = os.environ.pop('TEST_EXPECTED_SYSTEM_IDENTIFIER', '').strip()
_EXPECTED_DATA_DIRECTORY = os.environ.pop('TEST_EXPECTED_DATA_DIRECTORY', '').strip()
ROLES = ('sustituye_migrator', 'sustituye_app', 'sustituye_diag', 'sustituye_backup')

if not TEST_DATABASE_URL:
    # Nothing in this folder is collected without a test database.
    collect_ignore_glob = ['test_*.py']
else:
    _url = make_url(TEST_DATABASE_URL)
    if _PASSWORD_FILE:
        _url = _url.set(password=Path(_PASSWORD_FILE).read_text(encoding='ascii').strip())
        TEST_DATABASE_URL = _url.render_as_string(hide_password=False)
    if not _url.get_backend_name().startswith('postgresql'):
        raise pytest.UsageError('TEST_DATABASE_URL must be a PostgreSQL URL')
    if not (_url.database or '').endswith('_test') or _url.database == 'substitutions' or _url.host == 'db':
        raise pytest.UsageError(f'Refusing to run destructive tests against database {_url.database!r} on {_url.host!r}: '
                                'use a dedicated database whose name ends in "_test"')
    if not (_EXPECTED_SYSTEM_IDENTIFIER and _EXPECTED_DATA_DIRECTORY):
        raise pytest.UsageError('TEST_EXPECTED_SYSTEM_IDENTIFIER and TEST_EXPECTED_DATA_DIRECTORY are required with '
                                'TEST_DATABASE_URL: every superuser connection verifies the identity of the cluster')

# Random passwords for this run only; never printed.
_PASSWORDS = {role: secrets.token_urlsafe(24) for role in ROLES}


def role_url(role: str) -> str:
    """URL of the test database for one of the Sustituye roles (password of this run)."""
    return make_url(TEST_DATABASE_URL).set(username=role, password=_PASSWORDS[role]).render_as_string(hide_password=False)


def migrator_url() -> str:
    return role_url('sustituye_migrator')


class ClusterIdentityError(RuntimeError):
    """The server reached is not the expected test cluster. Never carries a URL or a password."""


def _normalized_directory(path: str) -> str:
    # Same normalisation as verify_cluster.norm in the session runner.
    return str(PureWindowsPath(path)).rstrip('\\').lower()


_IDENTITY_SQL = ("SELECT (SELECT system_identifier::text FROM pg_control_system()), current_setting('data_directory'), "
                 "current_setting('port'), host(inet_server_addr())")


def _verify_cluster_identity(dbapi_connection, _connection_record) -> None:
    """``connect`` listener of every superuser engine: runs on each NEW DBAPI connection,
    before SQLAlchemy hands it to any caller. With NullPool, that is the very connection
    that then runs DROP SCHEMA / TRUNCATE / DROP DATABASE / ALTER ROLE."""
    try:
        with dbapi_connection.cursor() as cursor:
            cursor.execute(_IDENTITY_SQL)
            system_identifier, data_directory, port, server_address = cursor.fetchone()
        if not dbapi_connection.autocommit:
            dbapi_connection.rollback()  # leave it idle: AUTOCOMMIT engines switch mode afterwards
    except Exception as error:
        dbapi_connection.close()
        raise ClusterIdentityError(f'cluster identity query failed ({type(error).__name__}, '
                                   f'SQLSTATE {getattr(error, "sqlstate", None)})') from None
    expected = make_url(TEST_DATABASE_URL)
    mismatches = [name for name, ok in (
        ('system_identifier', system_identifier == _EXPECTED_SYSTEM_IDENTIFIER),
        ('data_directory', _normalized_directory(data_directory) == _normalized_directory(_EXPECTED_DATA_DIRECTORY)),
        ('port', port == str(expected.port or 5432)),
        ('server_address', server_address == expected.host),
    ) if not ok]
    if mismatches:
        dbapi_connection.close()
        raise ClusterIdentityError('the server reached is not the expected test cluster (mismatch: '
                                   + ', '.join(mismatches) + '); nothing was executed on it')


def superuser_engine(database: str | None = None, **kw):
    """The ONLY way to connect as the bootstrap superuser: NullPool (every use is a new
    connection, verified by ``_verify_cluster_identity``) and hidden SQL parameters."""
    url = make_url(TEST_DATABASE_URL)
    if database is not None:
        url = url.set(database=database)
    engine = create_engine(url, future=True, poolclass=NullPool, hide_parameters=True, **kw)
    event.listen(engine, 'connect', _verify_cluster_identity)
    return engine


@lru_cache(maxsize=None)
def admin_engine():
    """Bootstrap superuser: environment preparation and cleanup ONLY."""
    return superuser_engine()


def run_sql_file(engine, path: Path) -> None:
    """Runs an ops SQL file the way psql would (its psql meta-commands are skipped)."""
    script = '\n'.join(line for line in path.read_text(encoding='utf-8').splitlines() if not line.lstrip().startswith('\\'))
    raw = engine.raw_connection()
    try:
        raw.driver_connection.autocommit = True
        raw.driver_connection.execute(script)
    finally:
        raw.close()


def prepare_roles() -> None:
    """Creates the roles with the real script and sets this run's passwords (superuser)."""
    from psycopg import sql
    run_sql_file(admin_engine(), ROLES_DIR / 'create_roles.sql')
    raw = admin_engine().raw_connection()
    try:
        raw.driver_connection.autocommit = True
        # The ALTER ROLE statements carry passwords: no statement of this session may reach
        # the server log, whether by error, by duration or by sampling.
        raw.driver_connection.execute("SET log_min_error_statement = 'panic'")
        raw.driver_connection.execute("SET log_statement = 'none'")
        raw.driver_connection.execute('SET log_min_duration_statement = -1')
        raw.driver_connection.execute('SET log_min_duration_sample = -1')
        raw.driver_connection.execute('SET log_transaction_sample_rate = 0')
        for role, password in _PASSWORDS.items():
            raw.driver_connection.execute(sql.SQL('ALTER ROLE {} PASSWORD {}').format(sql.Identifier(role), sql.Literal(password)))
    finally:
        raw.close()


def apply_grants() -> None:
    """ops/roles/grants.sql, run by the migrations role (owner), as in production."""
    run_sql_file(create_engine(migrator_url(), poolclass=NullPool, hide_parameters=True), ROLES_DIR / 'grants.sql')


def run_alembic(*args: str) -> None:
    """Runs the real Alembic CLI as sustituye_migrator. After reaching head it re-applies
    the grants, exactly as the deployment procedure does after every migration."""
    env = {**os.environ, 'DATABASE_URL': migrator_url()}
    subprocess.run([sys.executable, '-m', 'alembic', *args], cwd=BACKEND_DIR, env=env, check=True, capture_output=True, text=True)
    if args[:2] == ('upgrade', 'head'): apply_grants()


def reset_schema(engine) -> None:
    """Drops and recreates schema public. The new schema is owned by sustituye_migrator
    whichever engine runs it (the migrator owns it already; the superuser hands it over)."""
    with engine.begin() as connection:
        connection.execute(text('DROP SCHEMA public CASCADE'))
        connection.execute(text('CREATE SCHEMA public AUTHORIZATION sustituye_migrator'))


def ensure_head() -> None:
    """Some 1B modules leave an empty or partially migrated schema behind: bring it back to
    head (with grants) before a test that expects the current schema."""
    from app.core.startup_checks import EXPECTED_ALEMBIC_REVISION
    with admin_engine().connect() as connection:
        has_table = connection.execute(text("SELECT to_regclass('public.alembic_version') IS NOT NULL")).scalar()
        version = connection.execute(text('SELECT version_num FROM alembic_version')).scalar() if has_table else None
    if version != EXPECTED_ALEMBIC_REVISION:
        reset_schema(admin_engine())
        run_alembic('upgrade', 'head')


@pytest.fixture(scope='session')
def pg_roles():
    prepare_roles()
    reset_schema(admin_engine())
    run_alembic('upgrade', 'head')
    yield


@pytest.fixture(scope='session')
def pg_engine(pg_roles):
    """sustituye_migrator (schema owner, not superuser): migrations, fixture data, 1B raw-SQL tests."""
    engine = create_engine(migrator_url(), future=True, pool_size=10, max_overflow=10, hide_parameters=True)
    yield engine
    engine.dispose()


@pytest.fixture(scope='session')
def pg_sessionmaker(pg_engine):
    return sessionmaker(bind=pg_engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(scope='session')
def app_engine(pg_roles):
    """sustituye_app: what the API uses."""
    engine = create_engine(role_url('sustituye_app'), future=True, pool_size=10, max_overflow=10, hide_parameters=True)
    yield engine
    engine.dispose()


@pytest.fixture(scope='session')
def app_sessionmaker(app_engine):
    return sessionmaker(bind=app_engine, autoflush=False, expire_on_commit=False)


def truncate_all() -> None:
    with admin_engine().begin() as connection:
        tables = [row[0] for row in connection.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename<>'alembic_version'"))]
        if tables:
            # The history tables refuse TRUNCATE (migration 009); the bootstrap superuser bypasses
            # those statement triggers for this cleanup only, inside this transaction.
            connection.execute(text("SET LOCAL session_replication_role = replica"))
            connection.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))


@pytest.fixture()
def clean_db(pg_engine):
    """Schema at head with grants, every application table empty. Yields the migrator engine."""
    ensure_head()
    truncate_all()
    yield pg_engine


@pytest.fixture()
def pg_client(clean_db, app_sessionmaker):
    """TestClient whose requests use the PostgreSQL test database AS sustituye_app, one
    session per request as in production (concurrent requests really run in separate
    transactions)."""
    from fastapi.testclient import TestClient
    from app.database import get_db
    from app.main import app

    def override():
        db = app_sessionmaker()
        try: yield db
        finally: db.close()

    app.dependency_overrides[get_db] = override
    try: yield TestClient(app)
    finally: app.dependency_overrides.pop(get_db, None)


@pytest.fixture()
def teacher_headers():
    """The session of a teacher, whoever it is: for what only an administrator may do."""
    from app import auth
    return {'Authorization': 'Bearer ' + auth.jwt.encode({'sub': 'docente@x.test', 'role': 'teacher', 'teacher_id': 1, 'exp': 4102444800}, auth.SECRET, algorithm='HS256')}


@pytest.fixture()
def admin_headers(pg_client):
    token = pg_client.post('/auth/login', json={'email': os.getenv('ADMIN_EMAIL', 'admin@school.local'),
                                                'password': os.getenv('ADMIN_PASSWORD', 'admin123')}).json()['access_token']
    return {'Authorization': f'Bearer {token}'}

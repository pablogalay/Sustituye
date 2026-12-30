"""Startup self-check: unit level (no PostgreSQL). The role, ownership and privilege
checks run against real PostgreSQL roles in tests/integration/test_startup_checks_pg.py."""
import os
import re
os.environ.setdefault('DATABASE_URL', 'sqlite:///./test_startup_unused.db')
os.environ.setdefault('JWT_SECRET', 'test-secret')

from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from app.core import startup_checks

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
# Not a real secret: exactly the minimum length.
VALID_JWT_VALUE = 'unit-test-only-value-0123456789a'


def test_expected_revision_is_the_alembic_head_shipped_with_the_code():
    config = Config(str(BACKEND_DIR / 'alembic.ini'))
    config.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert heads == [startup_checks.EXPECTED_ALEMBIC_REVISION]


def test_revision_chain_is_linear_and_ends_at_017():
    config = Config(str(BACKEND_DIR / 'alembic.ini'))
    config.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    script = ScriptDirectory.from_config(config)
    revision = script.get_revision('012_idempotency_keys')
    assert revision.down_revision == '011_temporal_guards'
    assert script.get_revision('013_guard_hardening').down_revision == '012_idempotency_keys'
    assert script.get_revision('014_assignment_intervals').down_revision == '013_guard_hardening'
    assert script.get_revision('015_projection_and_ledgers').down_revision == '014_assignment_intervals'
    assert script.get_revision('016_scheduler_runs').down_revision == '015_projection_and_ledgers'
    assert script.get_revision('017_school_closures').down_revision == '016_scheduler_runs'
    assert script.get_heads() == ['017_school_closures']
    assert len(list(script.walk_revisions())) == 17


def test_sqlite_is_refused_in_production(monkeypatch):
    monkeypatch.setenv('SUSTITUYE_ENV', 'production')
    monkeypatch.setenv('JWT_SECRET', VALID_JWT_VALUE)
    problems = startup_checks.collect_problems(create_engine('sqlite://'))
    assert len(problems) == 1 and 'PostgreSQL' in problems[0]
    with pytest.raises(startup_checks.StartupCheckError): startup_checks.enforce(create_engine('sqlite://'))


def test_sqlite_is_accepted_outside_production(monkeypatch):
    monkeypatch.delenv('SUSTITUYE_ENV', raising=False)
    startup_checks.enforce(create_engine('sqlite://'))


# Check 7 (D-JWT) ---------------------------------------------------------------------------
def jwt_problems(monkeypatch, value, environment='production'):
    """Problems reported about JWT_SECRET; SQLite adds its own [0] in production."""
    if environment is None: monkeypatch.delenv('SUSTITUYE_ENV', raising=False)
    else: monkeypatch.setenv('SUSTITUYE_ENV', environment)
    if value is None: monkeypatch.delenv('JWT_SECRET', raising=False)
    else: monkeypatch.setenv('JWT_SECRET', value)
    return [p for p in startup_checks.collect_problems(create_engine('sqlite://')) if p.startswith('[7]')]


@pytest.mark.parametrize('value,rule', [
    (None, 'no está definido o está vacío'),
    ('', 'no está definido o está vacío'),
    ('   ', 'no está definido o está vacío'),
    ('unsafe-development-secret', 'valor de ejemplo'),
    ('change-this-secret-in-production', 'valor de ejemplo'),
    ('replace-with-a-long-random-secret', 'valor de ejemplo'),
    (' Change-This-Secret-In-Production ', 'valor de ejemplo'),
    (VALID_JWT_VALUE[:-1], 'menos de 32 caracteres'),
    (VALID_JWT_VALUE[:-1] + ' ' * 10, 'menos de 32 caracteres'),  # padding does not count
])
def test_production_refuses_an_unsafe_jwt_secret_without_showing_it(monkeypatch, value, rule):
    problems = jwt_problems(monkeypatch, value)
    assert len(problems) == 1 and rule in problems[0]
    with pytest.raises(startup_checks.StartupCheckError) as refusal:
        startup_checks.enforce(create_engine('sqlite://'))
    assert '[7] JWT_SECRET' in str(refusal.value)
    if value and value.strip(): assert value.strip().lower() not in str(refusal.value).lower()


def test_production_accepts_a_jwt_secret_of_the_minimum_length(monkeypatch):
    assert len(VALID_JWT_VALUE) == startup_checks.MIN_JWT_SECRET_LENGTH
    assert jwt_problems(monkeypatch, VALID_JWT_VALUE) == []


@pytest.mark.parametrize('environment', [None, '', 'development', 'test'])
@pytest.mark.parametrize('value', [None, '', 'unsafe-development-secret', 'short'])
def test_jwt_secret_is_not_checked_outside_production(monkeypatch, environment, value):
    assert jwt_problems(monkeypatch, value, environment) == []
    startup_checks.enforce(create_engine('sqlite://'))


def test_every_jwt_placeholder_published_in_the_repository_is_refused():
    """Changing a default without adding it to KNOWN_JWT_SECRETS must fail here."""
    example = re.search(r'^JWT_SECRET=(.+)$', (REPO_DIR / '.env.example').read_text(encoding='utf-8'), re.M)
    compose = re.search(r'JWT_SECRET:-([^}]+)\}', (REPO_DIR / 'docker-compose.yml').read_text(encoding='utf-8'))
    fallback = re.search(r"getenv\('JWT_SECRET','([^']+)'\)", (BACKEND_DIR / 'app/auth.py').read_text(encoding='utf-8'))
    assert {m.group(1).strip() for m in (example, compose, fallback)} <= startup_checks.KNOWN_JWT_SECRETS


def test_container_command_neither_migrates_nor_seeds():
    dockerfile = (BACKEND_DIR / 'Dockerfile').read_text(encoding='utf-8')
    command = [line for line in dockerfile.splitlines() if line.startswith('CMD')]
    assert len(command) == 1
    assert 'alembic' not in command[0] and 'seed' not in command[0] and 'uvicorn' in command[0]

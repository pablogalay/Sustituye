"""Startup self-check: unit level (no PostgreSQL). The role, ownership and privilege
checks run against real PostgreSQL roles in tests/integration/test_startup_checks_pg.py."""
import os
os.environ.setdefault('DATABASE_URL', 'sqlite:///./test_startup_unused.db')
os.environ.setdefault('JWT_SECRET', 'test-secret')

from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from app.core import startup_checks

BACKEND_DIR = Path(__file__).resolve().parents[1]


def test_expected_revision_is_the_alembic_head_shipped_with_the_code():
    config = Config(str(BACKEND_DIR / 'alembic.ini'))
    config.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert heads == [startup_checks.EXPECTED_ALEMBIC_REVISION]


def test_revision_chain_is_linear_and_012_follows_011():
    config = Config(str(BACKEND_DIR / 'alembic.ini'))
    config.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    script = ScriptDirectory.from_config(config)
    revision = script.get_revision('012_idempotency_keys')
    assert revision.down_revision == '011_temporal_guards'
    assert len(list(script.walk_revisions())) == 12


def test_sqlite_is_refused_in_production(monkeypatch):
    monkeypatch.setenv('SUSTITUYE_ENV', 'production')
    problems = startup_checks.collect_problems(create_engine('sqlite://'))
    assert len(problems) == 1 and 'PostgreSQL' in problems[0]
    with pytest.raises(startup_checks.StartupCheckError): startup_checks.enforce(create_engine('sqlite://'))


def test_sqlite_is_accepted_outside_production(monkeypatch):
    monkeypatch.delenv('SUSTITUYE_ENV', raising=False)
    startup_checks.enforce(create_engine('sqlite://'))


def test_container_command_neither_migrates_nor_seeds():
    dockerfile = (BACKEND_DIR / 'Dockerfile').read_text(encoding='utf-8')
    command = [line for line in dockerfile.splitlines() if line.startswith('CMD')]
    assert len(command) == 1
    assert 'alembic' not in command[0] and 'seed' not in command[0] and 'uvicorn' in command[0]

"""Root test configuration: every pytest run uses a throw-away SQLite database.

Why (D-SQLITE, 2026-12-05): app.database builds its global engine once, at first
import, from DATABASE_URL, and falls back to ./substitutions.db when it is unset.
Depending on import order and test selection, a run wrote to backend/substitutions.db.
pytest loads this file before collecting any test module, so the variable is fixed
here, unconditionally (not setdefault: a DATABASE_URL inherited from the user's
environment must never reach tests that run drop_all).

Nothing from app is imported here, so the order in which the app modules are first
imported (and what they read from the environment) stays with the test modules.
"""
import atexit
import logging
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _capture_application_logs(caplog):
    """app.main.configure_logging() gives the 'sustituye' logger its own handler with
    propagate=False (step b10), so its records no longer reach the root logger, where caplog
    listens. The caplog handler is hung on 'sustituye' as well for the duration of each test."""
    logger = logging.getLogger('sustituye')
    logger.addHandler(caplog.handler)
    yield
    logger.removeHandler(caplog.handler)

@pytest.fixture(autouse=True)
def _school_clock(request, monkeypatch):
    """The unit tests use dates of the 2026/27 school year, some of them already past: for the
    rules on ended sessions (services.sessions) it is always 2026-07-01, before all of them.
    The integration tests keep the real clock, the one PostgreSQL uses."""
    sessions = sys.modules.get('app.services.sessions')
    if sessions is not None and 'integration' not in request.node.path.parts:
        monkeypatch.setattr(sessions, 'now_utc', lambda: datetime(2026, 7, 1, 10, tzinfo=timezone.utc))


_TMP_DIR = tempfile.mkdtemp(prefix='sustituye-tests-')
_DB_PATH = Path(_TMP_DIR, 'tests.db')
os.environ['DATABASE_URL'] = 'sqlite:///' + _DB_PATH.as_posix()


def _cleanup() -> None:
    # Close pooled SQLite connections first: Windows cannot delete an open file.
    database = sys.modules.get('app.database')
    if database is not None:
        try:
            database.engine.dispose()
        except Exception:
            pass
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)


def _inside_tmp_dir(db_file: str) -> bool:
    root = os.path.normcase(os.path.realpath(_TMP_DIR))
    target = os.path.normcase(os.path.realpath(db_file))
    try:
        return os.path.commonpath([root, target]) == root
    except ValueError:  # different drives on Windows
        return False


def pytest_collection_finish(session):
    # Safety net: if a test module changed DATABASE_URL before importing the app,
    # the global engine would point elsewhere. Abort before any test runs.
    database = sys.modules.get('app.database')
    if database is None:
        return
    url = database.engine.url
    if url.get_backend_name() != 'sqlite':
        # Never print a non-SQLite URL: it may carry credentials.
        pytest.exit('D-SQLITE: app.database.engine is not SQLite; '
                    'tests must use the temporary database set by tests/conftest.py',
                    returncode=3)
    db_file = url.database or ''
    if db_file in ('', ':memory:') or not _inside_tmp_dir(db_file):
        pytest.exit(f'D-SQLITE: app.database.engine uses the SQLite file {db_file!r}, '
                    f'outside the temporary directory {_TMP_DIR}', returncode=3)

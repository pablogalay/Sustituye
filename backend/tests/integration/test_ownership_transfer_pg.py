"""Ownership transfer (design v3, 6.6 and R-10 partially; Phase 1C.0a).

Reproduces the production situation in a SEPARATE throwaway database of the test cluster:
everything migrated by the bootstrap superuser (as the old container command did). Then:
* ``REASSIGN OWNED BY <bootstrap superuser>`` is refused (confirms the [PG] claim of 6.6);
* the generated script (ops/roles/generate_ownership_transfer.py, read-only) transfers
  every object of schema public except the btree_gist extension members;
* after it, grants_1c0.sql runs as the migrations role and the application role passes
  every startup check on that database.
The superuser is used only to prepare (create database, migrate the "old" way) and to
clean up (drop that database), and to run the reviewed transfer, as in the deployment.
"""
import importlib.util
import os
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from app.core import startup_checks
from .conftest import BACKEND_DIR, ROLES_DIR, TEST_DATABASE_URL, _PASSWORDS, run_sql_file, superuser_engine

XFER_DB = 'sustituye_xfer_test'


def url_for(database: str, role: str | None = None) -> str:
    url = make_url(TEST_DATABASE_URL).set(database=database)
    if role: url = url.set(username=role, password=_PASSWORDS[role])
    return url.render_as_string(hide_password=False)


def autocommit(sql: str) -> None:
    # CREATE/DROP DATABASE cannot run in a transaction: the identity of the cluster is
    # verified on this same (NullPool) connection by conftest.superuser_engine.
    engine = superuser_engine(isolation_level='AUTOCOMMIT')
    try:
        with engine.connect() as conn: conn.execute(text(sql))
    finally: engine.dispose()


@pytest.fixture()
def legacy_owned_db(pg_roles):
    assert XFER_DB.endswith('_test')
    autocommit(f'DROP DATABASE IF EXISTS {XFER_DB}')
    autocommit(f'CREATE DATABASE {XFER_DB}')
    try:
        superuser = superuser_engine(XFER_DB)  # every connection verifies the cluster identity
        run_sql_file(superuser, ROLES_DIR / 'create_roles.sql')  # database-level grants for this database
        # Intentional exception: this alembic subprocess receives the superuser URL (it
        # reproduces the old "migrated by the superuser" state) and cannot verify identity.
        env = {**os.environ, 'DATABASE_URL': url_for(XFER_DB)}
        subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', 'head'], cwd=BACKEND_DIR, env=env, check=True, capture_output=True, text=True)
        yield superuser
        superuser.dispose()
    finally:
        autocommit(f'DROP DATABASE IF EXISTS {XFER_DB} WITH (FORCE)')


def load_generator():
    spec = importlib.util.spec_from_file_location('generate_ownership_transfer', ROLES_DIR / 'generate_ownership_transfer.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def test_reassign_owned_fails_and_the_generated_transfer_works(legacy_owned_db, tmp_path):
    bootstrap = make_url(TEST_DATABASE_URL).username
    with legacy_owned_db.connect() as conn:
        owner = conn.execute(text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = 'absences'")).scalar()
        assert owner == bootstrap  # the "old" state: everything owned by the bootstrap superuser
        # The SELECT above autobegan a transaction: end it, or begin() raises
        # InvalidRequestError instead of letting PostgreSQL refuse the REASSIGN. The context
        # manager rolls the failed transaction back on its way out.
        conn.rollback()
        with pytest.raises(DBAPIError, match='required by the database system'):
            with conn.begin(): conn.execute(text(f'REASSIGN OWNED BY {bootstrap} TO sustituye_migrator'))

    script = load_generator().generate(url_for(XFER_DB))
    assert 'ALTER TABLE public.absences OWNER TO sustituye_migrator' in script
    assert 'ALTER SCHEMA public OWNER TO sustituye_migrator' in script
    assert 'gbtreekey' not in script and 'gbt_' not in script  # btree_gist members excluded
    assert 'ALTER SEQUENCE public.absences_id_seq' not in script  # serial sequences follow their table
    with legacy_owned_db.connect() as conn:  # the generator wrote nothing
        assert conn.execute(text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = 'absences'")).scalar() == bootstrap

    transfer = tmp_path / 'transfer_ownership.sql'
    transfer.write_text(script, encoding='utf-8')
    run_sql_file(legacy_owned_db, transfer)  # reviewed script, run as the superuser in the window

    with legacy_owned_db.connect() as conn:
        left = conn.execute(text("""
            SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public' AND pg_get_userbyid(c.relowner) <> 'sustituye_migrator'
               AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')""")).scalar()
        functions = conn.execute(text("""
            SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'public' AND pg_get_userbyid(p.proowner) <> 'sustituye_migrator'
               AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e')""")).scalar()
        assert (left, functions) == (0, 0)
        assert conn.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'")).scalar() == 'sustituye_migrator'

    run_sql_file(create_engine(url_for(XFER_DB, 'sustituye_migrator'), poolclass=NullPool), ROLES_DIR / 'grants_1c0.sql')
    app = create_engine(url_for(XFER_DB, 'sustituye_app'), poolclass=NullPool)
    try:
        assert startup_checks.collect_problems(app) == []
    finally:
        app.dispose()
    # Running the generator again finds nothing left to transfer.
    second_pass = load_generator().generate(url_for(XFER_DB))  # assigned first: a failure never shows the URL
    assert 'to transfer: 0.' in second_pass

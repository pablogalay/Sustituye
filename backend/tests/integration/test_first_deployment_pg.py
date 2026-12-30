"""scripts/first_deployment.py on a real PostgreSQL: load, refusals, resumption and equivalence."""
import io
import json
import types
from datetime import date, datetime, time

import pytest
from sqlalchemy import text

from app.history_rehearsal import JSON_TABLE_ORDER
from scripts import first_deployment as tool
from .conftest import admin_engine, make_url, migrator_url, reset_schema, run_alembic, TEST_DATABASE_URL
from .test_history_backfill import build_school, legacy_db  # noqa: F401  (fixture)


@pytest.fixture()
def export(legacy_db):
    """The JSON of a small school, and an empty database to load it into."""
    with legacy_db.begin() as conn: build_school(conn)
    tables = {}
    with legacy_db.connect() as conn:
        for name in JSON_TABLE_ORDER:
            tables[name] = [{k: v.isoformat() if isinstance(v, (date, datetime, time)) else v for k, v in row._mapping.items()} for row in conn.execute(text(f'SELECT * FROM {name}'))]
    reset_schema(legacy_db)
    yield {'version': 1, 'exported_at': '2026-12-06T10:00:00+00:00', 'tables': tables}
    with admin_engine().begin() as conn: conn.execute(text(f'COMMENT ON DATABASE {make_url(TEST_DATABASE_URL).database} IS NULL'))


@pytest.fixture()
def run(monkeypatch, capsys):
    def go(command, document=None, url=None):
        monkeypatch.setenv('DATABASE_URL', url or migrator_url())
        monkeypatch.setattr('sys.stdin', types.SimpleNamespace(buffer=io.BytesIO(json.dumps(document).encode())))
        capsys.readouterr()
        code = tool.main([command])
        return code, ''.join(capsys.readouterr())
    return go


def state(run): return run('state')[1].strip()


def test_from_the_file_to_the_finished_deployment(run, export, legacy_db):
    assert state(run) == tool.EMPTY
    assert run('preflight')[0] == tool.REFUSED  # nothing loaded yet
    assert run('load', export)[0] == tool.OK and state(run) == tool.LOADED
    code, said = run('load', export)  # the script is run again after a cut
    assert code == tool.OK and 'ya estaban cargados' in said
    assert run('preflight')[0] in (tool.WARNINGS, tool.MANUAL)
    run_alembic('upgrade', 'head')
    assert state(run) == tool.MIGRATED
    assert run('load', export)[0] == tool.REFUSED
    superuser = make_url(TEST_DATABASE_URL).render_as_string(hide_password=False)
    assert run('finish', url=superuser)[0] == tool.REFUSED  # not compared with the file yet
    code, said = run('compare', export, url=superuser)
    assert code == tool.OK and said.count('diferencias 0') == 8 and state(run) == tool.COMPARED
    # A cut after starting the application: somebody uses it, and the same command still finishes.
    with legacy_db.begin() as conn:
        conn.execute(text("INSERT INTO operations (kind, actor_type, reason) VALUES ('HALLWAY_GENERATE', 'ADMIN', NULL)"))
        conn.execute(text("UPDATE teachers SET duty_weight = 2 WHERE id = (SELECT min(id) FROM teachers)"))
    assert state(run) == tool.COMPARED and run('load', export)[0] == tool.REFUSED
    assert run('finish', url=superuser)[0] == tool.OK and state(run) == tool.DONE


def test_another_file_never_replaces_nor_mixes_with_what_is_loaded(run, export):
    assert run('load', export)[0] == tool.OK
    other = json.loads(json.dumps(export)); other['tables']['teachers'][0]['first_name'] = 'Otra'
    code, said = run('load', other)
    assert code == tool.REFUSED and 'Otra' not in said
    assert run('load', export)[0] == tool.OK  # still the first one


def test_a_wrong_row_leaves_nothing_and_the_right_file_can_follow(run, export):
    for table, column, value in (('teachers', 'duty_weight', 'mucho'), ('absences', 'timeslot_id', 999999), ('teachers', 'email', None)):
        wrong = json.loads(json.dumps(export)); wrong['tables'][table][0][column] = value
        code, said = run('load', wrong)
        assert code in (tool.REFUSED, tool.FAILED) and 'mucho' not in said and '@' not in said
        assert state(run) == tool.TO_LOAD
    assert run('load', export)[0] == tool.OK


def test_a_change_after_migrating_is_not_equivalent(run, export, legacy_db):
    assert run('load', export)[0] == tool.OK
    run_alembic('upgrade', 'head')
    with legacy_db.begin() as conn: conn.execute(text("UPDATE teachers SET first_name = 'Cambiada' WHERE id = (SELECT min(id) FROM teachers)"))
    assert run('compare', export)[0] == tool.REFUSED


def test_a_database_already_in_use_or_unknown_is_told_apart(run, export, legacy_db):
    run_alembic('upgrade', 'head')
    with legacy_db.begin() as conn: conn.execute(text("INSERT INTO operations (kind, actor_type, reason) VALUES ('HALLWAY_GENERATE', 'ADMIN', NULL)"))
    assert state(run) == tool.IN_USE
    reset_schema(legacy_db); run_alembic('upgrade', '007_email_logs')
    assert state(run) == tool.UNKNOWN and run('load', export)[0] == tool.REFUSED

"""Self-test of the rehearsal tool (app.history_rehearsal) on SYNTHETIC data.

These tests only prove the tool works; they are not the rehearsal with real data, which
needs a restored copy of production (docs/fase-1b-validacion.md)."""
import json
from datetime import date, datetime, time

import pytest
from sqlalchemy import text

from app.core.startup_checks import EXPECTED_ALEMBIC_REVISION
from app.history_rehearsal import JSON_TABLE_ORDER, Rehearsal
from .conftest import migrator_url, reset_schema, run_alembic
from .test_history_backfill import build_school, legacy_db  # noqa: F401  (fixture)


def rehearse(tmp_path, json_path=None):
    report = tmp_path / 'informe.md'
    code = Rehearsal(migrator_url()).run(json_path, report)
    return code, report.read_text(encoding='utf-8')


def test_clean_copy_rehearses_without_inconsistencies(legacy_db, tmp_path):
    with legacy_db.begin() as conn:
        build_school(conn)
    code, report = rehearse(tmp_path)
    assert code == 0 and 'ENSAYO CORRECTO' in report
    assert 'DIFERENTE' not in report and 'FALLO' not in report
    with legacy_db.connect() as conn:
        # The rehearsal migrates to head: the revision the API requires, not a fixed one.
        assert conn.execute(text('SELECT version_num FROM alembic_version')).scalar() == EXPECTED_ALEMBIC_REVISION


def test_copy_still_at_revision_007_is_rehearsed_through_008(legacy_db, tmp_path):
    reset_schema(legacy_db)
    run_alembic('upgrade', '007_email_logs')
    with legacy_db.begin() as conn:
        build_school(conn)
        conn.execute(text("INSERT INTO email_logs (recipient_email,subject,status,sent_at) VALUES ('a@b','s','SUCCESS','2026-10-25 01:30:00')"))
    code, report = rehearse(tmp_path)
    assert code == 0, report
    assert '`007_email_logs`' in report


def test_blocking_problems_are_reported_and_nothing_is_migrated(legacy_db, tmp_path):
    with legacy_db.begin() as conn:
        ids = build_school(conn)
        conn.execute(text('UPDATE absences SET substitute_teacher_id = absent_teacher_id WHERE id=:i'), {'i': ids['abs']['legacy_sub']})
        conn.execute(text('UPDATE hallway_duties SET weight = 0 WHERE id=:i'), {'i': ids['hall']['legacy_held']})
        conn.execute(text("INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left) "
                          "SELECT '2027-09-13', min(ts.id), min(t.id), min(g.id), min(r.id), 'x' FROM timeslots ts, teachers t, class_groups g, classrooms r"))
    code, report = rehearse(tmp_path)
    assert code == 1 and 'ENSAYO CON INCIDENCIAS' in report
    for title in ('Sustitución de un profesor por sí mismo** (1)', 'peso no válido (<= 0 o nulo)** (1)', 'posterior al curso activo (> 2027-08-31)** (1)'):
        assert title in report
    with legacy_db.connect() as conn:
        assert conn.execute(text('SELECT version_num FROM alembic_version')).scalar() == '008_utc_timestamps'


def test_json_backup_is_loaded_into_an_empty_database_and_rehearsed(legacy_db, tmp_path):
    with legacy_db.begin() as conn:
        build_school(conn)
    tables = {}
    with legacy_db.connect() as conn:
        for name in JSON_TABLE_ORDER:
            result = conn.execute(text(f'SELECT * FROM {name}'))
            tables[name] = [{k: (v.isoformat() if isinstance(v, (date, datetime, time)) else v) for k, v in row._mapping.items()} for row in result]
    backup = tmp_path / 'copia.json'
    backup.write_text(json.dumps({'version': 1, 'exported_at': '2026-12-06T10:00:00+00:00', 'tables': tables}), encoding='utf-8')
    reset_schema(legacy_db)
    code, report = rehearse(tmp_path, backup)
    assert code == 0, report
    assert '| absences | 6 |' in report


def test_refuses_anything_but_a_disposable_database():
    for url in ('postgresql+psycopg://u:p@db:5432/substitutions', 'postgresql+psycopg://u:p@localhost:5432/substitutions',
                'postgresql+psycopg://u:p@localhost:5432/produccion', 'postgresql+psycopg://u:p@192.168.1.20:5432/sustituye_rehearsal',
                'postgresql+psycopg://u:p@servidor-centro:55433/sustituye_rehearsal'):
        with pytest.raises(SystemExit):
            Rehearsal(url)

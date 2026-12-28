"""The current application keeps working on a database migrated to the history schema
(009/010) with LEGACY data, and the destructive legacy operations are now refused."""
import io
import json
import os
from datetime import date, timedelta

import pyrage
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from .conftest import reset_schema, run_alembic
from .test_history_backfill import FUTURE, build_school, snapshot

ABSENCE_OUT_KEYS = {'id', 'date', 'timeslot_id', 'absent_teacher_id', 'class_group_id', 'class_group_name', 'classroom_id', 'classroom_name',
                    'task_left', 'observations', 'substitute_teacher_id', 'created_at'}


@pytest.fixture()
def migrated(pg_engine, app_sessionmaker):
    from app.database import get_db
    from app.main import app
    reset_schema(pg_engine)
    run_alembic('upgrade', '008_utc_timestamps')
    with pg_engine.begin() as conn:
        ids = build_school(conn)
    run_alembic('upgrade', 'head')

    def override():
        db = app_sessionmaker()  # the API runs as sustituye_app (Phase 1C.0a)
        try: yield db
        finally: db.close()

    app.dependency_overrides[get_db] = override
    client = TestClient(app)
    token = client.post('/auth/login', json={'email': os.getenv('ADMIN_EMAIL', 'admin@school.local'),
                                             'password': os.getenv('ADMIN_PASSWORD', 'admin123')}).json()['access_token']
    yield client, {'Authorization': f'Bearer {token}'}, ids, pg_engine
    app.dependency_overrides.pop(get_db, None)
    reset_schema(pg_engine)
    run_alembic('upgrade', 'head')


def history_state(engine):
    with engine.connect() as conn:
        counts = {t: conn.execute(text(f'SELECT count(*) FROM {t}')).scalar()
                  for t in ('academic_years', 'operations', 'record_changes', 'duty_assignments', 'load_adjustments')}
        return snapshot(conn), counts, conn.execute(text('SELECT * FROM duty_assignments ORDER BY id')).all()


def test_get_endpoints_keep_their_contract_and_write_nothing(migrated, monkeypatch):
    client, headers, ids, engine = migrated
    key = pyrage.x25519.Identity.generate()
    monkeypatch.setenv('BACKUP_RECIPIENT', str(key.to_public()))
    before = history_state(engine)
    absences = client.get('/absences', headers=headers)
    assert absences.status_code == 200 and len(absences.json()) == len(ids['abs'])
    assert all(set(item) == ABSENCE_OUT_KEYS for item in absences.json())
    dashboard = client.get('/dashboard', headers=headers)
    assert dashboard.status_code == 200
    for item in dashboard.json()['substitutions']:  # raw ORM rows: the deferred history columns must not leak
        assert not {'academic_year_id', 'status', 'source', 'external_ref', 'created_operation_id', 'cancelled_operation_id', 'updated_at'} & set(item)
    stats = {s['teacher']['id']: s for s in client.get('/statistics', headers=headers).json()}
    assert stats[ids['t'][1]]['total'] == 5.5 and stats[ids['t'][5]]['hallway_total'] == 1.5 and stats[ids['t'][4]]['hallway_total'] == 2.0
    roster = client.get('/hallway-duties', headers=headers, params={'day': str(FUTURE)}).json()
    assert {d['post']: d['teacher_id'] for d in roster['duties'] if d['timeslot_id'] == ids['slots'][0] and d['generated']} == {'GROUND': ids['t'][4], 'FIRST': None}
    for path in ('/availability', '/teachers', '/timeslots', '/admin/email-logs'):
        assert client.get(path, headers=headers).status_code == 200, path
    # Step b10: format 1 is retired (410); the encrypted format 2 export is the GET that must
    # still answer and write nothing, on the migrated database with history (as sustituye_app).
    assert client.get('/backup/export', headers=headers).status_code == 410
    export = client.get('/backup/export/v2', headers=headers)
    assert export.status_code == 200, export.text
    assert json.loads(pyrage.decrypt(export.content, [key]))['manifest']['tables']['absences']['row_count'] == len(ids['abs'])
    assert history_state(engine) == before


def test_new_absences_are_registered_assigned_and_deleted_as_before(migrated):
    client, headers, ids, engine = migrated
    created = client.post('/absences', headers=headers, json={'date': str(FUTURE), 'timeslot_id': ids['slots'][1], 'absent_teacher_id': ids['t'][2],
                                                             'class_group': 'LG', 'classroom': 'LR', 'task_left': 'nueva'})
    assert created.status_code == 201 and created.json()['substitute_teacher_id'] not in (None, ids['t'][1], ids['t'][2])
    with engine.connect() as conn:
        row = conn.execute(text('SELECT source, status, academic_year_id IS NOT NULL FROM absences WHERE id=:i'), {'i': created.json()['id']}).one()
    assert tuple(row) == (None, 'ACTIVE', True)  # written by the pre-1C code: not part of the managed history yet
    assert client.delete(f"/absences/{created.json()['id']}", headers=headers).status_code == 204


def test_legacy_absences_can_still_be_edited(migrated):
    client, headers, ids, engine = migrated
    response = client.patch(f"/absences/{ids['abs']['future_sub']}", headers=headers, json={'task_left': 'corregida'})
    assert response.status_code == 200 and response.json()['task_left'] == 'corregida'
    with engine.connect() as conn:
        assert conn.execute(text('SELECT updated_at IS NOT NULL FROM absences WHERE id=:i'), {'i': ids['abs']['future_sub']}).scalar()


def test_legacy_absences_cannot_be_deleted_and_answer_409(migrated):
    """Until Phase 1C replaces DELETE with a cancellation, deleting a migrated absence is
    refused with 409, with or without substitute; nothing is partially applied (counters,
    corridor roster, absence and history unchanged) and no email is sent."""
    client, headers, ids, engine = migrated
    before = history_state(engine)
    for key in ('future_sub', 'future_none', 'legacy_sub', 'august_none'):
        response = client.delete(f"/absences/{ids['abs'][key]}", headers=headers)
        assert response.status_code == 409, key
        assert 'historial' in response.json()['detail']
    assert history_state(engine) == before
    with engine.connect() as conn:
        assert conn.execute(text('SELECT count(*) FROM email_logs')).scalar() == 0


def test_absences_created_after_the_migration_are_still_deleted(migrated):
    client, headers, ids, engine = migrated
    created = client.post('/absences', headers=headers, json={'date': str(FUTURE), 'timeslot_id': ids['slots'][1], 'absent_teacher_id': ids['t'][3],
                                                             'class_group': 'LG', 'classroom': 'LR', 'task_left': 'temporal'}).json()
    substitute = created['substitute_teacher_id']
    with engine.connect() as conn:
        credit = conn.execute(text('SELECT assignment_count FROM assignment_statistics WHERE teacher_id=:t AND timeslot_id=:s'),
                              {'t': substitute, 's': ids['slots'][1]}).scalar()
    assert client.delete(f"/absences/{created['id']}", headers=headers).status_code == 204
    with engine.connect() as conn:
        assert conn.execute(text('SELECT count(*) FROM absences WHERE id=:i'), {'i': created['id']}).scalar() == 0
        after = conn.execute(text('SELECT assignment_count FROM assignment_statistics WHERE teacher_id=:t AND timeslot_id=:s'),
                             {'t': substitute, 's': ids['slots'][1]}).scalar()
    assert after == credit - (1.5 if substitute == ids['t'][5] else 1.0)  # credit given back exactly as before 1B (t6 weighs 1.5)


def _put(client, headers, absence_id, **changes):
    current = next(a for a in client.get('/absences', headers=headers).json() if a['id'] == absence_id)
    payload = {'date': current['date'], 'timeslot_id': current['timeslot_id'], 'class_group': current['class_group_name'],
               'classroom': current['classroom_name'], 'task_left': current['task_left'], 'observations': current['observations'],
               'substitute_id': current['substitute_teacher_id'], **changes}
    return client.put(f'/absences/{absence_id}', headers=headers, json=payload)


def test_date_or_session_of_an_absence_with_historical_assignment_cannot_change(migrated):
    client, headers, ids, engine = migrated
    before = history_state(engine)
    later = str(date.fromisoformat(str(FUTURE)) + timedelta(days=7))
    for changes in ({'date': later}, {'timeslot_id': ids['slots'][1]}, {'date': later, 'timeslot_id': ids['slots'][1]}):
        response = _put(client, headers, ids['abs']['future_sub'], **changes)
        assert response.status_code == 409, changes
        assert 'historial' in response.json()['detail']
    # a past one too (the admin PUT allows past dates)
    assert _put(client, headers, ids['abs']['active_past_sub'], date='2026-10-12').status_code == 409
    # moving an absence out of the closed LEGACY year is refused even without substitute
    assert _put(client, headers, ids['abs']['august_none'], date='2026-09-07').status_code == 409
    assert history_state(engine) == before


def test_other_edits_of_legacy_absences_keep_working(migrated):
    client, headers, ids, engine = migrated
    # same date/session: task, classroom and even the substitute can change (the history
    # mirror of the substitute is reconciled in Phase 1C, see app.history_check drift)
    response = _put(client, headers, ids['abs']['future_sub'], task_left='otra tarea', classroom='Aula nueva', substitute_id=ids['t'][2])
    assert response.status_code == 200 and response.json()['substitute_teacher_id'] == ids['t'][2]
    # an absence without historical assignment can still move inside an open year
    later = str(date.fromisoformat(str(FUTURE)) + timedelta(days=7))
    response = _put(client, headers, ids['abs']['future_none'], date=later)
    assert response.status_code == 200 and response.json()['date'] == later


def test_teachers_with_history_cannot_be_deleted(migrated):
    client, headers, ids, engine = migrated
    before = history_state(engine)
    # t[4] only holds corridor posts (no absences): before 009 this deleted their posts
    assert client.delete(f"/teachers/{ids['t'][4]}", headers=headers).status_code == 409
    assert history_state(engine) == before


def test_reset_year_and_backup_restore_are_refused(migrated):
    client, headers, ids, engine = migrated
    before = history_state(engine)
    response = client.post('/admin/reset-year', headers=headers)
    assert response.status_code == 409 and 'deshabilitado' in response.json()['detail']
    # Step b10: format 1 can no longer be exported (410), so the restore is attempted with a
    # well-formed format 1 file built here; with the history present it must still be refused.
    export = client.get('/backup/export', headers=headers)
    assert export.status_code == 410 and export.json()['code'] == 'BACKUP_FORMAT_V1_RETIRED'
    file_v1 = {'version': 1, 'tables': {'teachers': [], 'hallway_duties': []}}
    restore = client.post('/backup/import', headers=headers, files={'file': ('b.json', io.BytesIO(json.dumps(file_v1).encode()), 'application/json')})
    assert restore.status_code == 409
    assert history_state(engine) == before


def test_invariant_checker_passes_and_reports_post_migration_drift(migrated):
    from app.history_check import run
    client, headers, ids, engine = migrated
    with engine.connect() as conn:
        failures, drift = run(conn)
    assert failures == {} and drift == {}
    # 1C.1 (design 3.1 and 3.6, D-02): the pre-1C cascade would move the legacy future substitution
    # held by t3, but its LEGACY assignment is live and occupies: the absence is refused at COMMIT.
    cascade = client.post('/absences', headers=headers, json={'date': str(FUTURE), 'timeslot_id': ids['slots'][0], 'absent_teacher_id': ids['t'][3],
                                                             'class_group': 'LG', 'classroom': 'LR', 'task_left': 'cascada'})
    assert cascade.status_code == 409 and cascade.json()['code'] == 'ex_teacher_real_time', cascade.text
    with engine.connect() as conn:
        assert run(conn) == ({}, {})
    # the pre-1C code assigns a new absence in the old columns only: the history does not see it yet
    new = client.post('/absences', headers=headers, json={'date': str(FUTURE), 'timeslot_id': ids['slots'][0], 'absent_teacher_id': ids['t'][2],
                                                         'class_group': 'LG', 'classroom': 'LR', 'task_left': 'nueva'})
    assert new.status_code == 201 and new.json()['substitute_teacher_id'] is not None, new.text
    with engine.connect() as conn:
        failures, drift = run(conn)
    assert failures == {}
    assert any(name.startswith('substitution counters differ') for name in drift)
    moved = drift['absences whose current substitute is not the live assignment (changed after the migration)']
    assert new.json()['id'] in {row.id for row in moved}

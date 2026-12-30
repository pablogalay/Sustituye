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
    # still answer, on the migrated database with history (as sustituye_app). It writes only its
    # own operation BACKUP_EXPORT (design 8.6).
    assert history_state(engine) == before
    assert client.get('/backup/export', headers=headers).status_code == 410
    export = client.get('/backup/export/v2', headers=headers)
    assert export.status_code == 200, export.text
    assert json.loads(pyrage.decrypt(export.content, [key]))['manifest']['tables']['absences']['row_count'] == len(ids['abs'])
    before[1]['operations'] += 1
    assert history_state(engine) == before


def test_new_absences_are_registered_assigned_and_cancelled(migrated):
    client, headers, ids, engine = migrated
    created = client.post('/absences', headers=headers, json={'date': str(FUTURE), 'timeslot_id': ids['slots'][1], 'absent_teacher_id': ids['t'][2],
                                                             'class_group': 'LG', 'classroom': 'LR', 'task_left': 'nueva'})
    assert created.status_code == 201 and created.json()['substitute_teacher_id'] not in (None, ids['t'][1], ids['t'][2])
    absence_id, substitute = created.json()['id'], created.json()['substitute_teacher_id']
    row = "SELECT source, status, academic_year_id IS NOT NULL, created_operation_id IS NOT NULL, substitute_teacher_id FROM absences WHERE id=:i"
    with engine.connect() as conn:
        assert tuple(conn.execute(text(row), {'i': absence_id}).one()) == ('MANUAL', 'ACTIVE', True, True, substitute)
        load = conn.execute(text('SELECT load FROM v_teacher_load WHERE teacher_id=:t AND timeslot_id=:s'), {'t': substitute, 's': ids['slots'][1]}).scalar()
    assert client.delete(f'/absences/{absence_id}', headers=headers).status_code == 204
    with engine.connect() as conn:
        assert tuple(conn.execute(text(row), {'i': absence_id}).one()) == ('MANUAL', 'CANCELLED', True, True, None)
        after = conn.execute(text('SELECT coalesce(sum(load), 0) FROM v_teacher_load WHERE teacher_id=:t AND timeslot_id=:s'), {'t': substitute, 's': ids['slots'][1]}).scalar()
        closed = conn.execute(text('SELECT status, end_reason FROM duty_assignments WHERE absence_id=:i'), {'i': absence_id}).one()
    assert float(load) - float(after) == (1.5 if substitute == ids['t'][5] else 1.0)  # its weight given back (t6 weighs 1.5)
    assert tuple(closed) == ('CANCELLED', 'NEED_CANCELLED')
    assert absence_id not in {a['id'] for a in client.get('/absences', headers=headers).json()}


def test_legacy_absences_can_still_be_edited(migrated):
    client, headers, ids, engine = migrated
    response = client.patch(f"/absences/{ids['abs']['future_sub']}", headers=headers, json={'task_left': 'corregida'})
    assert response.status_code == 200 and response.json()['task_left'] == 'corregida'
    with engine.connect() as conn:
        assert conn.execute(text('SELECT updated_at IS NOT NULL FROM absences WHERE id=:i'), {'i': ids['abs']['future_sub']}).scalar()


def test_a_legacy_absence_with_substitute_cannot_be_cancelled_and_answers_409(migrated):
    """Its LEGACY assignment can only be released by a correction of an administrator (design
    7.6, D-25): 409 naming it, nothing partially applied and no email."""
    client, headers, ids, engine = migrated
    before = history_state(engine)
    for key in ('future_sub', 'legacy_sub'):
        response = client.delete(f"/absences/{ids['abs'][key]}", headers=headers)
        assert response.status_code == 409, key
        assert response.json()['code'] in ('COMMITMENT_REQUIRES_ADMIN', 'session_ended'), response.text
    assert history_state(engine) == before
    with engine.connect() as conn:
        assert conn.execute(text('SELECT count(*) FROM email_logs')).scalar() == 0


def test_a_legacy_absence_without_substitute_is_cancelled_with_its_record(migrated):
    client, headers, ids, engine = migrated
    absence_id = ids['abs']['future_none']
    assert client.delete(f'/absences/{absence_id}', headers=headers).status_code == 204
    with engine.connect() as conn:
        status, kind, actor = conn.execute(text(
            'SELECT a.status, o.kind, o.actor_type FROM absences a JOIN operations o ON o.id = a.cancelled_operation_id WHERE a.id = :i'), {'i': absence_id}).one()
        change = conn.execute(text("SELECT action, before->>'status', after->>'status' FROM record_changes WHERE entity_type = 'ABSENCE' AND entity_id = :i"),
                              {'i': absence_id}).all()
    assert (status, kind, actor) == ('CANCELLED', 'ABSENCE_CANCEL', 'ADMIN')
    assert [tuple(c) for c in change] == [('CANCEL', 'ACTIVE', 'CANCELLED')]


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
        assert (response.status_code, response.json()['code']) == (409, 'COMMITMENT_REQUIRES_ADMIN'), changes
    # a past one is a correction and needs its reason
    past = _put(client, headers, ids['abs']['active_past_sub'], date='2026-10-12')
    assert (past.status_code, past.json()['code']) == (422, 'reason_required')
    # moving an absence out of the closed LEGACY year is refused even without substitute
    closed = _put(client, headers, ids['abs']['august_none'], date='2026-09-07', reason='synthetic')
    assert (closed.status_code, closed.json()['code']) == (409, 'academic_year_closed')
    assert history_state(engine) == before


def test_a_correction_with_reason_moves_a_past_absence_and_annuls_its_legacy_assignment(migrated):
    """D-03 and D-05, since the LEGACY corrections of 1C.5: nothing is lost, everything is linked."""
    client, headers, ids, engine = migrated
    old = ids['abs']['active_past_sub']
    moved = _put(client, headers, old, date='2026-10-12', reason='synthetic')
    assert moved.status_code == 200 and moved.json()['id'] != old, moved.text
    with engine.connect() as conn:
        assert conn.execute(text('SELECT status FROM absences WHERE id = :i'), {'i': old}).scalar() == 'CANCELLED'
        assert conn.execute(text('SELECT replaces_absence_id FROM absences WHERE id = :i'), {'i': moved.json()['id']}).scalar() == old
        assert [tuple(r) for r in conn.execute(text(
            'SELECT d.mode, d.status, o.kind, o.reason FROM duty_assignments d JOIN operations o ON o.id = d.annulled_operation_id '
            'WHERE d.absence_id = :i'), {'i': old})] == [('LEGACY', 'ANNULLED', 'CORRECTION', 'synthetic')]


def test_other_edits_of_legacy_absences_keep_working(migrated):
    client, headers, ids, engine = migrated
    held = next(a for a in client.get('/absences', headers=headers).json() if a['id'] == ids['abs']['future_sub'])['substitute_teacher_id']
    # same date/session: task and classroom can change; the LEGACY substitute cannot be replaced
    # until the LEGACY corrections of 1C.5 (design 7.6)
    response = _put(client, headers, ids['abs']['future_sub'], task_left='otra tarea', classroom='Aula nueva')
    assert response.status_code == 200 and response.json()['substitute_teacher_id'] == held
    before = history_state(engine)
    refused = _put(client, headers, ids['abs']['future_sub'], substitute_id=ids['t'][2])
    assert refused.status_code == 409 and refused.json()['code'] == 'COMMITMENT_REQUIRES_ADMIN', refused.text
    assert history_state(engine) == before
    # an absence without historical assignment moves inside an open year: a new one replaces it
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


def test_the_history_stays_consistent_after_the_application_writes(migrated):
    """Until 1C.2 the routes only wrote the old columns and the checker reported drift. Now
    every write goes through the history and the old columns are its projection."""
    from app.history_check import run
    client, headers, ids, engine = migrated
    with engine.connect() as conn:
        assert run(conn) == ({}, {})
    # t3 holds a LEGACY substitution in that session: only an administrator can release it
    cascade = client.post('/absences', headers=headers, json={'date': str(FUTURE), 'timeslot_id': ids['slots'][0], 'absent_teacher_id': ids['t'][3],
                                                             'class_group': 'LG', 'classroom': 'LR', 'task_left': 'cascada'})
    assert cascade.status_code == 409 and cascade.json()['code'] == 'COMMITMENT_REQUIRES_ADMIN', cascade.text
    new = client.post('/absences', headers=headers, json={'date': str(FUTURE), 'timeslot_id': ids['slots'][0], 'absent_teacher_id': ids['t'][2],
                                                         'class_group': 'LG', 'classroom': 'LR', 'task_left': 'nueva'})
    assert new.status_code == 201 and new.json()['substitute_teacher_id'] is not None, new.text
    with engine.connect() as conn:
        failures, drift = run(conn)
        assert conn.execute(text("SELECT count(*) FROM absences a LEFT JOIN duty_assignments d ON d.absence_id = a.id AND d.status IN ('ASSIGNED','COMPLETED') "
                                 'WHERE a.substitute_teacher_id IS DISTINCT FROM d.teacher_id')).scalar() == 0
    assert failures == {}
    assert not any('substitute is not the live assignment' in name for name in drift), drift

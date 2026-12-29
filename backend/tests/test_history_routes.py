"""Every write of the API is one operation of the permanent history (design 2.1, 2.3 and 7.3;
Phase 1C.2): who did it, the before and after of the needs it changed, and the assignments it
opened and closed. Own in-memory database per test."""
import os
os.environ.setdefault('JWT_SECRET', 'test-secret')

from datetime import date, datetime, time, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Absence, Availability, DutyAssignment, HallwayDuty, IdempotencyKey, Operation, RecordChange, Teacher, TimeSlot
from app.services.load import all_loads
from sqlite_school import cover, open_year, recorder

DAY = '2099-09-07'  # a Monday


@pytest.fixture()
def sessions():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        open_year(db)
        db.add(TimeSlot(id=1, weekday='Monday', period_number=1, start_time=time(8, 25), end_time=time(9, 20)))
        db.add_all([Teacher(id=i, first_name='Hist', last_name=f'T{i}', email=f'hist{i}@x.test', active=True, password_hash=hash_password('password123') if i == 1 else None)
                    for i in range(1, 8)])
        db.commit()
    yield factory
    engine.dispose()


@pytest.fixture()
def client(sessions):
    def override():
        db = sessions()
        try: yield db
        finally: db.close()

    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override
    yield TestClient(app)
    if previous is None: del app.dependency_overrides[get_db]
    else: app.dependency_overrides[get_db] = previous


def login(client, email='admin@school.local', password='admin123'):
    return {'Authorization': 'Bearer ' + client.post('/auth/login', json={'email': email, 'password': password}).json()['access_token']}


@pytest.fixture()
def admin(client): return login(client)


def available(sessions, *teachers):
    with sessions() as db:
        db.add_all([Availability(teacher_id=t, timeslot_id=1, duty_type='GUARD') for t in teachers]); db.commit()


def register(client, headers, teacher=1, day=DAY, task='x'):
    return client.post('/absences', headers=headers, json={'date': day, 'timeslot_id': 1, 'absent_teacher_id': teacher, 'class_group': 'G', 'classroom': 'R', 'task_left': task})


def history(sessions, after=0):
    """Operations with id > ``after``: (id, kind, actor_type, actor_teacher_id) and their changes."""
    with sessions() as db:
        operations = [(o.id, o.kind, o.actor_type, o.actor_teacher_id) for o in db.scalars(select(Operation).where(Operation.id > after).order_by(Operation.id))]
        changes = [(c.entity_type, c.entity_id, c.action) for c in db.scalars(select(RecordChange).where(RecordChange.operation_id > after).order_by(RecordChange.id))]
        return operations, changes


def assignments(sessions, **where):
    with sessions() as db:
        return [(a.teacher_id, a.status, a.mode, a.end_reason, a.replaces_assignment_id is not None)
                for a in db.scalars(select(DutyAssignment).filter_by(**where).order_by(DutyAssignment.id))]


def test_registering_an_absence_is_one_operation_with_its_creation_and_assignment(client, admin, sessions):
    available(sessions, 2)
    body = register(client, admin).json()
    (operation,), changes = history(sessions)
    assert operation[1:] == ('ABSENCE_CREATE', 'ADMIN', None)
    assert ('ABSENCE', body['id'], 'CREATE') in changes
    assert assignments(sessions, absence_id=body['id']) == [(2, 'ASSIGNED', 'AUTO', None, False)]
    with sessions() as db:
        absence = db.get(Absence, body['id'])
        assert (absence.source, absence.status, absence.created_operation_id) == ('MANUAL', 'ACTIVE', operation[0])


def test_a_teacher_registering_their_own_absence_is_the_actor(client, sessions):
    register(client, login(client, 'hist1@x.test', 'password123'))
    (operation,), _ = history(sessions)
    assert operation[1:] == ('ABSENCE_CREATE', 'TEACHER', 1)


def test_a_substitute_who_becomes_absent_is_replaced_in_the_same_operation(client, admin, sessions):
    available(sessions, 2)
    covered = register(client, admin).json()['id']
    available(sessions, 3)
    register(client, admin, teacher=2)
    operations, _ = history(sessions)
    assert len(operations) == 2
    rows = assignments(sessions, absence_id=covered)
    assert rows == [(2, 'RELEASED', 'AUTO', 'TEACHER_ABSENT', False), (3, 'ASSIGNED', 'CASCADE', None, True)]


def test_deleting_is_a_cancellation_that_releases_the_substitute_and_is_idempotent(client, admin, sessions):
    available(sessions, 2)
    absence_id = register(client, admin).json()['id']
    last = history(sessions)[0][-1][0]
    assert client.delete(f'/absences/{absence_id}', headers=admin).status_code == 204
    (operation,), changes = history(sessions, last)
    assert operation[1] == 'ABSENCE_CANCEL' and ('ABSENCE', absence_id, 'CANCEL') in changes
    assert assignments(sessions, absence_id=absence_id) == [(2, 'CANCELLED', 'AUTO', 'NEED_CANCELLED', False)]
    with sessions() as db:
        row = db.get(Absence, absence_id)
        assert (row.status, row.cancelled_operation_id, row.substitute_teacher_id) == ('CANCELLED', operation[0], None)
    assert client.delete(f'/absences/{absence_id}', headers=admin).status_code == 204
    assert history(sessions, operation[0]) == ([], [])


@pytest.mark.parametrize('request_', ['patch', 'put', 'force-assign'])
def test_a_cancelled_absence_admits_no_other_change(client, admin, sessions, request_):
    absence_id = register(client, admin).json()['id']
    client.delete(f'/absences/{absence_id}', headers=admin)
    last = history(sessions)[0][-1][0]
    if request_ == 'patch': response = client.patch(f'/absences/{absence_id}', headers=admin, json={'task_left': 'y'})
    elif request_ == 'force-assign': response = client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': 3})
    else: response = client.put(f'/absences/{absence_id}', headers=admin, json={'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'y', 'observations': None, 'substitute_id': None})
    assert (response.status_code, response.json()['code']) == (409, 'absence_cancelled')
    assert history(sessions, last) == ([], [])


def test_editing_the_task_records_before_and_after_and_a_no_op_writes_nothing(client, admin, sessions):
    absence_id = register(client, admin, task='antes').json()['id']
    last = history(sessions)[0][-1][0]
    assert client.patch(f'/absences/{absence_id}', headers=admin, json={'task_left': 'después'}).status_code == 200
    (operation,), changes = history(sessions, last)
    assert operation[1] == 'ABSENCE_UPDATE' and changes == [('ABSENCE', absence_id, 'UPDATE')]
    with sessions() as db:
        change = db.scalar(select(RecordChange).where(RecordChange.operation_id == operation[0]))
        assert (change.before['task_left'], change.after['task_left']) == ('antes', 'después')
    assert client.patch(f'/absences/{absence_id}', headers=admin, json={'task_left': 'después'}).status_code == 200
    assert history(sessions, operation[0]) == ([], [])


def test_changing_the_substitute_closes_one_assignment_and_opens_another(client, admin, sessions):
    absence_id = register(client, admin).json()['id']
    client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': 3})
    body = {'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x', 'observations': None, 'substitute_id': 4}
    assert client.put(f'/absences/{absence_id}', headers=admin, json=body).status_code == 200
    rows = assignments(sessions, absence_id=absence_id)
    assert [(r[0], r[1], r[2], r[4]) for r in rows] == [(3, 'RELEASED', 'MANUAL', False), (4, 'ASSIGNED', 'MANUAL', True)]


def test_generating_the_corridors_is_one_operation_and_repeating_it_none(client, admin, sessions):
    available(sessions, 2, 3)
    assert client.post('/hallway-duties/generate', headers=admin, params={'day': DAY}).status_code == 200
    (operation,), _ = history(sessions)
    assert operation[1:3] == ('HALLWAY_GENERATE', 'ADMIN')
    with sessions() as db:
        posts = db.scalars(select(HallwayDuty)).all()
        assert len(posts) == 3 and {(p.source, p.generated_operation_id) for p in posts} == {('GENERATED', operation[0])}
    client.post('/hallway-duties/generate', headers=admin, params={'day': DAY})
    assert history(sessions, operation[0]) == ([], [])


@pytest.mark.parametrize('path', ['absence', 'corridors'])
def test_a_date_outside_every_academic_year_is_refused(client, admin, sessions, path):
    day = '2101-09-05'  # a Monday, after the only year
    response = register(client, admin, day=day) if path == 'absence' else client.post('/hallway-duties/generate', headers=admin, params={'day': day})
    assert (response.status_code, response.json()['code']) == (422, 'no_academic_year')
    assert history(sessions) == ([], [])


def test_a_teacher_with_pending_duties_cannot_be_deactivated(client, admin, sessions):
    """D-25: 409 naming them; once released, it is accepted."""
    absence_id = register(client, admin).json()['id']
    client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': 2})
    body = {'first_name': 'Hist', 'last_name': 'T2', 'email': 'hist2@x.test', 'active': False}
    refused = client.put('/teachers/2', headers=admin, json=body)
    assert (refused.status_code, refused.json()['code']) == (409, 'TEACHER_HAS_COMMITMENTS')
    assert [(a['activity_type'], a['date']) for a in refused.json()['assignments']] == [('SUBSTITUTION', DAY)]
    client.delete(f'/absences/{absence_id}', headers=admin)
    assert client.put('/teachers/2', headers=admin, json=body).status_code == 200


def test_the_substitution_of_an_ended_session_cannot_be_undone(client, admin, sessions, monkeypatch):
    """Design 7.6: only the corrections of an administrator (1C.3) change what already happened:
    neither cancelling, nor another substitute, nor none."""
    available(sessions, 2)
    absence_id = register(client, admin).json()['id']
    monkeypatch.setattr('app.services.sessions.now_utc', lambda: datetime(2099, 9, 7, 12, tzinfo=timezone.utc))
    last = history(sessions)[0][-1][0]
    assert client.delete(f'/absences/{absence_id}', headers=admin).status_code == 409
    body = {'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x'}
    for substitute in (3, None):
        refused = client.put(f'/absences/{absence_id}', headers=admin, json={**body, 'substitute_id': substitute})
        assert (refused.status_code, refused.json()['code']) == (422, 'reason_required')
    assert history(sessions, last) == ([], [])


def test_statistics_come_from_the_assignments(client, admin, sessions):
    available(sessions, 2)
    register(client, admin)
    with sessions() as db:
        post = HallwayDuty(date=date(2099, 9, 14), timeslot_id=1, post='GROUND')
        db.add(post); db.flush(); cover(db, post, 2, weight=1.5, rec=recorder(db)); db.commit()
    row = next(r for r in client.get('/statistics', headers=admin).json() if r['teacher']['id'] == 2)
    assert (row['total'], row['hallway_total']) == (1.0, 1.5)


def test_the_first_record_of_a_need_has_a_real_null_before(client, admin, sessions):
    """NULL, not the JSON value null: ck_record_changes_snapshots tells one from the other."""
    register(client, admin)
    with sessions() as db:
        assert db.execute(text("SELECT count(*) FROM record_changes WHERE action = 'CREATE' AND before IS NULL")).scalar() >= 1
        assert db.execute(text("SELECT count(*) FROM record_changes WHERE action = 'CREATE' AND before IS NOT NULL")).scalar() == 0


# ------------------------------------------------------------------ ended sessions (D-14, D-19)

def after_the_session(monkeypatch, hour=12):
    monkeypatch.setattr('app.services.sessions.now_utc', lambda: datetime(2099, 9, 7, hour, tzinfo=timezone.utc))


def stored(sessions):
    with sessions() as db: return [db.scalar(select(func.count()).select_from(model)) for model in (HallwayDuty, DutyAssignment, Operation, RecordChange)]


def test_an_absence_registered_after_its_session_assigns_nobody(client, admin, sessions, monkeypatch):
    """D-19 (a): it is recorded, without inventing who covered it nor who was in the corridors."""
    available(sessions, 2, 3, 4)
    after_the_session(monkeypatch)
    sent = []
    monkeypatch.setattr('app.routers.absences.send_substitution_email', lambda *a: sent.append(a))
    response = register(client, admin)
    assert (response.status_code, response.json()['substitute_teacher_id']) == (201, None)
    assert stored(sessions) == [0, 0, 1, 1] and sent == []


def test_an_absence_registered_after_a_session_its_teacher_worked_in_is_refused(client, admin, sessions, monkeypatch):
    available(sessions, 2)
    register(client, admin)
    after_the_session(monkeypatch)
    before = stored(sessions)
    refused = register(client, admin, teacher=2)
    assert (refused.status_code, refused.json()['code']) == (409, 'COMMITMENT_REQUIRES_ADMIN')
    assert stored(sessions) == before


def test_editing_an_absence_of_an_ended_session_does_not_staff_its_corridors(client, admin, sessions, monkeypatch):
    absence_id = register(client, admin).json()['id']
    available(sessions, 2, 3, 4)
    after_the_session(monkeypatch)
    before = stored(sessions)
    body = {'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x', 'observations': None, 'substitute_id': None}
    assert client.put(f'/absences/{absence_id}', headers=admin, json=body).status_code == 200
    assert stored(sessions) == before  # saving without changes writes nothing at all
    assert client.put(f'/absences/{absence_id}', headers=admin, json=body | {'task_left': 'y'}).status_code == 200
    assert stored(sessions) == [before[0], before[1], before[2] + 1, before[3] + 1]


def test_generating_the_corridors_of_a_day_leaves_its_ended_sessions_alone(client, admin, sessions, monkeypatch):
    available(sessions, 2, 3, 4)
    with sessions() as db:
        db.add(TimeSlot(id=2, weekday='Monday', period_number=2, start_time=time(15, 0), end_time=time(16, 0))); db.flush()
        db.add_all([Availability(teacher_id=t, timeslot_id=2, duty_type='GUARD') for t in (2, 3, 4)]); db.commit()
    after_the_session(monkeypatch, hour=10)  # 12:00 in Madrid
    assert client.post('/hallway-duties/generate', headers=admin, params={'day': DAY}).status_code == 200
    with sessions() as db:
        assert {d.timeslot_id for d in db.scalars(select(HallwayDuty))} == {2}
        assert {a.timeslot_id for a in db.scalars(select(DutyAssignment))} == {2}


# ------------------------------------------------------------------ a teacher cancels their own absence (D-12)

def test_a_teacher_cancels_their_own_absence_until_the_session_starts(client, admin, sessions, monkeypatch):
    available(sessions, 2)
    mine = login(client, 'hist1@x.test', 'password123')
    sent = []
    monkeypatch.setattr('app.routers.absences.send_substitution_cancelled_email', lambda db, absence, teacher_id: sent.append(teacher_id))
    absence_id = register(client, mine).json()['id']
    last = history(sessions)[0][-1][0]
    before = stored(sessions)
    monkeypatch.setattr('app.services.sessions.now_utc', lambda: datetime(2099, 9, 7, 6, 25, tzinfo=timezone.utc))  # 08:25 in Madrid: it has started
    late = client.delete(f'/absences/{absence_id}', headers=mine)
    assert (late.status_code, late.json()['code']) == (409, 'session_started')
    assert stored(sessions) == before
    monkeypatch.setattr('app.services.sessions.now_utc', lambda: datetime(2099, 9, 7, 6, 24, tzinfo=timezone.utc))
    assert client.delete(f'/absences/{absence_id}', headers=mine).status_code == 204
    assert client.delete(f'/absences/{absence_id}', headers=mine).status_code == 204  # nothing left to do
    assert [o[1:] for o in history(sessions, last)[0]] == [('ABSENCE_CANCEL', 'TEACHER', 1)]
    assert assignments(sessions, absence_id=absence_id)[0][:2] == (2, 'CANCELLED') and sent == [2]


def test_an_administrator_still_cancels_a_session_in_progress(client, admin, sessions, monkeypatch):
    absence_id = register(client, admin).json()['id']
    monkeypatch.setattr('app.services.sessions.now_utc', lambda: datetime(2099, 9, 7, 7, 0, tzinfo=timezone.utc))
    assert client.delete(f'/absences/{absence_id}', headers=admin).status_code == 204


def test_a_teacher_cannot_cancel_the_absence_of_another_one(client, admin, sessions):
    absence_id = register(client, admin, teacher=2).json()['id']
    before = stored(sessions)
    assert client.delete(f'/absences/{absence_id}', headers=login(client, 'hist1@x.test', 'password123')).status_code == 403
    assert stored(sessions) == before


# ------------------------------------------------------------------ corrections (D-03, D-05)

def edited(**changes):
    return {'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x', 'observations': None, 'substitute_id': None, **changes}


def test_moving_an_absence_cancels_it_and_registers_a_linked_one(client, admin, sessions):
    absence_id = register(client, admin).json()['id']
    client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': 2})
    last = history(sessions)[0][-1][0]
    moved = client.put(f'/absences/{absence_id}', headers=admin, json=edited(date='2099-09-14', substitute_id=2))
    assert moved.status_code == 200 and moved.json()['id'] != absence_id
    (operation,), changes = history(sessions, last)
    assert operation[1:3] == ('ABSENCE_CORRECT', 'ADMIN')
    assert [c for c in changes if c[0] == 'ABSENCE'] == [('ABSENCE', absence_id, 'CORRECT'), ('ABSENCE', moved.json()['id'], 'CORRECT')]
    with sessions() as db:
        old, new = db.get(Absence, absence_id), db.get(Absence, moved.json()['id'])
        assert (old.status, old.substitute_teacher_id, old.cancelled_operation_id) == ('CANCELLED', None, operation[0])
        assert (new.status, new.replaces_absence_id, new.created_operation_id, str(new.date)) == ('ACTIVE', absence_id, operation[0], '2099-09-14')
    assert assignments(sessions, absence_id=absence_id) == [(2, 'CANCELLED', 'MANUAL', 'NEED_CANCELLED', False)]
    assert assignments(sessions, absence_id=new.id) == [(2, 'ASSIGNED', 'MANUAL', None, False)]
    assert client.put(f'/absences/{absence_id}', headers=admin, json=edited(date='2099-09-21')).json()['code'] == 'absence_cancelled'


def test_moving_an_absence_releases_what_its_teacher_covered_in_the_new_session(client, admin, sessions):
    """As a new absence does (2.3): the duty goes to somebody else."""
    moving = register(client, admin, teacher=2).json()['id']
    covered = register(client, admin, teacher=1, day='2099-09-14').json()['id']
    client.patch(f'/absences/{covered}/force-assign', headers=admin, json={'substitute_id': 2})
    available(sessions, 3)
    assert client.put(f'/absences/{moving}', headers=admin, json=edited(date='2099-09-14')).status_code == 200
    assert assignments(sessions, absence_id=covered) == [(2, 'RELEASED', 'MANUAL', 'TEACHER_ABSENT', False), (3, 'ASSIGNED', 'CASCADE', None, True)]


@pytest.mark.parametrize('change, status', [({'substitute_id': 3}, 'ANNULLED'), ({'date': '2099-09-14'}, 'ANNULLED')], ids=['substitute', 'date'])
def test_correcting_an_ended_session_needs_a_reason_and_annuls(client, admin, sessions, monkeypatch, change, status):
    absence_id = register(client, admin).json()['id']
    client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': 2})
    after_the_session(monkeypatch)
    before, last = stored(sessions), history(sessions)[0][-1][0]
    for reason in (None, '   '):
        refused = client.put(f'/absences/{absence_id}', headers=admin, json=edited(**change, reason=reason))
        assert refused.status_code == 422 and stored(sessions) == before
    assert client.put(f'/absences/{absence_id}', headers=admin, json=edited(**change)).json()['code'] == 'reason_required'
    response = client.put(f'/absences/{absence_id}', headers=admin, json=edited(**change, reason='No fue así'))
    assert response.status_code == 200, response.text
    with sessions() as db:
        (operation,) = db.scalars(select(Operation).where(Operation.id > last)).all()
        assert (operation.kind, operation.actor_type, operation.reason) == ('CORRECTION', 'ADMIN', 'No fue así')
        first, *others = db.scalars(select(DutyAssignment).where(DutyAssignment.absence_id == absence_id).order_by(DutyAssignment.id)).all()
        assert (first.status, first.annulled_reason, first.annulled_operation_id, first.closed_operation_id) == (status, 'RECORD_ERROR', operation.id, operation.id)
        assert [(a.teacher_id, a.mode, a.replaces_assignment_id) for a in others] == ([(3, 'CORRECTION', first.id)] if 'substitute_id' in change else [])
        load = {r.teacher_id: r.load for r in all_loads(db) if r.activity_type == 'SUBSTITUTION'}
        assert load == ({3: 1.0} if 'substitute_id' in change else {})


def test_force_assign_twice_is_one_assignment_and_an_ended_session_needs_a_reason(client, admin, sessions, monkeypatch):
    absence_id = register(client, admin).json()['id']
    url, sent = f'/absences/{absence_id}/force-assign', []
    monkeypatch.setattr('app.routers.absences.send_history_corrected_email', lambda db, who, *what, covered: sent.append(who))
    after_the_session(monkeypatch)
    assert client.patch(url, headers=admin, json={'substitute_id': 2}).json()['code'] == 'reason_required'
    for _ in range(2): assert client.patch(url, headers=admin, json={'substitute_id': 2, 'reason': 'La cubrió'}).json()['substitute_teacher_id'] == 2
    assert assignments(sessions, absence_id=absence_id) == [(2, 'ASSIGNED', 'CORRECTION', None, False)] and sent == [2]
    assert client.patch(url, headers=admin, json={'substitute_id': 3, 'reason': 'x'}).status_code == 400


def test_annulling_a_duty_nobody_did_and_then_recording_the_absence(client, admin, sessions, monkeypatch):
    """How an administrator resolves a refusal of D-19."""
    available(sessions, 2)
    covered = register(client, admin).json()['id']
    with sessions() as db: duty = db.scalar(select(DutyAssignment.id).where(DutyAssignment.absence_id == covered))
    body = {'annulled_reason': 'NOT_PERFORMED', 'reason': 'También estaba ausente'}
    early = client.post(f'/assignments/{duty}/annul', headers=admin, json=body)
    assert (early.status_code, early.json()['code']) == (409, 'session_not_ended')
    after_the_session(monkeypatch)
    refused = register(client, admin, teacher=2)
    assert refused.status_code == 409 and duty in refused.json()['assignment_ids']
    for wrong in ({**body, 'reason': ' '}, {**body, 'annulled_reason': 'OTHER'}, {'annulled_reason': 'NOT_PERFORMED'}):
        assert client.post(f'/assignments/{duty}/annul', headers=admin, json=wrong).status_code == 422
    assert client.post(f'/assignments/{duty}/annul', headers=login(client, 'hist1@x.test', 'password123'), json=body).status_code == 403
    assert client.post('/assignments/999/annul', headers=admin, json=body).status_code == 404
    before = stored(sessions)
    for _ in range(2): assert client.post(f'/assignments/{duty}/annul', headers=admin, json=body).status_code == 204
    assert stored(sessions) == [before[0], before[1], before[2] + 1, before[3]]  # once
    assert register(client, admin, teacher=2).status_code == 201


def test_moving_an_absence_checks_the_kept_substitute_in_the_new_session(client, admin, sessions):
    """The substitute stays, but on the new date they have a duty that overlaps in real time."""
    with sessions() as db:
        slot = db.get(TimeSlot, 1)
        other = TimeSlot(weekday='Monday', period_number=99, start_time=slot.start_time, end_time=slot.end_time)
        db.add(other); db.commit(); other_id = other.id
    moving = register(client, admin).json()['id']
    client.patch(f'/absences/{moving}/force-assign', headers=admin, json={'substitute_id': 2})
    busy = client.post('/absences', headers=admin, json={'date': '2099-09-14', 'timeslot_id': other_id, 'absent_teacher_id': 3, 'class_group': 'H',
                                                         'classroom': 'S', 'task_left': 'y'}).json()['id']
    assert client.patch(f'/absences/{busy}/force-assign', headers=admin, json={'substitute_id': 2}).status_code == 200
    before = stored(sessions)
    assert client.put(f'/absences/{moving}', headers=admin, json=edited(date='2099-09-14', substitute_id=2)).status_code == 409
    assert stored(sessions) == before


# ------------------------------------------------------------------ the sync service (5.6, D-17, D-29)
SYNC_TOKEN = 'synthetic-sync-credential-0123456789'


@pytest.fixture()
def sync(monkeypatch):
    monkeypatch.setenv('SYNC_API_TOKEN', SYNC_TOKEN)
    return {'Authorization': f'Bearer {SYNC_TOKEN}'}


def imported(client, sync, ref='101', **changes):
    return client.post('/absences', headers=sync, json={'date': DAY, 'timeslot_id': 1, 'absent_teacher_id': 1, 'class_group': 'G', 'classroom': 'R',
                                                        'task_left': 'x', 'external_ref': ref, **changes})


def test_the_sync_credential_only_does_what_an_import_needs(client, admin, sync, sessions):
    assert client.get('/teachers', headers=sync).status_code == client.get('/timeslots', headers=sync).status_code == 200
    refused = [client.get('/absences', headers=sync), client.get('/dashboard', headers=sync), client.get('/statistics', headers=sync),
               client.post('/admin/sync-educamadrid', headers=sync), client.delete('/absences/1', headers=sync), client.get('/me', headers=sync),
               client.patch('/absences/1/force-assign', headers=sync, json={'substitute_id': 2})]
    assert [r.status_code for r in refused] == [403] * len(refused)
    assert refused[0].json()['code'] == 'sync_not_allowed'


@pytest.mark.parametrize('configured', ['', '   ', 'short', 'replace-with-a-long-random-secret'])
def test_without_a_real_token_there_is_no_sync_credential(client, monkeypatch, configured):
    monkeypatch.setenv('SYNC_API_TOKEN', configured)
    for sent in (configured, configured.strip(), 'x' * 40):
        assert client.get('/teachers', headers={'Authorization': f'Bearer {sent}'}).status_code == 401


def test_an_import_is_recorded_as_the_sync_service_and_repeated_without_a_second_absence(client, admin, sync, sessions):
    first = imported(client, sync)
    assert first.status_code == 201, first.text
    with sessions() as db:
        absence = db.scalars(select(Absence)).one()
        assert (absence.source, absence.external_ref) == ('SYNC', '101')
        assert [(o.kind, o.actor_type, o.actor_teacher_id) for o in db.scalars(select(Operation))] == [('ABSENCE_CREATE', 'SYNC', None)]
    before = stored(sessions)
    again = imported(client, sync)
    assert (again.status_code, again.json()) == (201, first.json()) and again.headers['Idempotent-Replayed'] == 'true'
    with sessions() as db: db.query(IdempotencyKey).delete(); db.commit()  # the key expires (I-08)
    later = imported(client, sync, task_left='changed meanwhile')
    assert (later.status_code, later.json()['id']) == (200, first.json()['id'])
    assert stored(sessions) == before
    assert imported(client, sync, ref='102', class_group='Other').status_code == 201


def test_a_cancelled_import_never_comes_back(client, admin, sync, sessions):
    absence_id = imported(client, sync).json()['id']
    assert client.delete(f'/absences/{absence_id}', headers=admin).status_code == 204
    for expire in (False, True):
        if expire:
            with sessions() as db: db.query(IdempotencyKey).delete(); db.commit()
        assert imported(client, sync).json()['id'] == absence_id
    with sessions() as db: assert [a.status for a in db.scalars(select(Absence))] == ['CANCELLED']


def test_the_external_reference_belongs_to_the_sync_service(client, admin, sync, sessions):
    assert imported(client, admin).status_code == 422
    assert register(client, sync).status_code == 422
    assert imported(client, sync, ref='with space').status_code == 422
    assert stored(sessions)[0] == 0


# ------------------------------------------------------------------ emails (D-15, H-08)

@pytest.fixture()
def mails(monkeypatch):
    sent = []
    for name, kind in (('send_substitution_email', 'new'), ('send_substitution_cancelled_email', 'cancelled'), ('send_absence_updated_email', 'updated')):
        monkeypatch.setattr(f'app.routers.absences.{name}', lambda db, absence, who, kind=kind: sent.append((kind, absence.id, who)))
    monkeypatch.setattr('app.routers.absences.send_history_corrected_email',
                        lambda db, who, day, slot, what, *, covered: sent.append(('corrected', what, who, covered)))
    return sent


def test_who_loses_a_substitution_in_a_cascade_is_told(client, admin, sessions, mails):
    covered = register(client, admin).json()['id']
    client.patch(f'/absences/{covered}/force-assign', headers=admin, json={'substitute_id': 2})
    available(sessions, 3)
    mails.clear()
    own = register(client, admin, teacher=2).json()['id']  # teacher 2 is absent too: 3 takes over
    assert mails == [('cancelled', covered, 2), ('new', covered, 3)]
    mails.clear()
    client.patch(f'/absences/{own}/force-assign', headers=admin, json={'substitute_id': 3})  # nobody else is left for the first
    assert mails == [('cancelled', covered, 3), ('new', own, 3)]


def test_a_correction_of_an_ended_session_is_not_announced_as_a_duty_to_come(client, admin, sessions, mails, monkeypatch):
    absence_id = register(client, admin).json()['id']
    client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': 2})
    after_the_session(monkeypatch); mails.clear()
    what = 'sustitución en G, aula R'
    client.put(f'/absences/{absence_id}', headers=admin, json=edited(substitute_id=3, reason='x'))
    assert mails == [('corrected', what, 2, False), ('corrected', what, 3, True)]
    with sessions() as db: duty = db.scalar(select(DutyAssignment.id).where(DutyAssignment.teacher_id == 3))
    mails.clear()
    for _ in range(2): client.post(f'/assignments/{duty}/annul', headers=admin, json={'annulled_reason': 'NOT_PERFORMED', 'reason': 'x'})
    assert mails == [('corrected', what, 3, False)]


def test_emails_go_to_whom_the_operation_assigned_and_not_to_whoever_is_there_later(client, admin, sessions, monkeypatch):
    """H-08: sending is slow, and another administrator changes the substitute meanwhile."""
    covered = register(client, admin).json()['id']
    client.patch(f'/absences/{covered}/force-assign', headers=admin, json={'substitute_id': 2})
    available(sessions, 3)
    sent = []

    def slow(db, absence, who):
        sent.append(who)
        with sessions() as other: other.get(Absence, covered).substitute_teacher_id = 1; other.commit()
    for name in ('send_substitution_email', 'send_substitution_cancelled_email'): monkeypatch.setattr(f'app.routers.absences.{name}', slow)
    register(client, admin, teacher=2)
    assert sent == [2, 3]


def test_the_correction_email_says_what_changed_and_not_why(client, sessions, monkeypatch):
    from datetime import date
    from app.services import send_history_corrected_email
    delivered = []
    monkeypatch.setattr('app.services.notifications._deliver_email', lambda db, message, context: delivered.append(message) or True)
    with sessions() as db:
        for covered in (True, False): assert send_history_corrected_email(db, 1, date(2099, 9, 7), 1, 'pasillo, Planta baja', covered=covered)
        assert not send_history_corrected_email(db, 999, date(2099, 9, 7), 1, 'x', covered=True)
    texts = [m.get_content() for m in delivered]
    assert 'figura ahora como hecha por ti' in texts[0] and 'ya no figura como hecha por ti' in texts[1] and '2099-09-07' in delivered[0]['Subject']


@pytest.mark.parametrize('failures, status', [(1, 201), (2, 201), (3, 503)])
def test_a_request_that_loses_a_deadlock_runs_again_whole(client, sessions, admin, monkeypatch, failures, status):
    """Design 4.4: twice more at most, then 503; the lost attempts leave nothing behind."""
    from sqlalchemy.exc import OperationalError
    import app.routers.absences as routes
    available(sessions, 2)
    lost = Exception('x'); lost.sqlstate = '40P01'
    real, calls = routes.assign_hallway_duties, []
    def fails(*args):
        real(*args); calls.append(1)
        if len(calls) <= failures: raise OperationalError('x', None, lost)
    monkeypatch.setattr(routes, 'assign_hallway_duties', fails)
    answer = TestClient(app, raise_server_exceptions=False).post('/absences', headers=admin, json={
        'date': DAY, 'timeslot_id': 1, 'absent_teacher_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x'})
    assert answer.status_code == status and len(calls) == min(failures + 1, 3)
    with sessions() as db: assert db.scalar(select(func.count()).select_from(Absence)) == (status == 201)
    if status == 503: assert (answer.json()['code'], answer.headers['Retry-After']) == ('CONCURRENT_CHANGE', '2')


def test_an_identical_absence_is_refused_with_its_own_code(client, sessions, admin):
    assert register(client, admin).status_code == 201
    again = register(client, admin)
    assert (again.status_code, again.json().get('code')) == (409, 'DUPLICATE_ABSENCE') and 'idéntica' in again.json()['detail']
    with sessions() as db: assert db.scalar(select(func.count()).select_from(Absence)) == 1


# ------------------------------------------------------------------ 030, R2-03, R2-04 and R2-07

@pytest.fixture()
def updates(monkeypatch):
    sent = []
    monkeypatch.setattr('app.routers.absences.send_absence_updated_email', lambda db, absence, teacher: sent.append(teacher))
    return sent


def ended_absence(client, admin, sessions, monkeypatch, substitute=2):
    absence_id = register(client, admin).json()['id']
    if substitute: client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': substitute})
    monkeypatch.setattr('app.services.sessions.now_utc', lambda: datetime(2099, 9, 7, 12, tzinfo=timezone.utc))
    return absence_id


def leaves(sessions, teacher):
    with sessions() as db: db.get(Teacher, teacher).active = False; db.commit()


def test_r203_a_past_absence_is_corrected_although_its_substitute_left(client, admin, sessions, monkeypatch):
    absence_id = ended_absence(client, admin, sessions, monkeypatch)
    leaves(sessions, 2)
    body = {'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'otra', 'substitute_id': 2}
    saved = client.put(f'/absences/{absence_id}', headers=admin, json=body)
    assert (saved.status_code, saved.json()['task_left']) == (200, 'otra'), saved.text
    leaves(sessions, 3)  # and somebody who is no longer here did cover it
    assert client.put(f'/absences/{absence_id}', headers=admin, json={**body, 'substitute_id': 3, 'reason': 'x'}).status_code == 200
    assert {t['id'] for t in client.get(f'/sessions/{DAY}/1/teachers-status', headers=admin).json()} >= {2, 3}


def test_r203_nobody_inactive_is_sent_to_a_session_to_come(client, admin, sessions):
    absence_id = register(client, admin).json()['id']
    leaves(sessions, 2)
    body = {'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x', 'substitute_id': 2}
    assert client.put(f'/absences/{absence_id}', headers=admin, json=body).status_code == 422
    assert client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': 2}).status_code == 422
    assert 2 not in {t['id'] for t in client.get(f'/sessions/{DAY}/1/teachers-status', headers=admin).json()}


def test_r204_only_a_change_of_a_session_to_come_is_announced(client, admin, sessions, monkeypatch, updates):
    absence_id = register(client, admin).json()['id']
    client.patch(f'/absences/{absence_id}/force-assign', headers=admin, json={'substitute_id': 2})
    last = history(sessions)[0][-1][0]
    assert client.patch(f'/absences/{absence_id}', headers=admin, json={'task_left': 'x'}).status_code == 200
    assert updates == [] and history(sessions, last) == ([], [])  # the same task
    client.patch(f'/absences/{absence_id}', headers=admin, json={'task_left': 'otra'})
    assert updates == [2]
    monkeypatch.setattr('app.services.sessions.now_utc', lambda: datetime(2099, 9, 7, 12, tzinfo=timezone.utc))
    assert client.patch(f'/absences/{absence_id}', headers=admin, json={'task_left': 'por la tarde'}).status_code == 200
    assert updates == [2]


@pytest.mark.parametrize('ended', [False, True])
def test_r207_in_a_closed_year_only_a_correction_assigns(client, admin, sessions, monkeypatch, ended):
    available(sessions, 4)
    with sessions() as db: db.execute(text("UPDATE academic_years SET status = 'CLOSED'")); db.commit()
    absence_id = ended_absence(client, admin, sessions, monkeypatch, None) if ended else register(client, admin).json()['id']
    assert assignments(sessions) == []  # neither a substitute nor corridors by themselves
    url, body = f'/absences/{absence_id}', {'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x', 'substitute_id': 2}
    for refused in (client.patch(url + '/force-assign', headers=admin, json={'substitute_id': 2}), client.put(url, headers=admin, json=body)):
        assert (refused.status_code, refused.json()['code']) == (422, 'reason_required')
    assert assignments(sessions) == []
    assert client.patch(url + '/force-assign', headers=admin, json={'substitute_id': 2, 'reason': 'La cubrió'}).status_code == 200
    assert client.put(url, headers=admin, json={**body, 'substitute_id': 3, 'reason': 'Fue otro'}).status_code == 200
    assert [(t, m) for t, s, m, *_ in assignments(sessions) if s == 'ASSIGNED'] == [(3, 'CORRECTION')]
    assert {k for _, k, *_ in history(sessions)[0]} == {'ABSENCE_CREATE', 'CORRECTION'}

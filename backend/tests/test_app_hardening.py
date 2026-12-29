"""Application hardening of Phase 1C.0b on SQLite: cancelled needs occupy nobody (AUD-04),
an absence moved by another request while waiting for the lock answers 409 (AUD-03), corridor
generation tells a weekend from a school day without sessions (AUD-06), the ORM leaves the
history columns of availability out of its INSERT, and database errors hide their parameters.
The real concurrency and the PostgreSQL triggers are covered in tests/integration.
"""
import os
os.environ.setdefault('JWT_SECRET', 'test-secret')

from datetime import date, time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, engine as application_engine, get_db
from app.main import app
from app.models import Absence, Availability, ClassGroup, Classroom, DutyAssignment, HallwayDuty, Teacher, TimeSlot
from app.services.sessions import absent_teacher_ids, busy_teacher_ids, overlapping_commitments, teacher_absent_in
from sqlite_school import cover, open_year

MONDAY = date(2099, 9, 7)
NEXT_MONDAY = date(2099, 9, 14)
P1, P2, ODD = 1, 2, 3  # Monday sessions, and a Tuesday one overlapping P1 in clock time


@pytest.fixture()
def sessions():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        open_year(db)
        db.add_all([TimeSlot(id=P1, weekday='Monday', period_number=1, start_time=time(8, 25), end_time=time(9, 20)),
                    TimeSlot(id=P2, weekday='Monday', period_number=2, start_time=time(9, 20), end_time=time(10, 15)),
                    TimeSlot(id=ODD, weekday='Tuesday', period_number=1, start_time=time(9, 0), end_time=time(9, 30)),
                    ClassGroup(id=1, name='G'), Classroom(id=1, name='R')]
                   + [Teacher(id=i, first_name='Hard', last_name=f'Teacher{i}', email=f'hard{i}@x.test', active=True) for i in range(1, 5)])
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


@pytest.fixture()
def headers(client):
    token = client.post('/auth/login', json={'email': 'admin@school.local', 'password': 'admin123'}).json()['access_token']
    return {'Authorization': f'Bearer {token}'}


# --- AUD-04 -------------------------------------------------------------------------------------

@pytest.mark.parametrize('status, counts', [('ACTIVE', True), (None, True), ('CANCELLED', False)])
def test_only_needs_not_cancelled_occupy_their_teachers(sessions, status, counts):
    with sessions() as db:
        needs = [Absence(date=MONDAY, timeslot_id=ODD, absent_teacher_id=1, class_group_id=1, classroom_id=1, task_left='x'),
                    HallwayDuty(date=MONDAY, timeslot_id=ODD, post='GROUND')]
        db.add_all(needs); db.flush()
        for need, teacher in zip(needs, (2, 3)): cover(db, need, teacher)
        # Core UPDATE: the ORM replaces an explicit None by the server default on INSERT.
        db.execute(update(Absence).values(status=status)); db.execute(update(HallwayDuty).values(status=status))
        db.commit()
        assert db.scalars(absent_teacher_ids(MONDAY, P1)).all() == ([1] if counts else [])
        # The assignments, not the status of the need, say who is busy (Phase 1C.2); a cancelled
        # need cannot keep one, which the database checks (015).
        assert sorted(db.scalars(busy_teacher_ids(MONDAY, P1))) == [2, 3]
        db.execute(update(DutyAssignment).values(status='ASSIGNED' if counts else 'RELEASED')); db.commit()
        assert sorted(db.scalars(busy_teacher_ids(MONDAY, P1))) == ([2, 3] if counts else [])
        assert len(overlapping_commitments(db, 2, MONDAY, P1)) == (1 if counts else 0)
        assert len(overlapping_commitments(db, 3, MONDAY, P1)) == (1 if counts else 0)
        assert teacher_absent_in(db, 1, MONDAY, P1) is counts


# --- AUD-03 -------------------------------------------------------------------------------------

def request_flow(client, headers, flow, absence_id):
    url = f'/absences/{absence_id}'
    if flow == 'delete': return client.delete(url, headers=headers)
    if flow == 'force-assign': return client.patch(f'{url}/force-assign', headers=headers, json={'substitute_id': 4})
    return client.put(url, headers=headers, json={'date': str(MONDAY), 'timeslot_id': P1, 'class_group': 'G', 'classroom': 'R',
                                                  'task_left': 'edited', 'observations': None, 'substitute_id': 4})


def change_while_waiting_for_the_lock(monkeypatch, sessions, **values):
    """Another session commits ``values`` after the request read the absence and before it
    reads it again, which is what waiting for the lock allows in PostgreSQL."""
    def lock(_db, *_sessions):
        with sessions() as other:
            other.execute(update(Absence).values(**values)); other.commit()
    monkeypatch.setattr('app.routers.absences.lock_sessions', lock)
    for name in ('send_absence_updated_email', 'send_substitution_cancelled_email', 'send_substitution_email'):
        monkeypatch.setattr(f'app.routers.absences.{name}', lambda *args: None)


def pending_absence(sessions) -> int:
    with sessions() as db:
        absence = Absence(date=MONDAY, timeslot_id=P1, absent_teacher_id=1, class_group_id=1, classroom_id=1, task_left='original')
        db.add(absence); db.commit()
        return absence.id


@pytest.mark.parametrize('change', [{'date': NEXT_MONDAY}, {'timeslot_id': P2}])
@pytest.mark.parametrize('flow', ['delete', 'force-assign', 'put'])
def test_an_absence_moved_by_another_request_answers_409_and_changes_nothing(client, headers, sessions, monkeypatch, flow, change):
    absence_id = pending_absence(sessions)
    change_while_waiting_for_the_lock(monkeypatch, sessions, **change)
    response = request_flow(client, headers, flow, absence_id)
    assert response.status_code == 409
    assert response.json()['code'] == 'absence_moved_concurrently' and 'No se ha guardado' in response.json()['detail']
    with sessions() as db:
        row = db.get(Absence, absence_id)
        expected = {'date': MONDAY, 'timeslot_id': P1, **change}
        assert (row.date, row.timeslot_id, row.substitute_teacher_id, row.task_left) == (expected['date'], expected['timeslot_id'], None, 'original')
        assert db.scalar(select(func.count()).select_from(DutyAssignment)) == 0
        assert db.scalar(select(func.count()).select_from(HallwayDuty)) == 0


@pytest.mark.parametrize('flow, status', [('delete', 204), ('force-assign', 200), ('put', 200)])
def test_another_change_of_the_absence_is_not_a_conflict(client, headers, sessions, monkeypatch, flow, status):
    absence_id = pending_absence(sessions)
    change_while_waiting_for_the_lock(monkeypatch, sessions, observations='changed meanwhile')
    assert request_flow(client, headers, flow, absence_id).status_code == status


# --- AUD-06 -------------------------------------------------------------------------------------

@pytest.mark.parametrize('day, name, code, weekend', [
    ('2099-09-09', 'miércoles', 'no_sessions_configured', False),
    ('2099-09-12', 'sábado', 'weekend_no_sessions', True),
    ('2099-09-13', 'domingo', 'weekend_no_sessions', True),
])
def test_generation_tells_a_weekend_from_a_day_without_sessions(client, headers, sessions, day, name, code, weekend):
    response = client.post('/hallway-duties/generate', headers=headers, params={'day': day})
    assert response.status_code == 422 and response.json()['code'] == code
    assert name in response.json()['detail'] and ('fin de semana' in response.json()['detail']) is weekend
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(HallwayDuty)) == 0


# --- INSERT of availability, and parameters in database errors ----------------------------------

def test_the_orm_leaves_the_history_columns_of_availability_out_of_its_insert(sessions):
    statements = []
    with sessions() as db:
        event.listen(db.get_bind(), 'before_cursor_execute', lambda conn, cursor, statement, *rest: statements.append(statement))
        db.add(Availability(teacher_id=1, timeslot_id=P1, duty_type='GUARD')); db.commit()
    inserts = [s.split('VALUES')[0] for s in statements if s.startswith('INSERT INTO availability')]
    assert len(inserts) == 1 and 'teacher_id' in inserts[0]
    assert not [c for c in ('academic_year_id', 'valid_from', 'valid_to') if c in inserts[0]]


def test_database_errors_of_the_application_engine_hide_their_parameters():
    with application_engine.connect() as conn:
        with pytest.raises(OperationalError) as error:
            conn.execute(text('SELECT :value FROM missing_table'), {'value': 'ana.garcia@x.test'})
    assert 'ana.garcia@x.test' not in str(error.value) and 'hide_parameters' in str(error.value)

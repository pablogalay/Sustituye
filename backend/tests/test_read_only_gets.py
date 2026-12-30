"""Every GET endpoint must be a pure read: calling it, as an administrator or as a
teacher and for past, present, future or weekend dates, must leave every table exactly
as it was. In particular corridor rosters are never created, staffed or reshuffled by
looking at them, so viewing a day cannot change the load counters.

Uses its own isolated in-memory SQLite database (via dependency_overrides)."""
import os
os.environ.setdefault('JWT_SECRET', 'test-secret')

from datetime import date, time, timedelta

import httpx
import pyrage
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_password
from app.core.clock import today_local
from app.database import Base, get_db
from app.main import app
from app.models import Absence, Availability, ClassGroup, Classroom, EmailLog, HallwayDuty, Teacher, TimeSlot
from sqlite_school import cover, open_year

engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base.metadata.create_all(engine)
client = TestClient(app)

PAST_MONDAY = date(2026, 9, 7)
FUTURE_MONDAY = date(2099, 9, 7)
SATURDAY = date(2026, 9, 12)


def _override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture(autouse=True, scope='module')
def _use_isolated_database():
    app.dependency_overrides[get_db] = _override_get_db
    yield
    del app.dependency_overrides[get_db]


with TestingSessionLocal() as _db:
    open_year(_db)
    _slots = [TimeSlot(weekday=day, period_number=1, start_time=time(8, 25), end_time=time(9, 20)) for day in ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')]
    _db.add_all(_slots)
    _teachers = [Teacher(first_name=f'T{i}', last_name=f'L{i}', email=f't{i}@readonly.test', active=True, password_hash=hash_password('password123')) for i in range(1, 6)]
    _db.add_all(_teachers + [ClassGroup(name='G1'), Classroom(name='R1')])
    _db.flush()
    _db.add_all([Availability(teacher_id=t.id, timeslot_id=s.id, duty_type='GUARD') for t in _teachers for s in _slots])
    _covered = Absence(date=PAST_MONDAY, timeslot_id=_slots[0].id, absent_teacher_id=_teachers[0].id, class_group_id=1, classroom_id=1, task_left='x')
    # A stored past roster whose teacher has since been deactivated: the old code would
    # have released and replaced them on read, rewriting what actually happened.
    _post = HallwayDuty(date=PAST_MONDAY, timeslot_id=_slots[0].id, post='GROUND')
    _db.add_all([_covered, _post]); _db.flush()
    cover(_db, _covered, _teachers[1].id); cover(_db, _post, _teachers[4].id)
    _db.add(EmailLog(recipient_email='t2@readonly.test', subject='s', status='SUCCESS'))
    _db.commit()
    _teachers[4].active = False
    _db.commit()
    MONDAY_SLOT = _slots[0].id
    TEACHER_ID = _teachers[0].id


def _snapshot():
    with TestingSessionLocal() as db:
        db.execute(text("DELETE FROM operations WHERE kind = 'BACKUP_EXPORT'"))  # rolled back: only this reading ignores them
        return {table.name: sorted(tuple(row) for row in db.execute(select(table)).all()) for table in Base.metadata.sorted_tables}


def _headers(role):
    credentials = {'email': 'admin@school.local', 'password': 'admin123'} if role == 'admin' else {'email': 't1@readonly.test', 'password': 'password123'}
    return {'Authorization': f"Bearer {client.post('/auth/login', json=credentials).json()['access_token']}"}


def _get_paths():
    today = today_local()
    paths = ['/auth/me', '/teachers', '/timeslots', '/groups', '/classrooms', '/availability', '/absences', '/statistics', '/dashboard',
             '/admin/email-logs', '/admin/sync-pending', '/admin/scheduler-runs', '/school-closures', '/assignments?ids=1&ids=2', '/reports/guard-duty.pdf', '/backup/export', '/backup/export/v2', '/hallway-duties',
             f'/sessions/{PAST_MONDAY}/{MONDAY_SLOT}/teachers-status']
    for day in (PAST_MONDAY, today, today + timedelta(days=1), FUTURE_MONDAY, SATURDAY):
        paths.append(f'/hallway-duties?day={day}')
    return paths


def test_every_get_route_of_the_app_is_covered():
    """Guards against a new GET endpoint being added without a read-only check."""
    covered = {path.split('?')[0] for path in _get_paths()}
    declared = {route.path for route in app.routes if 'GET' in getattr(route, 'methods', set()) and route.path not in {'/docs', '/docs/oauth2-redirect', '/openapi.json', '/redoc'}}
    normalised = {p if not p.startswith('/sessions/') else '/sessions/{day}/{timeslot_id}/teachers-status' for p in covered}
    assert declared <= normalised, declared - normalised


# Format 1 export is retired (step b10): 410 for an administrator. Format 2 is a real export
# here (a recipient key is configured): the only GET that writes, one operation BACKUP_EXPORT
# with every other table untouched (design 8.6).
EXPECTED_STATUS = {'/backup/export': (410, 403)}


@pytest.mark.parametrize('role', ['admin', 'teacher'])
def test_get_endpoints_never_modify_the_database(role, monkeypatch):
    monkeypatch.setenv('BACKUP_RECIPIENT', str(pyrage.x25519.Identity.generate().to_public()))
    monkeypatch.setattr('app.routers.admin.httpx.get', lambda *args, **kwargs: httpx.Response(200, json=[]))  # the sync service
    headers = _headers(role)
    before = _snapshot()
    for path in _get_paths():
        response = client.get(path, headers=headers)
        assert response.status_code in EXPECTED_STATUS.get(path, (200, 403)), (path, response.status_code, response.text)
        assert _snapshot() == before, f'GET {path} modified the database'


def test_existing_past_roster_is_returned_as_stored():
    body = client.get('/hallway-duties', headers=_headers('admin'), params={'day': str(PAST_MONDAY)}).json()
    ground = next(x for x in body['duties'] if x['timeslot_id'] == MONDAY_SLOT and x['post'] == 'GROUND')
    assert ground['generated'] is True and ground['teacher_id'] == 5  # the now-inactive teacher stays recorded
    others = [x for x in body['duties'] if not (x['timeslot_id'] == MONDAY_SLOT and x['post'] == 'GROUND')]
    assert others and all(not x['generated'] and x['id'] is None and x['teacher_id'] is None for x in others)
    assert body['pending_count'] == len(others)


def test_dashboard_reports_pending_posts_without_creating_them():
    body = client.get('/dashboard', headers=_headers('admin')).json()
    assert body['date'] == today_local().isoformat()
    assert body['hallway_pending_count'] == sum(not x['generated'] for x in body['hallway_duties'])
    assert body['hallway_uncovered_count'] == sum(x['generated'] and x['teacher_id'] is None for x in body['hallway_duties'])


def test_generation_is_an_explicit_admin_write():
    headers = _headers('admin')
    assert client.post('/hallway-duties/generate', headers=_headers('teacher'), params={'day': str(FUTURE_MONDAY)}).status_code == 403
    before = _snapshot()
    response = client.post('/hallway-duties/generate', headers=headers, params={'day': str(FUTURE_MONDAY)})
    assert response.status_code == 200
    assert response.json()['pending_count'] == 0
    assert _snapshot() != before
    # Generating twice keeps the roster of teachers who are still free.
    again = client.post('/hallway-duties/generate', headers=headers, params={'day': str(FUTURE_MONDAY)}).json()
    assert again == response.json()


def test_past_days_cannot_be_generated():
    before = _snapshot()
    response = client.post('/hallway-duties/generate', headers=_headers('admin'), params={'day': str(PAST_MONDAY)})
    assert response.status_code == 409
    assert _snapshot() == before

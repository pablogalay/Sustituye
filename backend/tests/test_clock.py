"""Time handling: "today" is always the Madrid calendar date, instants are UTC with an
explicit offset, and activity dates travel through the API unchanged. Covers the hours
around midnight and both daylight-saving transitions (last Sunday of March and of
October), where a UTC or server-local date would be off by one day."""
import os
os.environ.setdefault('JWT_SECRET', 'test-secret')

from datetime import date, datetime, time, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.backup import _deserialize_value
from app.core import clock
from app.core.clock import ensure_utc, local_date, today_local
from app.database import Base, get_db
from app.main import app
from app.models import Absence, EmailLog, Teacher, TimeSlot
from app.schemas import AbsenceOut, EmailLogOut
from sqlite_school import open_year

UTC = timezone.utc


@pytest.mark.parametrize('instant, expected', [
    # Winter (CET, UTC+1): 23:30 UTC is already 00:30 of the next day in Madrid.
    (datetime(2026, 12, 5, 22, 59, tzinfo=UTC), date(2026, 12, 5)),
    (datetime(2026, 12, 5, 23, 0, tzinfo=UTC), date(2026, 12, 6)),
    (datetime(2026, 12, 5, 23, 30, tzinfo=UTC), date(2026, 12, 6)),
    # Summer (CEST, UTC+2): the local day starts at 22:00 UTC.
    (datetime(2026, 7, 1, 21, 59, tzinfo=UTC), date(2026, 7, 1)),
    (datetime(2026, 7, 1, 22, 0, tzinfo=UTC), date(2026, 7, 2)),
    # Spring forward, Sunday 29 March 2026 at 01:00 UTC (02:00 -> 03:00 local).
    (datetime(2026, 3, 28, 22, 59, tzinfo=UTC), date(2026, 3, 28)),
    (datetime(2026, 3, 28, 23, 0, tzinfo=UTC), date(2026, 3, 29)),
    (datetime(2026, 3, 29, 21, 59, tzinfo=UTC), date(2026, 3, 29)),
    (datetime(2026, 3, 29, 22, 0, tzinfo=UTC), date(2026, 3, 30)),
    # Fall back, Sunday 25 October 2026 at 01:00 UTC (03:00 -> 02:00 local).
    (datetime(2026, 10, 24, 21, 59, tzinfo=UTC), date(2026, 10, 24)),
    (datetime(2026, 10, 24, 22, 0, tzinfo=UTC), date(2026, 10, 25)),
    (datetime(2026, 10, 25, 22, 59, tzinfo=UTC), date(2026, 10, 25)),
    (datetime(2026, 10, 25, 23, 0, tzinfo=UTC), date(2026, 10, 26)),
    # New year's eve: the year changes in Madrid before it does in UTC.
    (datetime(2026, 12, 31, 23, 15, tzinfo=UTC), date(2027, 1, 1)),
])
def test_today_local_follows_madrid_calendar(instant, expected):
    assert today_local(instant) == expected
    assert local_date(instant) == expected


def test_today_local_accepts_other_offsets_and_naive_utc():
    assert today_local(datetime(2026, 12, 6, 0, 30, tzinfo=timezone(timedelta(hours=1)))) == date(2026, 12, 6)
    assert today_local(datetime(2026, 12, 5, 23, 30)) == date(2026, 12, 6)  # naive means UTC


def test_ensure_utc_tags_naive_and_converts_aware_values():
    assert ensure_utc(datetime(2026, 1, 1, 10, 0)) == datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    assert ensure_utc(datetime(2026, 1, 1, 11, 0, tzinfo=timezone(timedelta(hours=1)))) == datetime(2026, 1, 1, 10, 0, tzinfo=UTC)


def test_instants_are_serialised_with_a_utc_offset():
    naive = datetime(2026, 3, 29, 0, 30)
    out = AbsenceOut(id=1, date=date(2026, 3, 29), timeslot_id=1, absent_teacher_id=1, class_group_id=1, classroom_id=1, task_left='x',
                     observations=None, substitute_teacher_id=None, created_at=naive).model_dump(mode='json')
    assert out['created_at'] == '2026-03-29T00:30:00Z'
    assert out['date'] == '2026-03-29'  # activity dates are never shifted
    log = EmailLogOut(id=1, recipient_email='a@b', subject='s', sent_at=datetime(2026, 7, 1, 23, 0, tzinfo=timezone(timedelta(hours=2))), status='SUCCESS', error_message=None)
    assert log.model_dump(mode='json')['sent_at'] == '2026-07-01T21:00:00Z'


def test_new_rows_record_aware_utc_instants():
    before = datetime.now(UTC)
    assert Absence.__table__.c.created_at.type.timezone and EmailLog.__table__.c.sent_at.type.timezone
    stamp = Absence.__table__.c.created_at.default.arg(None)
    assert stamp.tzinfo is not None and stamp.utcoffset() == timedelta(0) and stamp >= before


def test_backup_restores_legacy_naive_instants_as_utc():
    column = Absence.__table__.c.created_at
    assert _deserialize_value(column, '2026-03-29T00:30:00') == datetime(2026, 3, 29, 0, 30, tzinfo=UTC)
    assert _deserialize_value(column, '2026-03-29T00:30:00+00:00') == datetime(2026, 3, 29, 0, 30, tzinfo=UTC)
    assert _deserialize_value(Absence.__table__.c.date, '2026-03-29') == date(2026, 3, 29)


# --- endpoints use the Madrid date, not the UTC or server date -----------------------

engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base.metadata.create_all(engine)
client = TestClient(app)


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
    _db.add_all([TimeSlot(weekday=day, period_number=1, start_time=time(8, 25), end_time=time(9, 20)) for day in ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')])
    _db.add(Teacher(first_name='Clock', last_name='Teacher', email='clock@x.test', active=True))
    _db.commit()


def _admin():
    token = client.post('/auth/login', json={'email': 'admin@school.local', 'password': 'admin123'}).json()['access_token']
    return {'Authorization': f'Bearer {token}'}


def _pin_now(monkeypatch, instant):
    monkeypatch.setattr(clock, 'now_utc', lambda: instant)


def test_default_hallway_day_is_the_madrid_date_just_after_midnight(monkeypatch):
    # 23:30 UTC on Friday 4 Dec 2026 is 00:30 on Saturday 5 Dec in Madrid.
    _pin_now(monkeypatch, datetime(2026, 12, 4, 23, 30, tzinfo=UTC))
    body = client.get('/hallway-duties', headers=_admin()).json()
    assert body['date'] == '2026-12-05' and body['duties'] == []


def test_dashboard_date_during_the_fall_back_transition(monkeypatch):
    _pin_now(monkeypatch, datetime(2026, 10, 25, 23, 30, tzinfo=UTC))  # Monday 26 Oct, 00:30 CET
    assert client.get('/dashboard', headers=_admin()).json()['date'] == '2026-10-26'


def test_past_absence_lock_uses_the_madrid_date(monkeypatch):
    absence = client.post('/absences', headers=_admin(), json={'date': '2026-12-04', 'timeslot_id': 5, 'absent_teacher_id': 1,
                                                               'class_group': 'ClockG', 'classroom': 'ClockR', 'task_left': 'x'}).json()
    # 22:30 UTC on 4 Dec is still 23:30 of 4 Dec in Madrid: editable.
    _pin_now(monkeypatch, datetime(2026, 12, 4, 22, 30, tzinfo=UTC))
    assert client.patch(f"/absences/{absence['id']}", headers=_admin(), json={'task_left': 'y'}).status_code == 200
    # 23:30 UTC on 4 Dec is already 5 Dec in Madrid: the absence is in the past.
    _pin_now(monkeypatch, datetime(2026, 12, 4, 23, 30, tzinfo=UTC))
    assert client.patch(f"/absences/{absence['id']}", headers=_admin(), json={'task_left': 'z'}).status_code == 409


def test_generation_boundary_uses_the_madrid_date(monkeypatch):
    # Monday 7 Dec 2026: at 23:30 UTC on Sunday 6 Dec it is already Monday in Madrid.
    _pin_now(monkeypatch, datetime(2026, 12, 6, 23, 30, tzinfo=UTC))
    assert client.post('/hallway-duties/generate', headers=_admin(), params={'day': '2026-12-06'}).status_code == 409
    assert client.post('/hallway-duties/generate', headers=_admin(), params={'day': '2026-12-07'}).status_code == 200


def test_activity_date_round_trips_unchanged():
    created = client.post('/absences', headers=_admin(), json={'date': '2026-03-30', 'timeslot_id': 1, 'absent_teacher_id': 1,
                                                              'class_group': 'DstG', 'classroom': 'DstR', 'task_left': 'x'}).json()
    assert created['date'] == '2026-03-30'
    assert created['created_at'].endswith('Z')
    listed = client.get('/absences', headers=_admin(), params={'date_from': '2026-03-30', 'date_to': '2026-03-30'}).json()
    assert [x['date'] for x in listed] == ['2026-03-30']

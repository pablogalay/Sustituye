"""Idempotency-Key on POST /absences (Phase 1C.0a) - SQLite unit level.

Covers the request contract: header validation, fingerprint, replay of the original
response without a new absence nor emails, rejection of a reused key with a different
request, and that errors are never stored. Concurrency, rollback of the first request,
lock_timeout and the COMMIT-time trigger need PostgreSQL: see
tests/integration/test_idempotency_pg.py. Nothing here counts as a PostgreSQL proof."""
import os
os.environ.setdefault('DATABASE_URL', 'sqlite:///./test_idempotency_unused.db')
os.environ.setdefault('JWT_SECRET', 'test-secret')

from datetime import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import idempotency
from app.database import Base, get_db
from app.main import app
from app.models import Absence, Availability, IdempotencyKey, Teacher, TimeSlot
from sqlite_school import open_year

engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base.metadata.create_all(engine)
client = TestClient(app)
MONDAY = '2026-11-02'


def _override_get_db():
    db = Session()
    try: yield db
    finally: db.close()


@pytest.fixture(autouse=True, scope='module')
def _isolated_database():
    app.dependency_overrides[get_db] = _override_get_db
    yield
    del app.dependency_overrides[get_db]


with Session() as _db:
    open_year(_db)
    _db.add(TimeSlot(weekday='Monday', period_number=1, start_time=time(8, 25), end_time=time(9, 20)))
    _db.add_all([Teacher(first_name=f'T{i}', last_name=f'Idem{i}', email=f'idem{i}@x.test') for i in range(1, 5)])
    _db.flush()
    _db.add_all([Availability(teacher_id=i, timeslot_id=1, duty_type='GUARD') for i in (3, 4)])
    _db.commit()


@pytest.fixture()
def emails(monkeypatch):
    sent = []
    monkeypatch.setattr('app.routers.absences.send_substitution_email', lambda db, absence, teacher_id: sent.append((absence.id, teacher_id)) or True)
    return sent


def _admin():
    token = client.post('/auth/login', json={'email': 'admin@school.local', 'password': 'admin123'}).json()['access_token']
    return {'Authorization': f'Bearer {token}'}


def _payload(task='Tarea', teacher=1):
    return {'date': MONDAY, 'timeslot_id': 1, 'absent_teacher_id': teacher, 'class_group': 'G1', 'classroom': 'R1', 'task_left': task}


def _count(model):
    with Session() as db: return db.scalar(select(func.count()).select_from(model))


def test_without_header_behaviour_is_unchanged(emails):
    before = _count(IdempotencyKey)
    response = client.post('/absences', headers=_admin(), json=_payload(task='Sin cabecera'))
    assert response.status_code == 201 and 'Idempotent-Replayed' not in response.headers
    assert _count(IdempotencyKey) == before


def test_repeated_request_replays_the_original_response(emails):
    headers = {**_admin(), 'Idempotency-Key': 'unit-replay-key-0001'}
    first = client.post('/absences', headers=headers, json=_payload(task='Replay'))
    assert first.status_code == 201
    absences, keys, sent = _count(Absence), _count(IdempotencyKey), len(emails)
    second = client.post('/absences', headers=headers, json=_payload(task='Replay'))
    assert second.status_code == 201 and second.headers['Idempotent-Replayed'] == 'true'
    assert second.json() == first.json()
    assert (_count(Absence), _count(IdempotencyKey), len(emails)) == (absences, keys, sent)  # no new absence, no email


def test_same_request_with_reordered_json_is_the_same_fingerprint(emails):
    headers = {**_admin(), 'Idempotency-Key': 'unit-order-key-00001'}
    payload = _payload(task='Orden')
    first = client.post('/absences', headers=headers, json=payload)
    reordered = dict(reversed(list(payload.items())))
    second = client.post('/absences', headers=headers, json=reordered)
    assert first.status_code == 201 and second.status_code == 201 and second.headers.get('Idempotent-Replayed') == 'true'


def test_reused_key_with_a_different_request_is_rejected_without_writes(emails):
    headers = {**_admin(), 'Idempotency-Key': 'unit-reused-key-0001'}
    assert client.post('/absences', headers=headers, json=_payload(task='Original')).status_code == 201
    absences, keys = _count(Absence), _count(IdempotencyKey)
    response = client.post('/absences', headers=headers, json=_payload(task='Distinta'))
    assert response.status_code == 409 and response.json()['code'] == 'IDEMPOTENCY_KEY_REUSED'
    assert (_count(Absence), _count(IdempotencyKey)) == (absences, keys)


def test_errors_are_not_stored_and_the_key_stays_free(emails):
    headers = {**_admin(), 'Idempotency-Key': 'unit-error-key-00001'}
    keys = _count(IdempotencyKey)
    bad = client.post('/absences', headers=headers, json={**_payload(task='Error'), 'date': '2026-11-03'})  # Tuesday: wrong weekday
    assert bad.status_code == 422
    assert _count(IdempotencyKey) == keys
    good = client.post('/absences', headers=headers, json=_payload(task='Error corregido'))
    assert good.status_code == 201 and 'Idempotent-Replayed' not in good.headers


@pytest.mark.parametrize('key', ['short', 'x' * 65, 'has space in it 123', 'bad/char/in/key/123', ''])
def test_malformed_keys_are_rejected(key, emails):
    response = client.post('/absences', headers={**_admin(), 'Idempotency-Key': key}, json=_payload(task='Mal'))
    assert response.status_code == 422 and response.json()['code'] == 'IDEMPOTENCY_KEY_INVALID'


def test_keys_are_scoped_per_actor():
    admin = idempotency.actor_scope({'role': 'admin', 'sub': 'admin@school.local'})
    assert admin.startswith('ADMIN:') and 'school' not in admin and len(admin) <= 40
    assert idempotency.actor_scope({'role': 'teacher', 'teacher_id': 7}) == 'TEACHER:7'
    with pytest.raises(idempotency.IdempotencyError): idempotency.actor_scope({'role': 'other'})


def test_fingerprint_is_canonical():
    a = idempotency.fingerprint('post', 'POST /absences', {}, {'b': 1, 'a': [1, 2]}, 'S')
    b = idempotency.fingerprint('POST', 'POST /absences', {}, {'a': [1, 2], 'b': 1}, 'S')
    assert a == b and len(a) == 64
    assert a != idempotency.fingerprint('POST', 'POST /absences', {}, {'a': [1, 2], 'b': 2}, 'S')
    assert a != idempotency.fingerprint('POST', 'POST /absences', {}, {'a': [1, 2], 'b': 1}, 'T')

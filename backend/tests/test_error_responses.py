"""Error responses never expose PostgreSQL's internal text (AUD-05): the HTTP status, a
stable message and a code for the client; the technical reason only in the server log.

SQLite has no triggers, so the database refusal is simulated with an error shaped like
psycopg's. The real one is covered by tests/integration/test_temporal_guards.py."""
import os
os.environ.setdefault('DATABASE_URL', 'sqlite:///./test_error_responses_unused.db')
os.environ.setdefault('JWT_SECRET', 'test-secret')

import json
import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import TEMPORAL_GUARDS, app
from app.models import Teacher

engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base.metadata.create_all(engine)
client = TestClient(app)

INTERNAL = 'teacher 4242 on 2026-09-14: SUBSTITUTION 777 overlaps in real time with HALLWAY 888 (session 999)'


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


def admin_headers():
    token = client.post('/auth/login', json={'email': 'admin@school.local', 'password': 'admin123'}).json()['access_token']
    return {'Authorization': f'Bearer {token}'}


class DatabaseRefusal(Exception):
    """Same attributes as a psycopg error raised by a trigger."""
    def __init__(self, constraint):
        super().__init__(INTERNAL)
        self.diag = SimpleNamespace(constraint_name=constraint, message_primary=INTERNAL)


@pytest.mark.parametrize('constraint,status,code', [
    ('ex_teacher_real_time', 409, 'ex_teacher_real_time'), ('ck_session_weekday', 422, 'ck_session_weekday'),
    # 014 / D-06: the exclusion constraints of duty_assignments answer exactly like the trigger
    ('ex_duty_assignments_real_time', 409, 'ex_teacher_real_time'), ('ex_duty_assignments_teacher_session', 409, 'ex_teacher_real_time')])
def test_temporal_guards_answer_a_stable_message_and_log_the_reason(monkeypatch, caplog, constraint, status, code):
    headers = admin_headers()

    def refused_commit(self):
        raise IntegrityError('INSERT INTO absences', {'task_left': 'private-task'}, DatabaseRefusal(constraint))

    monkeypatch.setattr(Session, 'commit', refused_commit)
    with caplog.at_level(logging.WARNING, logger='sustituye.api'):
        response = client.post('/teachers', headers=headers, json={
            'first_name': 'A', 'last_name': 'B', 'email': 'ab@x.test', 'active': True, 'password': 'validpassword123'})
    assert response.status_code == status
    assert response.json() == {'detail': TEMPORAL_GUARDS[code][1], 'code': code}
    logged = [r.getMessage() for r in caplog.records if r.name == 'sustituye.api']
    assert len(logged) == 1 and INTERNAL in logged[0] and constraint in logged[0]
    assert 'private-task' not in caplog.text


def test_a_refused_backup_import_exposes_neither_sql_nor_personal_data(caplog):
    """A real integrity error: two teachers with the same email."""
    rows = [{'id': i, 'first_name': 'Private', 'last_name': 'Person', 'email': 'private.person@x.test', 'active': True,
             'password_hash': 'private-hash', 'duty_weight': 1.0} for i in (1, 2)]
    files = {'file': ('backup.json', json.dumps({'version': 1, 'tables': {'teachers': rows}}).encode(), 'application/json')}
    with caplog.at_level(logging.WARNING, logger='sustituye.backup'):
        response = client.post('/backup/import', headers=admin_headers(), files=files)
    assert response.status_code == 422
    assert response.json() == {'detail': 'No se pudo restaurar la copia de seguridad: datos no válidos o incompletos. '
                                         'No se ha guardado ningún cambio.'}
    logged = [r.getMessage() for r in caplog.records if r.name == 'sustituye.backup']
    assert len(logged) == 1 and 'teachers' in logged[0] and 'IntegrityError' in logged[0]
    assert 'private' not in logged[0].lower()
    with TestingSessionLocal() as db: assert db.query(Teacher).count() == 0  # rolled back

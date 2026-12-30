"""Constraints that no service checks first (review of 030, H-05 and R2-06) on a real PostgreSQL
16, through the API as sustituye_app. Synthetic data only."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from .helpers import seed_school
from .history_helpers import one

MONDAY = date(2099, 9, 7)
TEACHER = {'first_name': 'Private', 'last_name': 'Person', 'email': 'private.person@x.test', 'active': True, 'password': 'validpassword123'}


def payload(day, slot, absent, classroom='PgR'):
    return {'date': str(day), 'timeslot_id': slot, 'absent_teacher_id': absent, 'class_group': 'PgG', 'classroom': classroom, 'task_left': 'private-task'}


def silent(caplog, capfd):
    """Neither the log nor the error output carries what PostgreSQL says of the row."""
    out = caplog.text + ''.join(capfd.readouterr())
    return not any(word in out for word in ('private', 'Private', 'DETAIL', 'Key ('))


def test_h05_a_repeated_email_is_a_conflict_and_is_not_logged(pg_client, admin_headers, caplog, capfd):
    assert pg_client.post('/teachers', headers=admin_headers, json=TEACHER).status_code == 201
    again = pg_client.post('/teachers', headers=admin_headers, json=TEACHER)
    assert (again.status_code, again.json()['code']) == (409, 'teachers_email_key'), again.text
    assert 'x.test' not in again.text and silent(caplog, capfd)
    other = pg_client.post('/teachers', headers=admin_headers, json={**TEACHER, 'email': 'other@x.test'}).json()['id']
    assert pg_client.put(f'/teachers/{other}', headers=admin_headers, json=TEACHER).status_code == 409
    assert silent(caplog, capfd)


def test_h05_a_teacher_that_does_not_exist_is_an_invalid_request(pg_client, admin_headers, clean_db, pg_sessionmaker, caplog, capfd):
    slots, _ = seed_school(pg_sessionmaker)
    answer = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], 9999))
    assert (answer.status_code, answer.json()['code']) == (422, 'related_record'), answer.text
    assert silent(caplog, capfd)
    with clean_db.connect() as conn: assert one(conn, 'SELECT count(*) FROM operations') == 0


def test_h05_what_nobody_foresaw_is_a_500_without_details(clean_db, pg_client, admin_headers, caplog, capfd):
    """A constraint of this test alone, on a column no service checks."""
    with clean_db.begin() as conn: conn.execute(text("ALTER TABLE teachers ADD CONSTRAINT ck_only_here CHECK (last_name <> 'Person')"))
    try: answer = TestClient(pg_client.app, raise_server_exceptions=False).post('/teachers', headers=admin_headers, json=TEACHER)
    finally:
        with clean_db.begin() as conn: conn.execute(text('ALTER TABLE teachers DROP CONSTRAINT ck_only_here'))
    assert (answer.status_code, answer.json()['code']) == (500, 'integrity_error')
    assert 'ck_only_here' in caplog.text and silent(caplog, capfd)


@pytest.mark.parametrize('week', range(5))
def test_r206_a_new_classroom_named_by_two_requests_at_once_is_one(pg_client, admin_headers, clean_db, pg_sessionmaker, week):
    """A PATCH locks its date and nothing else, so it meets the POST of another date."""
    slots, t = seed_school(pg_sessionmaker, teachers=6)
    mine = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[0])).json()['id']
    barrier = threading.Barrier(2)
    def go(which):
        barrier.wait(30)
        if which: return pg_client.patch(f'/absences/{mine}', headers=admin_headers, json={'classroom': 'B-204'}).status_code
        return pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY + timedelta(weeks=1), slots['Monday'], t[1], 'B-204')).status_code
    with ThreadPoolExecutor(2) as pool: assert list(pool.map(go, (0, 1))) == [201, 200]
    with clean_db.connect() as conn:
        assert one(conn, "SELECT count(*) FROM classrooms WHERE name = 'B-204'") == 1
        assert one(conn, "SELECT count(*) FROM absences WHERE classroom_id = (SELECT id FROM classrooms WHERE name = 'B-204')") == 2

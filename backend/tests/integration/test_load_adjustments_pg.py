"""Manual load adjustments (Phase 1C.5, design 7.5 and 1.8) on a real PostgreSQL 16, through the
API as sustituye_app. Synthetic data only."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.core.clock import today_local
from app.history_check import run as history_check
from .helpers import seed_school
from .history_helpers import one, year


@pytest.fixture()
def centre(pg_client, admin_headers, clean_db, pg_sessionmaker):
    """The adjustments go to the academic year of today, which is not the one of the synthetic sessions."""
    slots, t = seed_school(pg_sessionmaker, teachers=3)
    with clean_db.begin() as conn:
        conn.execute(text("UPDATE academic_years SET status = 'CLOSED', closed_at = now()"))
        current = year(conn, code='CURRENT', start=today_local() - timedelta(days=30), end=today_local() + timedelta(days=30))
    def send(**body):
        headers = {**admin_headers, **body.pop('headers', {})}
        return pg_client.post('/load-adjustments', headers=headers, json={'teacher_id': t[0], 'activity_type': 'SUBSTITUTION', 'timeslot_id': slots['Monday'], 'amount': -1, 'reason': 'x', **body})
    send.engine, send.slot, send.t, send.year, send.client, send.headers = clean_db, slots['Monday'], t, current, pg_client, admin_headers
    return send


def written(engine):
    with engine.connect() as conn: return [one(conn, f'SELECT count(*) FROM {t}') for t in ('load_adjustments', 'operations', 'idempotency_keys')]


def test_an_adjustment_changes_the_load_and_says_who_and_why(centre):
    answer = centre(amount=2.5, reason='  Horas del curso anterior ')
    assert (answer.status_code, answer.json()['load']) == (201, 2.5), answer.text
    assert centre(amount=-1).json()['load'] == 1.5
    assert centre(activity_type='HALLWAY', timeslot_id=None, amount=3).json()['load'] == 3
    with centre.engine.connect() as conn:
        rows = conn.execute(text('SELECT l.academic_year_id, l.kind, l.amount, o.kind, o.actor_type, o.reason FROM load_adjustments l JOIN operations o ON o.id = l.operation_id ORDER BY l.id')).all()
        assert rows[0] == (centre.year, 'MANUAL', 2.5, 'LOAD_ADJUSTMENT', 'ADMIN', 'Horas del curso anterior') and len(rows) == 3
        assert history_check(conn)[0] == {}
    (mine,) = [x for x in centre.client.get('/statistics', headers=centre.headers).json() if x['teacher']['id'] == centre.t[0]]
    assert (mine['total'], mine['hallway_total']) == (1.5, 3)


@pytest.mark.parametrize('body, status', [
    (dict(amount=0), 422), (dict(amount='NaN'), 422), (dict(amount=1001), 422), (dict(reason=' '), 422), (dict(timeslot_id=None), 422),
    (dict(activity_type='HALLWAY'), 422), (dict(teacher_id=999), 404), (dict(timeslot_id=999), 404), (dict(activity_type='OTHER'), 422)])
def test_what_is_refused_writes_nothing(centre, body, status):
    assert centre(**body).status_code == status
    assert written(centre.engine) == [0, 0, 0]


def test_a_repeated_submission_is_one_adjustment(centre):
    key = {'Idempotency-Key': 'load-adjustment-key-0001'}
    barrier = threading.Barrier(2)
    def go(_):
        barrier.wait(30)
        return centre(headers=key)
    with ThreadPoolExecutor(2) as pool: answers = list(pool.map(go, range(2)))
    assert [r.status_code for r in answers] == [201, 201] and answers[0].json() == answers[1].json()
    assert centre(headers=key, amount=-2).json()['code'] == 'IDEMPOTENCY_KEY_REUSED'
    assert written(centre.engine) == [1, 1, 1]


def test_two_adjustments_at_once_both_count(centre):
    barrier = threading.Barrier(2)
    def go(amount):
        barrier.wait(30)
        return centre(amount=amount).status_code
    with ThreadPoolExecutor(2) as pool: assert list(pool.map(go, (1, 2))) == [201, 201]
    with centre.engine.connect() as conn: assert one(conn, 'SELECT sum(load) FROM v_teacher_load') == 3


def test_only_an_administrator_adjusts_and_only_in_an_open_year(centre, teacher_headers):
    assert centre.client.post('/load-adjustments', json={}).status_code == 401
    assert centre(headers=teacher_headers).status_code == 403
    with centre.engine.begin() as conn: conn.execute(text("UPDATE academic_years SET status = 'CLOSED', closed_at = now() WHERE id = :i"), {'i': centre.year})
    assert centre().json()['code'] == 'academic_year_closed'
    assert written(centre.engine) == [0, 0, 0]

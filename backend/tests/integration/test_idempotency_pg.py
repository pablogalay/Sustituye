"""Idempotency of POST /absences on a real PostgreSQL 16 (design v3, 5.4 and 13.2;
Phase 1C.0a). Every request runs as sustituye_app, each in its own transaction.

Concurrency is real: two API requests in two threads, two database sessions. The first
request is held inside its business transaction (after claiming the key) by a gate, and
the test checks in pg_stat_activity that the second one is WAITING on a lock while the
first is still open, before letting the first one commit or fail.
"""
import threading
import time
from datetime import date

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, InternalError

from app.core import idempotency
from .helpers import seed_school

MONDAY = date(2099, 9, 7)
KEY = 'pg-idempotency-key-0001'


def payload(slots, teacher, task='Tarea idempotente'):
    return {'date': str(MONDAY), 'timeslot_id': slots['Monday'], 'absent_teacher_id': teacher, 'class_group': 'PgG',
            'classroom': 'PgR', 'task_left': task}


def counts(engine):
    with engine.connect() as conn:
        return (conn.execute(text('SELECT count(*) FROM absences')).scalar(),
                conn.execute(text('SELECT count(*) FROM idempotency_keys')).scalar())


def lock_waiters(engine) -> int:
    """Backends of sustituye_app waiting on a lock (a role sees its own sessions' state)."""
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM pg_stat_activity WHERE usename = 'sustituye_app' "
                                 "AND datname = current_database() AND wait_event_type = 'Lock'")).scalar()


def wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate(): return True
        time.sleep(0.05)
    return False


@pytest.fixture()
def emails(monkeypatch):
    sent = []
    monkeypatch.setattr('app.routers.absences.send_substitution_email', lambda db, absence, teacher: sent.append((absence.id, teacher)) or True)
    return sent


@pytest.fixture()
def gate(monkeypatch):
    """Holds the FIRST request that reaches assign_hallway_duties (inside the business
    transaction, after the key was claimed) until released. ``fail`` makes it fail there
    with a 409 instead (forced conflict -> the whole transaction rolls back)."""
    import app.routers.absences as router
    original = router.assign_hallway_duties
    state = {'calls': 0, 'entered': threading.Event(), 'release': threading.Event(), 'fail': False}
    lock = threading.Lock()

    def held(*args):
        with lock:
            state['calls'] += 1; first = state['calls'] == 1
        if first:
            state['entered'].set()
            assert state['release'].wait(30), 'gate never released'
            if state['fail']: raise HTTPException(409, 'conflicto forzado por la prueba')
        return original(*args)

    monkeypatch.setattr(router, 'assign_hallway_duties', held)
    return state


def post_in_thread(headers, body, results, name):
    from app.main import app

    def run():
        results[name] = TestClient(app).post('/absences', headers=headers, json=body)
    thread = threading.Thread(target=run, name=name, daemon=True); thread.start()
    return thread


# I-01 / test 8 ----------------------------------------------------------------------------
def test_repeated_request_returns_the_original_result(pg_client, admin_headers, pg_sessionmaker, app_engine, emails):
    slots, teachers = seed_school(pg_sessionmaker)
    headers = {**admin_headers, 'Idempotency-Key': KEY}
    first = pg_client.post('/absences', headers=headers, json=payload(slots, teachers[0]))
    assert first.status_code == 201 and first.json()['substitute_teacher_id'] is not None
    after_first, sent = counts(app_engine), len(emails)
    second = pg_client.post('/absences', headers=headers, json=payload(slots, teachers[0]))
    assert second.status_code == 201 and second.headers['Idempotent-Replayed'] == 'true'
    assert second.json() == first.json()
    assert counts(app_engine) == after_first == (1, 1)
    assert len(emails) == sent  # no email on a replay
    with app_engine.connect() as conn:
        row = conn.execute(text('SELECT response_status, completed_at IS NOT NULL, operation_id = (SELECT id FROM operations) FROM idempotency_keys')).one()
    assert tuple(row) == (201, True, True)  # the only operation, the one that created the absence


# I-02 / test 9 ----------------------------------------------------------------------------
def test_reused_key_with_a_different_request_is_rejected(pg_client, admin_headers, pg_sessionmaker, app_engine, emails):
    slots, teachers = seed_school(pg_sessionmaker)
    headers = {**admin_headers, 'Idempotency-Key': KEY}
    assert pg_client.post('/absences', headers=headers, json=payload(slots, teachers[0])).status_code == 201
    before, sent = counts(app_engine), len(emails)
    response = pg_client.post('/absences', headers=headers, json=payload(slots, teachers[0], task='Otra tarea'))
    assert response.status_code == 409 and response.json()['code'] == 'IDEMPOTENCY_KEY_REUSED'
    assert counts(app_engine) == before and len(emails) == sent


def test_keys_are_per_actor(pg_client, admin_headers, pg_sessionmaker, app_engine, emails):
    """The same key value from two actors is two different keys (no cross-actor replay)."""
    slots, teachers = seed_school(pg_sessionmaker)
    with pg_sessionmaker() as db:
        from app.auth import hash_password
        db.execute(text('UPDATE teachers SET password_hash = :h WHERE id = :id'), {'h': hash_password('password123'), 'id': teachers[1]})
        db.commit()
        email = db.execute(text('SELECT email FROM teachers WHERE id = :id'), {'id': teachers[1]}).scalar()
    token = pg_client.post('/auth/login', json={'email': email, 'password': 'password123'}).json()['access_token']
    teacher_headers = {'Authorization': f'Bearer {token}', 'Idempotency-Key': KEY}
    assert pg_client.post('/absences', headers={**admin_headers, 'Idempotency-Key': KEY}, json=payload(slots, teachers[0])).status_code == 201
    own = pg_client.post('/absences', headers=teacher_headers, json=payload(slots, teachers[1]))
    assert own.status_code == 201 and 'Idempotent-Replayed' not in own.headers
    assert counts(app_engine) == (2, 2)


# I-03 / test 7: first commits -------------------------------------------------------------
def test_concurrent_same_key_first_commits_second_waits_and_replays(pg_client, admin_headers, pg_sessionmaker, app_engine, gate, emails):
    slots, teachers = seed_school(pg_sessionmaker)
    headers, body, results = {**admin_headers, 'Idempotency-Key': KEY}, payload(slots, teachers[0]), {}
    first = post_in_thread(headers, body, results, 'first')
    assert gate['entered'].wait(30)
    second = post_in_thread(headers, body, results, 'second')
    assert wait_for(lambda: lock_waiters(app_engine) >= 1), 'the second request never waited on the first one'
    assert second.is_alive() and 'second' not in results
    gate['release'].set()
    first.join(30); second.join(30)
    assert results['first'].status_code == 201 and 'Idempotent-Replayed' not in results['first'].headers
    assert results['second'].status_code == 201 and results['second'].headers['Idempotent-Replayed'] == 'true'
    assert results['second'].json() == results['first'].json()
    assert counts(app_engine) == (1, 1)
    assert gate['calls'] == 1  # the second never ran the operation


# I-04 / test 7 + 10: first rolls back ------------------------------------------------------
def test_concurrent_same_key_first_rolls_back_second_becomes_owner(pg_client, admin_headers, pg_sessionmaker, app_engine, gate, emails):
    slots, teachers = seed_school(pg_sessionmaker)
    headers, body, results = {**admin_headers, 'Idempotency-Key': KEY}, payload(slots, teachers[0]), {}
    gate['fail'] = True
    first = post_in_thread(headers, body, results, 'first')
    assert gate['entered'].wait(30)
    second = post_in_thread(headers, body, results, 'second')
    assert wait_for(lambda: lock_waiters(app_engine) >= 1), 'the second request never waited on the first one'
    gate['release'].set()
    first.join(30); second.join(30)
    assert results['first'].status_code == 409  # forced conflict: everything rolled back, key included
    assert results['second'].status_code == 201 and 'Idempotent-Replayed' not in results['second'].headers
    assert counts(app_engine) == (1, 1)
    assert gate['calls'] == 2  # the second ran the operation as a new attempt
    # And the stored answer is the second's, so a third request replays it.
    third = pg_client.post('/absences', headers=headers, json=body)
    assert third.headers.get('Idempotent-Replayed') == 'true' and third.json() == results['second'].json()


# I-05 ----------------------------------------------------------------------------------------
def test_waiting_longer_than_lock_timeout_answers_in_progress(pg_client, admin_headers, pg_sessionmaker, app_engine, gate, emails, monkeypatch):
    monkeypatch.setattr(idempotency, 'LOCK_TIMEOUT_MS', 400)
    slots, teachers = seed_school(pg_sessionmaker)
    headers, body, results = {**admin_headers, 'Idempotency-Key': KEY}, payload(slots, teachers[0]), {}
    first = post_in_thread(headers, body, results, 'first')
    assert gate['entered'].wait(30)
    started = time.monotonic()
    second = post_in_thread(headers, body, results, 'second'); second.join(30)
    elapsed = time.monotonic() - started
    assert results['second'].status_code == 409 and results['second'].json()['code'] == 'IDEMPOTENCY_IN_PROGRESS'
    assert results['second'].headers['Retry-After'] == '2'
    assert elapsed < 10
    gate['release'].set(); first.join(30)
    assert results['first'].status_code == 201
    assert counts(app_engine) == (1, 1)


def test_lock_timeout_is_restored_after_the_claim(clean_db, app_sessionmaker):
    """The 5 s bound applies to the claim only; the business locks keep the session value."""
    with app_sessionmaker() as db:
        before = db.execute(text("SELECT current_setting('lock_timeout')")).scalar()
        outcome = idempotency.claim(db, scope='TEACHER:1', route='POST /absences', key='restore-timeout-key-01', request_hash='0' * 64)
        assert isinstance(outcome, idempotency.Claim)
        assert db.execute(text("SELECT current_setting('lock_timeout')")).scalar() == before
        db.rollback()


# I-06 ----------------------------------------------------------------------------------------
def test_on_conflict_do_nothing_keeps_the_transaction_usable(clean_db, app_engine):
    insert = text("INSERT INTO idempotency_keys (actor_scope, route, key, request_hash) VALUES ('S', 'R', :k, :h) "
                  "ON CONFLICT ON CONSTRAINT uq_idempotency_keys DO NOTHING RETURNING id")
    with app_engine.begin() as conn:
        key_id = conn.execute(insert, {'k': 'i06-key-00000000001', 'h': 'a' * 64}).scalar()
        conn.execute(text("UPDATE idempotency_keys SET response_status = 201, response_body = '{}', completed_at = now() WHERE id = :id"), {'id': key_id})
    with app_engine.connect() as conn:
        with conn.begin():
            assert conn.execute(insert, {'k': 'i06-key-00000000001', 'h': 'b' * 64}).first() is None  # conflict: no row, no error
            assert conn.execute(text('SELECT request_hash FROM idempotency_keys WHERE key = :k'), {'k': 'i06-key-00000000001'}).scalar() == 'a' * 64
            assert conn.execute(text('SELECT 1')).scalar() == 1  # no 25P02: the transaction is still usable
            conn.rollback()
        # Contrast: the rejected pattern (provoke 23505) aborts the transaction (25P02).
        with conn.begin():
            with pytest.raises(IntegrityError) as error:
                conn.execute(text("INSERT INTO idempotency_keys (actor_scope, route, key, request_hash) VALUES ('S', 'R', :k, :h)"),
                             {'k': 'i06-key-00000000001', 'h': 'b' * 64})
            assert error.value.orig.sqlstate == '23505'
            with pytest.raises(InternalError) as aborted:
                conn.execute(text('SELECT 1'))
            assert aborted.value.orig.sqlstate == '25P02'
            conn.rollback()


# I-07 ----------------------------------------------------------------------------------------
def test_a_claimed_key_without_response_cannot_be_committed(clean_db, app_engine):
    with app_engine.connect() as conn:
        with pytest.raises(IntegrityError) as error:
            with conn.begin():
                conn.execute(text("INSERT INTO idempotency_keys (actor_scope, route, key, request_hash) VALUES ('S', 'R', 'i07-key-000000000001', :h)"),
                             {'h': 'c' * 64})
        assert error.value.orig.sqlstate == '23514'
        assert error.value.orig.diag.constraint_name == 'trg_idempotency_completed'
    assert counts(app_engine)[1] == 0
    # A completed key cannot have its response cleared afterwards either.
    with app_engine.begin() as conn:
        key_id = conn.execute(text("INSERT INTO idempotency_keys (actor_scope, route, key, request_hash) VALUES ('S', 'R', 'i07-key-000000000002', :h) RETURNING id"),
                              {'h': 'c' * 64}).scalar()
        conn.execute(text("UPDATE idempotency_keys SET response_status = 201, response_body = '{}', completed_at = now() WHERE id = :id"), {'id': key_id})
    with app_engine.connect() as conn:
        with pytest.raises(IntegrityError) as error:
            with conn.begin():
                conn.execute(text('UPDATE idempotency_keys SET response_status = NULL, completed_at = NULL WHERE id = :id'), {'id': key_id})
        assert error.value.orig.diag.constraint_name == 'trg_idempotency_completed'


# Test 10 / A-01: a failure leaves neither key nor result --------------------------------------
def test_a_failed_request_leaves_no_key_and_the_key_stays_usable(pg_client, admin_headers, pg_sessionmaker, app_engine, emails):
    slots, teachers = seed_school(pg_sessionmaker)
    body = payload(slots, teachers[0])
    assert pg_client.post('/absences', headers=admin_headers, json=body).status_code == 201  # an identical absence exists
    before = counts(app_engine)
    duplicate = pg_client.post('/absences', headers={**admin_headers, 'Idempotency-Key': KEY}, json=body)
    assert (duplicate.status_code, duplicate.json().get('code')) == (409, 'DUPLICATE_ABSENCE') and 'idéntica' in duplicate.json()['detail']
    assert counts(app_engine) == before  # the claimed key was rolled back with the request
    existing = pg_client.get('/absences', headers=admin_headers).json()[0]['id']
    assert pg_client.delete(f'/absences/{existing}', headers=admin_headers).status_code == 204
    retry = pg_client.post('/absences', headers={**admin_headers, 'Idempotency-Key': KEY}, json=body)
    assert retry.status_code == 201 and 'Idempotent-Replayed' not in retry.headers  # a new attempt, not a replay
    assert retry.json()['id'] != existing and counts(app_engine) == (2, 1)  # the cancelled one is kept (D-05)


def test_a_failure_at_commit_leaves_neither_absence_nor_key(pg_client, admin_headers, pg_sessionmaker, app_engine, emails, monkeypatch, caplog):
    """Forces the COMMIT itself to fail (the key is claimed but never completed, so the
    deferred trigger refuses it): nothing of the request persists and no email is sent."""
    slots, teachers = seed_school(pg_sessionmaker)
    monkeypatch.setattr(idempotency, 'complete', lambda *args, **kwargs: None)
    failed = pg_client.post('/absences', headers={**admin_headers, 'Idempotency-Key': KEY}, json=payload(slots, teachers[0]))
    assert (failed.status_code, failed.json()['code']) == (500, 'integrity_error')
    assert 'trg_idempotency_completed' in caplog.text
    assert counts(app_engine) == (0, 0)
    assert emails == []


# Phase 1C.3: the sync service (5.6, I-08) ---------------------------------------------------
@pytest.fixture()
def sync_headers(monkeypatch):
    token = 'synthetic-sync-credential-0123456789'
    monkeypatch.setenv('SYNC_API_TOKEN', token)
    return {'Authorization': f'Bearer {token}'}


def test_i08_an_answer_is_imported_once_even_after_its_key_expired(pg_client, admin_headers, sync_headers, pg_sessionmaker, app_engine, emails):
    slots, teachers = seed_school(pg_sessionmaker)
    body = {**payload(slots, teachers[0]), 'external_ref': '4711'}
    first = pg_client.post('/absences', headers=sync_headers, json=body)
    assert first.status_code == 201, first.text
    assert pg_client.post('/absences', headers=sync_headers, json=body).headers['Idempotent-Replayed'] == 'true'
    for cancel in (False, True):  # D-29: not even once cancelled
        if cancel: assert pg_client.delete(f"/absences/{first.json()['id']}", headers=admin_headers).status_code == 204
        with app_engine.begin() as conn: conn.execute(text('DELETE FROM idempotency_keys'))
        again = pg_client.post('/absences', headers=sync_headers, json=body)
        assert (again.status_code, again.json()['id']) == (200, first.json()['id']), again.text
    assert counts(app_engine)[0] == 1
    with app_engine.connect() as conn:
        assert conn.execute(text('SELECT source, external_ref, status FROM absences')).all() == [('SYNC', '4711', 'CANCELLED')]
        assert conn.execute(text("SELECT actor_type FROM operations WHERE kind = 'ABSENCE_CREATE'")).scalars().all() == ['SYNC']


def test_simultaneous_imports_of_one_answer_are_one_absence(pg_client, sync_headers, pg_sessionmaker, app_engine, gate, emails):
    slots, teachers = seed_school(pg_sessionmaker)
    body, results = {**payload(slots, teachers[0]), 'external_ref': '4712'}, {}
    first = post_in_thread(sync_headers, body, results, 'first')
    assert gate['entered'].wait(30)
    second = post_in_thread(sync_headers, body, results, 'second')
    assert wait_for(lambda: lock_waiters(app_engine) >= 1), 'the second import never waited on the first one'
    gate['release'].set(); first.join(30); second.join(30)
    assert [results[n].status_code for n in ('first', 'second')] == [201, 201]
    assert results['first'].json() == results['second'].json() and counts(app_engine) == (1, 1)

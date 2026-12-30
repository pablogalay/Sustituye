"""Load locks per teacher and repeated requests (Phase 1C.4, design 4.4, 4.6, L-01 to L-07 and
K-05) on a real PostgreSQL, every request as sustituye_app. Synthetic data only."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.history_check import run as history_check
from app.models import Absence, Teacher
from app.services import assign_substitute, locking, transactions
from app.services.commitments import open_assignment
from app.services.operations import SYSTEM, Recorder
from .helpers import seed_school
from .history_helpers import one

MONDAY = date(2099, 9, 7)


def payload(day, slot, absent, **more):
    return {'date': str(day), 'timeslot_id': slot, 'absent_teacher_id': absent, 'class_group': 'PgG', 'classroom': 'PgR', 'task_left': 'x', **more}


def written(engine):
    with engine.connect() as conn:
        return tuple(one(conn, f'SELECT count(*) FROM {t}') for t in ('absences', 'operations', 'duty_assignments', 'hallway_posts', 'record_changes', 'idempotency_keys'))


def loads(engine, *teachers):
    with engine.connect() as conn:
        found = dict(conn.execute(text("SELECT teacher_id, sum(load) FROM v_teacher_load WHERE activity_type = 'SUBSTITUTION' GROUP BY 1")).all())
    return [float(found.get(t, 0)) for t in teachers]


@pytest.fixture()
def school(pg_client, admin_headers, clean_db, pg_sessionmaker):
    slots, t = seed_school(pg_sessionmaker, teachers=8)
    def available(*who):
        with clean_db.begin() as conn: conn.execute(text('DELETE FROM availability WHERE NOT teacher_id = ANY(:t)'), {'t': list(who)})
    def register(day=MONDAY, absent=None, **headers):
        return pg_client.post('/absences', headers={**admin_headers, **headers}, json=payload(day, slots['Monday'], absent or t[0]))
    return SimpleNamespace(client=pg_client, headers=admin_headers, engine=clean_db, sessions=pg_sessionmaker, slot=slots['Monday'], slots=slots, t=t,
                           available=available, register=register)


def consistent(engine):
    with engine.connect() as conn: assert history_check(conn)[0] == {}


# ------------------------------------------------------------------ L-01

def test_l01_choices_on_different_dates_see_each_other(school):
    """No date lock in common. With two candidates and one absence on each of two dates at the
    same time, each must get one: 25 rounds, 50 choices."""
    a, b = school.t[2:4]
    school.available(a, b)
    for week in range(0, 50, 2):
        days = [MONDAY + timedelta(weeks=week + i) for i in (0, 1)]
        if days[1] > date(2100, 8, 30): break
        barrier = threading.Barrier(2)
        def go(day):
            barrier.wait(30)
            return school.register(day)
        with ThreadPoolExecutor(2) as pool: answers = list(pool.map(go, days))
        assert [r.status_code for r in answers] == [201, 201], [r.text for r in answers]
        assert len(set(loads(school.engine, a, b))) == 1, f'round {week}'
    consistent(school.engine)


# ------------------------------------------------------------------ L-02 and L-03

def meddle(monkeypatch, school, times):
    """Somebody commits a new candidate between the calculation of the set and its lock."""
    real, calls, spare = locking.acquire, [], list(school.t[4:])

    def acquire(db, ids):
        calls.append(set(ids))
        if len(calls) <= times:
            with school.engine.begin() as conn:
                conn.execute(text("INSERT INTO availability (teacher_id, timeslot_id, duty_type) VALUES (:t, :s, 'GUARD')"), {'t': spare[len(calls) - 1], 's': school.slot})
        return real(db, ids)
    monkeypatch.setattr(locking, 'acquire', acquire)
    return calls, spare


def test_l02_a_candidate_who_appears_while_locking_is_locked_too(school, monkeypatch):
    school.available(school.t[2])
    calls, spare = meddle(monkeypatch, school, 1)
    answer = school.register(**{'Idempotency-Key': 'l02-idempotency-key-0001'})
    assert answer.status_code == 201, answer.text
    assert len(calls) == 2 and spare[0] not in calls[0] and calls[0] | {spare[0]} <= calls[1]
    assert written(school.engine)[0] == written(school.engine)[-1] == 1


def test_l03_candidates_that_keep_changing_end_in_503_without_writes(school, monkeypatch):
    school.available(school.t[2])
    calls, _ = meddle(monkeypatch, school, 3)
    before = written(school.engine)
    answer = school.register(**{'Idempotency-Key': 'l03-idempotency-key-0001'})
    assert (answer.status_code, answer.json()['code'], answer.headers['Retry-After']) == (503, 'CONCURRENT_CHANGE', '2')
    assert len(calls) == 3 and written(school.engine) == before


# ------------------------------------------------------------------ L-04 and L-05

def test_l04_what_was_read_before_the_lock_is_read_again(school):
    chosen = school.t[2]
    school.available(chosen)
    with school.sessions() as db:
        stale = db.get(Teacher, chosen)
        assert stale.duty_weight == 1.0
        with school.engine.begin() as conn: conn.execute(text('UPDATE teachers SET duty_weight = 2 WHERE id = :t'), {'t': chosen})
        locking.lock_sessions(db, (MONDAY, school.slot)); locking.lock_loads(db, [(MONDAY, school.slot)], school.t[0])
        need = Absence(date=MONDAY, timeslot_id=school.slot, absent_teacher_id=school.t[0], class_group_id=1, classroom_id=1, task_left='x', source='MANUAL')
        db.add(need); db.flush()
        assert assign_substitute(db, Recorder(db, 'AUTO_ASSIGN', SYSTEM), need) == chosen
        assert db.scalar(text('SELECT weight FROM duty_assignments')) == 2
        db.rollback()


def test_l05_a_teacher_outside_the_set_is_a_controlled_500(school, monkeypatch):
    outsider = school.t[5]
    school.available(school.t[2])
    monkeypatch.setattr('app.services.assignment._choose', lambda db, absence: (db.get(Teacher, outsider), 'GUARD'))
    before = written(school.engine)
    answer = school.register()
    assert (answer.status_code, answer.json()['code']) == (500, 'not_locked') and str(outsider) not in answer.text
    assert written(school.engine) == before


def test_l05_a_session_outside_the_set_or_no_locks_at_all(school):
    with school.sessions() as db:
        need = Absence(date=MONDAY + timedelta(weeks=1), timeslot_id=school.slot, absent_teacher_id=school.t[0], class_group_id=1, classroom_id=1, task_left='x', source='MANUAL')
        db.add(need); db.flush()
        def write(): open_assignment(db, Recorder(db, 'AUTO_ASSIGN', SYSTEM), need, school.t[2], mode='AUTO', availability_type='GUARD', weight=1.0)
        with pytest.raises(locking.NotLocked): write()
        locking.lock_loads(db, [(MONDAY, school.slot)])
        with pytest.raises(locking.NotLocked): write()
        db.rollback()
        assert locking.LOCKS not in db.info  # the locks end with their transaction, and so does the set


# ------------------------------------------------------------------ L-06 and L-07

def test_l06_teacher_flows_against_date_flows_never_deadlock(school, caplog):
    client, headers, t = school.client, school.headers, school.t
    with school.engine.connect() as conn: emails = dict(conn.execute(text('SELECT id, email FROM teachers')).all())
    entries = [{'timeslot_id': s, 'duty_type': 'GUARD'} for s in school.slots.values()]

    def availability(who): return client.put('/availability', headers=headers, json={'teacher_id': who, 'entries': entries})
    def weight(who, value): return client.put(f'/teachers/{who}', headers=headers, json={'first_name': 'Pg', 'last_name': 'T', 'email': emails[who], 'active': True, 'duty_weight': value})
    def generate(day): return client.post('/hallway-duties/generate', headers=headers, params={'day': str(day)})
    for week in range(12):
        day, other = MONDAY + timedelta(weeks=week), MONDAY + timedelta(weeks=week, days=1)
        jobs = [lambda: school.register(day, t[0]), lambda: school.register(day, t[1]), lambda: generate(other), lambda: generate(day),
                lambda: availability(t[2]), lambda: availability(t[6]), lambda: weight(t[3], 1.5), lambda: weight(t[2], 1.0)]
        barrier = threading.Barrier(len(jobs))
        def go(job):
            barrier.wait(30)
            return job()
        with ThreadPoolExecutor(len(jobs)) as pool: answers = list(pool.map(go, jobs))
        assert {r.status_code for r in answers} <= {200, 201}, [(r.status_code, r.text) for r in answers]
    assert '40P01' not in caplog.text
    consistent(school.engine)


class Lost(Exception):
    def __init__(self, state): super().__init__(state); self.sqlstate = state


@pytest.mark.parametrize('state', ['40P01', '40001', '55P03'])
@pytest.mark.parametrize('failures, status', [(1, 201), (2, 201), (3, 503)])
def test_l07_a_lost_race_repeats_the_whole_request(school, monkeypatch, state, failures, status):
    """The failure comes with everything already written: nothing of the lost attempts stays."""
    import app.routers.absences as routes
    real, calls = routes.assign_hallway_duties, []

    def fails(*args):
        calls.append(1)
        real(*args)
        if len(calls) <= failures: raise OperationalError('x', None, Lost(state))
    monkeypatch.setattr(routes, 'assign_hallway_duties', fails)
    monkeypatch.setattr(transactions.time, 'sleep', lambda seconds: None)
    before = written(school.engine)
    answer = school.register(**{'Idempotency-Key': 'l07-idempotency-key-0001'})
    assert answer.status_code == status and len(calls) == min(failures + 1, 3)
    if status == 503: assert answer.json()['code'] == 'CONCURRENT_CHANGE' and written(school.engine) == before
    else: assert (written(school.engine)[0], written(school.engine)[-1]) == (1, 1)


def test_l07_nothing_is_repeated_after_the_commit(school, monkeypatch):
    def broken(*args): raise OperationalError('x', None, Lost('40P01'))
    monkeypatch.setattr('app.routers.absences.send_substitution_email', broken)
    with pytest.raises(OperationalError): school.register()
    assert written(school.engine)[0] == 1


def test_a_lock_held_for_too_long_is_a_503_and_not_a_wait_for_ever(school, monkeypatch):
    monkeypatch.setattr(locking, 'LOCK_TIMEOUT_MS', 150)
    monkeypatch.setattr(transactions.time, 'sleep', lambda seconds: None)
    before = written(school.engine)
    with school.engine.connect() as other:
        other.execute(text('SELECT pg_advisory_xact_lock(:k)'), {'k': locking.LOAD_LOCK_BASE + school.t[3]})
        answer = school.register()
        assert (answer.status_code, answer.json()['code']) == (503, 'CONCURRENT_CHANGE')
        other.rollback()
    assert written(school.engine) == before
    assert school.register().status_code == 201


# ------------------------------------------------------------------ K-05

def test_k05_a_cascade_stays_in_the_locked_sessions(school, monkeypatch):
    """What a cascade writes, all of it, is of the locked sessions and teachers."""
    school.available(*school.t[2:])  # nobody chosen is then reported absent twice
    first = school.register(absent=school.t[0]).json()
    school.register(absent=school.t[1])
    sets, real = [], locking.lock_loads
    monkeypatch.setattr('app.routers.absences.lock_loads', lambda *args: sets.append(real(*args)) or sets[-1])
    answer = school.register(absent=first['substitute_teacher_id'])
    assert answer.status_code == 201, answer.text
    (locked,) = sets
    assert locked.sessions == {(MONDAY, school.slot)}
    with school.engine.connect() as conn:
        last = one(conn, 'SELECT max(id) FROM operations')
        touched = conn.execute(text('SELECT teacher_id, session_date, timeslot_id FROM duty_assignments WHERE :o IN (closed_operation_id, opened_operation_id)'), {'o': last}).all()
    assert len(touched) >= 3 and {r.teacher_id for r in touched} <= locked.teachers
    assert {(r.session_date, r.timeslot_id) for r in touched} == set(locked.sessions)
    consistent(school.engine)


def test_l06_absences_moved_across_two_dates_in_opposite_directions(school):
    """The flow with two dates in one transaction, against itself, cancellations and assignments."""
    client, headers, t = school.client, school.headers, school.t
    for week in range(0, 24, 2):
        a, b = MONDAY + timedelta(weeks=week), MONDAY + timedelta(weeks=week + 1)
        first, second, third = (school.register(day, who).json()['id'] for day, who in ((a, t[0]), (b, t[1]), (a, t[2])))
        def edit(need, day, substitute=None):
            return client.put(f'/absences/{need}', headers=headers, json={'date': str(day), 'timeslot_id': school.slot, 'class_group': 'PgG', 'classroom': 'PgR',
                                                                          'task_left': 'x', 'observations': None, 'substitute_id': substitute})
        jobs = [lambda: edit(first, b), lambda: edit(second, a), lambda: client.delete(f'/absences/{third}', headers=headers),
                lambda: client.post('/hallway-duties/generate', headers=headers, params={'day': str(b)})]
        barrier = threading.Barrier(len(jobs))
        def go(job):
            barrier.wait(30)
            return job()
        with ThreadPoolExecutor(len(jobs)) as pool: answers = list(pool.map(go, jobs))
        assert [r.status_code for r in answers] == [200, 200, 204, 200], [r.text for r in answers]
    consistent(school.engine)

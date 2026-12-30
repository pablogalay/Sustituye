"""Scheduled jobs (Phase 1C.5, design 1.9, 11 and 13.11) on a real PostgreSQL 16, as
sustituye_app. Synthetic data only."""
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app import jobs
from app.history_check import run as history_check
from .conftest import BACKEND_DIR, admin_engine, role_url
from .helpers import seed_school
from .history_helpers import absence, assign, one, operation, post, year
from .test_guard_hardening_pg import place
from .test_intervals_pg import MONDAY, PAST_MONDAY, refused, school

RUN = "INSERT INTO scheduler_runs (job, run_date, trigger, status, finished_at) VALUES (:j, '2099-09-07', :t, :s, :f) RETURNING id"


def record_run(conn, job='DAILY_GENERATION', trigger='SCHEDULED', status='SUCCEEDED', finished='2099-09-07T08:00:00Z'):
    return one(conn, RUN, j=job, t=trigger, s=status, f=finished)


# ------------------------------------------------------------------ 1.9: the table

def test_one_successful_generation_per_day_and_any_number_of_the_rest(clean_db, app_engine):
    with app_engine.begin() as conn:
        for status in ('SUCCEEDED', 'FAILED', 'FAILED', 'SKIPPED', 'SKIPPED'): record_run(conn, status=status)
        for job in ('SESSION_CLOSE', 'DAILY_FINALIZE', 'IDEMPOTENCY_CLEANUP'):
            for _ in range(2): record_run(conn, job)
    refused(app_engine, record_run, '23505', 'uq_scheduler_runs_success')


@pytest.mark.parametrize('values, constraint', [
    (dict(job='SOMETHING'), 'ck_scheduler_runs_job'), (dict(trigger='CRON'), 'ck_scheduler_runs_trigger'), (dict(status='DONE'), 'ck_scheduler_runs_status'),
    (dict(status='RUNNING'), 'ck_scheduler_runs_finished'), (dict(status='FAILED', finished=None), 'ck_scheduler_runs_finished')])
def test_the_values_of_a_run_are_checked(clean_db, app_engine, values, constraint):
    refused(app_engine, lambda c: record_run(c, **values), '23514', constraint)


def test_the_application_neither_deletes_nor_truncates_runs(clean_db, app_engine):
    with app_engine.begin() as conn: record_run(conn)
    for statement in ('DELETE FROM scheduler_runs', 'TRUNCATE scheduler_runs'):
        refused(app_engine, lambda c: c.execute(text(statement)), '42501')


# ------------------------------------------------------------------ 11.3: one execution

def runs(engine):
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text("SELECT job, status, detail->>'code' FROM scheduler_runs ORDER BY id"))]


def statuses(engine):
    with engine.connect() as conn: return dict(conn.execute(text('SELECT id, status FROM duty_assignments')).all())


def consistent(engine):
    with engine.connect() as conn: assert history_check(conn)[0] == {}


@pytest.fixture()
def past(clean_db, app_engine):
    """An assignment in each of two sessions of a past Monday and one a week later, all of them
    open, and another whose session has not ended."""
    (p1, p2), t = school(clean_db, past=True)
    with clean_db.begin() as conn:
        year(conn, code='2099-2100', start='2099-09-01', end='2100-08-31', status='PLANNED')
        def covered(day, slot): return assign(conn, operation(conn, at='2025-09-01T08:00:00Z'), t[1], absence_id=absence(conn, day, slot, t[0]))
        ended = [covered(PAST_MONDAY, p1), covered(PAST_MONDAY, p2), covered(PAST_MONDAY + timedelta(days=7), p1)]
        pending = covered(MONDAY, p1)
    return SimpleNamespace(engine=clean_db, app=app_engine, ended=ended, pending=pending, teachers=t)


def test_s03_the_ended_sessions_of_a_day_are_closed_once(past):
    first = jobs.run(past.app, 'SESSION_CLOSE', 'SCHEDULED', run_date=PAST_MONDAY)
    assert first[0] == 'SUCCEEDED' and first[1]['completed'] == 2
    assert statuses(past.engine) == {past.ended[0]: 'COMPLETED', past.ended[1]: 'COMPLETED', past.ended[2]: 'ASSIGNED', past.pending: 'ASSIGNED'}
    with past.engine.connect() as conn:
        rows = conn.execute(text('SELECT d.end_reason, d.completion_evidence, o.kind, o.actor_type, d.closed_at = o.occurred_at, o.id FROM duty_assignments d '
                                 "JOIN operations o ON o.id = d.closed_operation_id WHERE d.status = 'COMPLETED'")).all()
        assert {tuple(r) for r in rows} == {('SESSION_ENDED', 'SESSION_ENDED', 'SESSION_CLOSE', 'SCHEDULER', True, rows[0][5])}
        assert one(conn, 'SELECT operation_id FROM scheduler_runs') == rows[0][5]
        written = one(conn, 'SELECT count(*) FROM operations')
    status, detail = jobs.run(past.app, 'SESSION_CLOSE', 'SCHEDULED', run_date=PAST_MONDAY)
    assert (status, detail) == ('SUCCEEDED', {'completed': 0, 'operations': []})
    with past.engine.connect() as conn: assert one(conn, 'SELECT count(*) FROM operations') == written  # nothing to do, nothing written
    consistent(past.engine)


def test_s04_the_daily_finalization_closes_every_date_and_nothing_unfinished(past):
    status, detail = jobs.run(past.app, 'DAILY_FINALIZE', 'SCHEDULED')
    assert status == 'SUCCEEDED' and detail['completed'] == 3 and len(detail['operations']) == 2  # one per date
    assert statuses(past.engine) == {**{i: 'COMPLETED' for i in past.ended}, past.pending: 'ASSIGNED'}
    consistent(past.engine)


@pytest.mark.parametrize('direction, expected', [(-1, 'COMPLETED'), (+1, 'ASSIGNED')])
@pytest.mark.parametrize('job', ['SESSION_CLOSE', 'DAILY_FINALIZE'])
def test_g02_a_legacy_assignment_is_closed_like_the_others_and_stays_legacy(clean_db, app_engine, job, direction, expected):
    row = place(clean_db, direction, 'LEGACY')
    with clean_db.connect() as conn: day = one(conn, 'SELECT session_date FROM duty_assignments')
    assert jobs.run(app_engine, job, run_date=day)[0] == 'SUCCEEDED'
    with clean_db.connect() as conn:
        assert conn.execute(text('SELECT status, mode FROM duty_assignments WHERE id = :i'), {'i': row.id}).one() == (expected, 'LEGACY')


def test_a_date_that_fails_does_not_stop_the_others_and_the_next_run_closes_it(past, monkeypatch):
    real = jobs.complete_ended
    def broken(db, recorder, day):
        count = real(db, recorder, day)
        if day == PAST_MONDAY: raise RuntimeError('correo de alguien@x.test')  # after writing: it must be undone
        return count
    monkeypatch.setattr(jobs, 'complete_ended', broken)
    status, detail = jobs.run(past.app, 'DAILY_FINALIZE')
    assert (status, detail['completed'], detail['failed_dates']) == ('FAILED', 1, {PAST_MONDAY.isoformat(): 'RuntimeError'})
    assert statuses(past.engine)[past.ended[0]] == 'ASSIGNED' and statuses(past.engine)[past.ended[2]] == 'COMPLETED'
    monkeypatch.undo()
    assert jobs.run(past.app, 'DAILY_FINALIZE')[1]['completed'] == 2
    with past.engine.connect() as conn: assert 'x.test' not in one(conn, "SELECT string_agg(detail::text, ' ') FROM scheduler_runs")
    consistent(past.engine)


def test_two_executions_of_a_job_at_once_do_it_once(past, monkeypatch):
    """The second one finds the first at work and leaves without waiting for it."""
    real, inside, go_on = jobs.complete_ended, threading.Event(), threading.Event()
    def slow(db, recorder, day):
        inside.set(); assert go_on.wait(30)
        return real(db, recorder, day)
    monkeypatch.setattr(jobs, 'complete_ended', slow)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(jobs.run, past.app, 'DAILY_FINALIZE')
        assert inside.wait(30)
        try:
            second = jobs.run(past.app, 'DAILY_FINALIZE')
            assert runs(past.engine) == [('DAILY_FINALIZE', 'RUNNING', None), ('DAILY_FINALIZE', 'SKIPPED', 'already_running')]
        finally: go_on.set()
        assert first.result(60)[0] == 'SUCCEEDED'
    assert second == ('SKIPPED', {'code': 'already_running'})
    assert jobs.run(past.app, 'DAILY_FINALIZE')[0] == 'SUCCEEDED'  # and the lock was released
    with past.engine.connect() as conn: assert one(conn, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'") == 0


def test_an_execution_that_died_is_recorded_as_failed_by_the_next_one(past):
    with past.app.begin() as conn:
        for job in ('SESSION_CLOSE', 'DAILY_FINALIZE'): record_run(conn, job, status='RUNNING', finished=None)
    assert jobs.run(past.app, 'DAILY_FINALIZE')[0] == 'SUCCEEDED'
    assert runs(past.engine) == [('SESSION_CLOSE', 'RUNNING', None), ('DAILY_FINALIZE', 'FAILED', 'interrupted'), ('DAILY_FINALIZE', 'SUCCEEDED', None)]


# ------------------------------------------------------------------ 5.5: IDEMPOTENCY_CLEANUP

def key(conn, name, age):
    conn.execute(text("INSERT INTO idempotency_keys (actor_scope, route, key, request_hash, created_at, response_status, response_body, completed_at) "
                      "VALUES ('S', 'R', :k, repeat('a', 64), now() - CAST(:a AS interval), 201, '{}', now())"), {'k': name, 'a': age})


def test_the_cleanup_deletes_only_keys_older_than_thirty_days(clean_db, app_engine):
    with clean_db.begin() as conn:
        for name, age in (('older', '720 hours 1 minute'), ('younger', '719 hours 59 minutes'), ('new', '0'), ('ancient', '400 days')): key(conn, name, age)
    assert jobs.run(app_engine, 'IDEMPOTENCY_CLEANUP') == ('SUCCEEDED', {'deleted': 2})
    with clean_db.connect() as conn: assert conn.execute(text('SELECT key FROM idempotency_keys ORDER BY key')).scalars().all() == ['new', 'younger']
    assert jobs.run(app_engine, 'IDEMPOTENCY_CLEANUP') == ('SUCCEEDED', {'deleted': 0})


# ------------------------------------------------------------------ the command

def command(*arguments, role='sustituye_app'):
    return subprocess.run([sys.executable, '-m', 'app.jobs', *arguments], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=120,
                          env={**os.environ, 'DATABASE_URL': role_url(role)})


def test_the_command_runs_a_job_as_the_application(past):
    done = command('daily-finalize', '--trigger', 'SCHEDULED')
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == 'SUCCEEDED completed=3'
    with past.engine.connect() as conn:
        assert conn.execute(text('SELECT job, trigger, status, finished_at IS NOT NULL FROM scheduler_runs')).all() == [('DAILY_FINALIZE', 'SCHEDULED', 'SUCCEEDED', True)]


def test_the_command_refuses_a_privileged_role_before_writing(past):
    done = command('daily-finalize', role='sustituye_migrator')
    assert done.returncode == 1 and 'FAILED' in done.stderr
    assert runs(past.engine) == [] and set(statuses(past.engine).values()) == {'ASSIGNED'}


def test_the_command_ends_with_an_error_when_the_job_fails(past, monkeypatch):
    monkeypatch.setattr('app.database.engine', past.app)
    monkeypatch.setattr(jobs, 'days_to_complete', lambda *a: 1 / 0)
    assert jobs.main(['daily-finalize']) == 1
    assert runs(past.engine) == [('DAILY_FINALIZE', 'FAILED', 'ZeroDivisionError')]


def test_s03_close_and_finalization_at_once_write_each_operation_once(past):
    """Different jobs, so different job locks: the date is what serialises them."""
    barrier = threading.Barrier(2)
    def go(job, **more):
        barrier.wait(30)
        return jobs.run(past.app, job, **more)
    with ThreadPoolExecutor(2) as pool:
        answers = [pool.submit(go, 'SESSION_CLOSE', run_date=PAST_MONDAY), pool.submit(go, 'DAILY_FINALIZE')]
        answers = [a.result(60) for a in answers]
    assert [a[0] for a in answers] == ['SUCCEEDED'] * 2 and sum(a[1]['completed'] for a in answers) == 3
    with past.engine.connect() as conn: assert one(conn, "SELECT count(*) FROM operations WHERE kind = 'SESSION_CLOSE'") == 2  # one per date
    consistent(past.engine)


# ------------------------------------------------------------------ 11.1 and 11.2: DAILY_GENERATION

@pytest.fixture()
def centre(pg_client, admin_headers, clean_db, app_engine, pg_sessionmaker):
    """A school of one session a day, where everybody is on duty; no corridor generated yet."""
    slots, t = seed_school(pg_sessionmaker, teachers=6)
    return SimpleNamespace(client=pg_client, headers=admin_headers, engine=clean_db, app=app_engine, slots=slots, t=t)


def generate(centre, **more):
    return jobs.run(centre.app, 'DAILY_GENERATION', **{'run_date': MONDAY, **more})


def corridors(engine):
    with engine.connect() as conn: return conn.execute(text('SELECT id, post, teacher_id, generated_operation_id FROM hallway_posts ORDER BY id')).all()


def test_s01_the_generation_of_a_day_is_done_once(centre):
    status, detail = generate(centre, trigger='SCHEDULED', detail={'sync_status': 'OK'})
    assert (status, detail) == ('SUCCEEDED', {'sync_status': 'OK', 'posts_created': 3, 'assigned': 3, 'uncovered': 0})
    done = corridors(centre.engine)
    with centre.engine.connect() as conn:
        assert conn.execute(text('SELECT o.kind, o.actor_type, r.trigger, r.status, r.detail = CAST(:d AS jsonb) FROM operations o JOIN scheduler_runs r ON r.operation_id = o.id'),
                            {'d': json.dumps(detail)}).all() == [('DAILY_GENERATION', 'SCHEDULER', 'SCHEDULED', 'SUCCEEDED', True)]
    # The load changes: a second generation would have something to say, and it does not speak.
    with centre.engine.begin() as conn: conn.execute(text('DELETE FROM availability'))
    assert generate(centre, trigger='CATCH_UP') == ('SKIPPED', {'code': 'already_done'})
    assert corridors(centre.engine) == done
    with centre.engine.connect() as conn: assert one(conn, 'SELECT count(*) FROM operations') == 1
    consistent(centre.engine)


def test_what_was_already_generated_is_kept_without_an_operation(centre):
    assert centre.client.post(f'/hallway-duties/generate?day={MONDAY}', headers=centre.headers).status_code == 200
    before = corridors(centre.engine)
    status, detail = generate(centre)
    assert (status, detail) == ('SUCCEEDED', {'posts_created': 0, 'assigned': 0, 'uncovered': 0}) and corridors(centre.engine) == before
    with centre.engine.connect() as conn: assert one(conn, "SELECT count(*) FROM operations WHERE kind = 'DAILY_GENERATION'") == 0


def test_s02_generation_and_a_new_absence_at_once_are_serialised(centre):
    """Whichever goes first, the absent teacher ends up without a corridor and the class covered."""
    for week in range(4):
        day, absent, barrier = MONDAY + timedelta(weeks=week), centre.t[week], threading.Barrier(2)
        def both(which):
            barrier.wait(30)
            if which: return generate(centre, run_date=day)[0]
            return centre.client.post('/absences', headers=centre.headers, json={'date': str(day), 'timeslot_id': centre.slots['Monday'], 'absent_teacher_id': absent,
                                                                                'class_group': 'PgG', 'classroom': 'PgR', 'task_left': 'x'}).status_code
        with ThreadPoolExecutor(2) as pool: assert list(pool.map(both, (0, 1))) == [201, 'SUCCEEDED']
        with centre.engine.connect() as conn:
            busy = conn.execute(text("SELECT teacher_id FROM duty_assignments WHERE session_date = :d AND status = 'ASSIGNED'"), {'d': day}).scalars().all()
        assert len(busy) == len(set(busy)) == 4 and absent not in busy
    consistent(centre.engine)


def test_s06_the_generation_goes_ahead_when_the_sync_failed_and_says_so(centre, caplog):
    status, detail = generate(centre, detail={'sync_status': 'FAILED'})
    assert status == 'SUCCEEDED' and detail['sync_status'] == 'FAILED' and detail['assigned'] == 3
    assert any(r.levelname == 'WARNING' and 'D-20' in r.getMessage() for r in caplog.records)
    (row,) = centre.client.get('/admin/scheduler-runs', headers=centre.headers).json()
    assert row['attention'] == ['SYNC_FAILED'] and row['status'] == 'SUCCEEDED'


def test_a_generation_that_fails_halfway_leaves_nothing_and_can_be_repeated(centre, monkeypatch):
    """Two sessions that day; the second one fails."""
    with centre.engine.begin() as conn:
        one(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Monday',2,'09:20','10:15') RETURNING id")
    real, calls = jobs.assign_hallway_duties, []
    def failing(*args):
        calls.append(args)
        if len(calls) == 2: raise RuntimeError('alguien@x.test')
        return real(*args)
    monkeypatch.setattr(jobs, 'assign_hallway_duties', failing)
    assert generate(centre) == ('FAILED', {'code': 'RuntimeError'})
    with centre.engine.connect() as conn: assert [one(conn, f'SELECT count(*) FROM {t}') for t in ('hallway_posts', 'duty_assignments', 'operations')] == [0, 0, 0]
    failed, = centre.client.get('/admin/scheduler-runs', headers=centre.headers).json()
    assert failed['attention'] == ['FAILED']
    monkeypatch.undo()
    status, detail = generate(centre, trigger='CATCH_UP')
    assert status == 'SUCCEEDED' and (detail['posts_created'], detail['assigned'], detail['uncovered']) == (6, 3, 3)  # nobody is on duty in the new one
    assert [r['attention'] for r in centre.client.get('/admin/scheduler-runs', headers=centre.headers).json()] == [[], []]
    consistent(centre.engine)


def attention(centre):
    """What is said of each execution, oldest first."""
    return [r['attention'] for r in reversed(centre.client.get('/admin/scheduler-runs', headers=centre.headers).json())]


def test_v02_the_failed_sync_is_told_whoever_generated(centre, monkeypatch):
    """D-20a. The computer was off: the catch-up generated first, and then the sync failed."""
    assert generate(centre, trigger='CATCH_UP')[0] == 'SUCCEEDED'
    assert generate(centre, detail={'sync_status': 'FAILED'}) == ('SKIPPED', {'sync_status': 'FAILED', 'code': 'already_done'})
    assert attention(centre) == [[], ['SYNC_FAILED']]
    generate(centre, detail={'sync_status': 'OK'})
    assert attention(centre) == [[], [], []]
    # And when sync and generation failed, and the catch-up generated.
    tuesday = MONDAY + timedelta(days=1)
    monkeypatch.setattr(jobs, 'school_slots_for', lambda *a: 1 / 0)
    assert generate(centre, run_date=tuesday, detail={'sync_status': 'FAILED'})[0] == 'FAILED'
    assert attention(centre)[-1] == ['FAILED']
    monkeypatch.undo()
    assert generate(centre, run_date=tuesday, trigger='CATCH_UP')[0] == 'SUCCEEDED'
    assert attention(centre)[-2:] == [['SYNC_FAILED'], []]


def test_v05_a_failure_solved_another_way_is_no_longer_told(centre, monkeypatch):
    monkeypatch.setattr(jobs, 'assign_hallway_duties', lambda *a: 1 / 0)
    monkeypatch.setattr(jobs, 'days_to_complete', lambda *a: 1 / 0)
    assert generate(centre)[0] == jobs.run(centre.app, 'SESSION_CLOSE')[0] == 'FAILED'
    assert attention(centre) == [['FAILED'], ['FAILED']]
    monkeypatch.undo()
    assert centre.client.post(f'/hallway-duties/generate?day={MONDAY}', headers=centre.headers).status_code == 200
    assert attention(centre) == [[], ['FAILED']]
    assert jobs.run(centre.app, 'DAILY_FINALIZE')[0] == 'SUCCEEDED'
    assert attention(centre) == [[], [], []]


def test_a_session_that_needs_an_administrator_does_not_stop_the_others(centre):
    """The holder of a post is absent and the assignment is LEGACY (7.6)."""
    with centre.engine.begin() as conn:
        second = one(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Monday',2,'09:20','10:15') RETURNING id")
        conn.execute(text("INSERT INTO availability (teacher_id, timeslot_id, duty_type) SELECT id, :s, 'GUARD' FROM teachers"), {'s': second})
        need, opened = post(conn, MONDAY, centre.slots['Monday']), operation(conn, 'LEGACY_MIGRATION', 'LEGACY')
        absence(conn, MONDAY, centre.slots['Monday'], centre.t[0])
    with admin_engine().begin() as conn:  # LEGACY rows only come from the migration
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        held = one(conn, "INSERT INTO duty_assignments (academic_year_id,activity_type,hallway_post_id,session_date,timeslot_id,teacher_id,mode,weight,opened_operation_id,session_start,session_end) "
                         "SELECT h.academic_year_id,'HALLWAY',h.id,h.date,h.timeslot_id,:t,'LEGACY',1,:o,s.start_time,s.end_time FROM hallway_posts h JOIN timeslots s ON s.id = h.timeslot_id "
                         'WHERE h.id = :n RETURNING id', t=centre.t[0], o=opened, n=need)
    status, detail = generate(centre)
    assert status == 'SUCCEEDED' and detail['blocked_assignments'] == [held] and detail['assigned'] == 3
    with centre.engine.connect() as conn:
        assert conn.execute(text('SELECT status, mode FROM duty_assignments WHERE id = :i'), {'i': held}).one() == ('ASSIGNED', 'LEGACY')
        assert one(conn, "SELECT count(*) FROM duty_assignments WHERE timeslot_id = :s AND status = 'ASSIGNED'", s=second) == 3
    assert centre.client.get('/admin/scheduler-runs', headers=centre.headers).json()[0]['attention'] == ['BLOCKED']


@pytest.mark.parametrize('day, code', [(MONDAY - timedelta(days=1), 'weekend'), (PAST_MONDAY, 'past_date')])
def test_a_day_without_a_generation_is_skipped(centre, day, code):
    assert generate(centre, run_date=day) == ('SKIPPED', {'code': code})
    assert corridors(centre.engine) == []


def test_a_day_without_sessions_or_outside_an_open_year(centre):
    assert generate(centre, run_date=MONDAY + timedelta(days=365)) == ('FAILED', {'code': 'no_academic_year'})
    with centre.engine.begin() as conn:
        year(conn, code='2100-2101', start='2100-09-01', end='2101-08-31', status='CLOSED')
        conn.execute(text("DELETE FROM availability WHERE timeslot_id = :s"), {'s': centre.slots['Friday']})
        conn.execute(text('DELETE FROM timeslots WHERE id = :s'), {'s': centre.slots['Friday']})
    assert generate(centre, run_date=MONDAY + timedelta(days=364)) == ('SKIPPED', {'code': 'academic_year_closed'})
    assert generate(centre, run_date=MONDAY + timedelta(days=4)) == ('SKIPPED', {'code': 'no_sessions_configured'})
    assert corridors(centre.engine) == []


def test_the_command_passes_the_result_of_the_sync(centre):
    done = command('daily-generation', '--trigger', 'CATCH_UP', '--sync-status', 'FAILED', '--date', MONDAY.isoformat())
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == 'SUCCEEDED sync_status=FAILED posts_created=3 assigned=3 uncovered=0'
    assert command('daily-finalize', '--date', MONDAY.isoformat()).returncode == 2


def test_only_an_administrator_sees_the_executions(centre, teacher_headers):
    assert centre.client.get('/admin/scheduler-runs', headers=teacher_headers).status_code == 403
    assert centre.client.get('/admin/scheduler-runs').status_code == 401

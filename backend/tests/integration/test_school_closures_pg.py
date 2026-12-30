"""Days without class (Phase 1C.6, migration 017) on PostgreSQL 16, as sustituye_app: what the
table refuses, the daily generation, and the races with whoever creates activity."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import text

from app import jobs
from app.history_check import run as history_check
from .history_helpers import one, operation, post
from .test_intervals_pg import MONDAY, refused
from .test_scheduler_pg import attention, centre, consistent, generate  # noqa: F401 (fixture)


def closure(conn, day=MONDAY, reason='Festivo'):
    return one(conn, 'INSERT INTO school_closures (date, reason, created_operation_id) VALUES (:d, :r, :o) RETURNING id', d=day, r=reason,
               o=operation(conn, 'SCHOOL_CLOSURE_CREATE', 'ADMIN'))


def withdraw(conn, item, op=None):
    conn.execute(text('UPDATE school_closures SET cancelled_operation_id = :o WHERE id = :i'), {'i': item, 'o': op or operation(conn, 'SCHOOL_CLOSURE_CANCEL', 'ADMIN')})


def mark(centre, day=MONDAY, end=None):
    return centre.client.post('/school-closures', headers=centre.headers, json={'starts_on': str(day), 'ends_on': str(end or day), 'reason': 'Festivo'})


# ------------------------------------------------------------------ the table

def test_what_the_table_refuses(clean_db, app_engine):
    with app_engine.begin() as conn: item = closure(conn)
    refused(app_engine, closure, '23505', 'uq_school_closures_date')
    refused(app_engine, lambda c: closure(c, MONDAY - timedelta(days=1)), '23514', 'ck_school_closures_weekday')
    refused(app_engine, lambda c: closure(c, MONDAY + timedelta(days=1), ' '), '23514', 'ck_school_closures_reason')
    for statement in ('DELETE FROM school_closures', "UPDATE school_closures SET reason = 'x'", "UPDATE school_closures SET date = date + 1", 'TRUNCATE school_closures'):
        refused(app_engine, lambda c: c.execute(text(statement)), '42501')
    with app_engine.begin() as conn: old = operation(conn, 'SCHOOL_CLOSURE_CANCEL', 'ADMIN')
    refused(app_engine, lambda c: withdraw(c, item, old), '23001', 'ck_school_closures_withdrawal')  # of another transaction
    with app_engine.begin() as conn: withdraw(conn, item)
    refused(app_engine, lambda c: withdraw(c, item), '23001', 'ck_school_closures_withdrawal')
    refused(app_engine, lambda c: c.execute(text('UPDATE school_closures SET cancelled_operation_id = NULL')), '23001', 'ck_school_closures_withdrawal')
    with app_engine.begin() as conn: closure(conn)  # the day can be marked again


def test_not_even_the_owner_deletes_or_edits_them(clean_db):
    with clean_db.begin() as conn: closure(conn)
    refused(clean_db, lambda c: c.execute(text('DELETE FROM school_closures')), '23001')
    refused(clean_db, lambda c: c.execute(text('TRUNCATE school_closures')), '23001')
    refused(clean_db, lambda c: c.execute(text("UPDATE school_closures SET reason = 'x'")), '23001', 'ck_school_closures_withdrawal')


def test_history_check_reports_activity_on_a_day_without_class(clean_db, centre):
    with clean_db.begin() as conn:
        closure(conn); need = post(conn, MONDAY, centre.slots['Monday'])
    with clean_db.connect() as conn: failures = history_check(conn)[0]
    assert {name: [tuple(r) for r in rows] for name, rows in failures.items()} == {'nothing is in force on a day without class (017)': [('hallway_post', need, MONDAY)]}


# ------------------------------------------------------------------ the daily generation

def test_the_generation_skips_a_day_without_class(centre):
    assert mark(centre).status_code == 201
    assert generate(centre, trigger='SCHEDULED', detail={'sync_status': 'OK'}) == ('SKIPPED', {'sync_status': 'OK', 'code': 'school_closed'})
    with centre.engine.connect() as conn: assert one(conn, 'SELECT count(*) FROM hallway_posts') == 0
    assert generate(centre, run_date=MONDAY + timedelta(days=1))[0] == 'SUCCEEDED'
    consistent(centre.engine)


def test_a_failure_of_a_day_marked_afterwards_is_no_longer_told(centre, monkeypatch):
    monkeypatch.setattr(jobs, 'assign_hallway_duties', lambda *a: 1 / 0)
    assert generate(centre)[0] == 'FAILED' and attention(centre) == [['FAILED']]
    mark(centre)
    assert attention(centre) == [[]]


def test_a_generated_day_is_marked_after_cancelling_its_corridors(centre):
    assert generate(centre)[0] == 'SUCCEEDED'
    assert mark(centre).json()['code'] == 'day_has_activity'
    assert centre.client.delete(f'/hallway-duties?day={MONDAY}', headers=centre.headers).status_code == 204
    assert mark(centre).status_code == 201
    assert generate(centre) == ('SKIPPED', {'code': 'school_closed'})  # rather than already_done
    with centre.engine.connect() as conn:
        assert conn.execute(text('SELECT DISTINCT h.status, h.teacher_id, d.status, d.end_reason, o.kind FROM hallway_posts h JOIN duty_assignments d ON d.hallway_post_id = h.id '
                                 'JOIN operations o ON o.id = d.closed_operation_id')).all() == [('CANCELLED', None, 'CANCELLED', 'NEED_CANCELLED', 'HALLWAY_CANCEL')]
        assert one(conn, 'SELECT coalesce(sum(load), 0) FROM v_teacher_load') == 0
    consistent(centre.engine)


# ------------------------------------------------------------------ at once

@pytest.mark.parametrize('activity', ['absence', 'by hand', 'job'])
def test_marking_a_day_and_creating_activity_at_once_let_only_one_in(centre, activity):
    for week in range(4):
        day, barrier = MONDAY + timedelta(weeks=week), threading.Barrier(2)
        def act():
            if activity == 'job': return generate(centre, run_date=day)[0] == 'SUCCEEDED'
            if activity == 'by hand': return centre.client.post(f'/hallway-duties/generate?day={day}', headers=centre.headers).status_code == 200
            return centre.client.post('/absences', headers=centre.headers, json={'date': str(day), 'timeslot_id': centre.slots['Monday'], 'absent_teacher_id': centre.t[0],
                                                                                 'class_group': 'PgG', 'classroom': 'PgR', 'task_left': 'x'}).status_code == 201
        def both(which):
            barrier.wait(30)
            return act() if which else mark(centre, day).status_code == 201
        with ThreadPoolExecutor(2) as pool: assert sorted(pool.map(both, (0, 1))) == [False, True]
    consistent(centre.engine)


def test_two_marks_at_once_leave_one_row(centre):
    barrier = threading.Barrier(2)
    def go(_):
        barrier.wait(30)
        return mark(centre, MONDAY, MONDAY + timedelta(days=4)).status_code
    with ThreadPoolExecutor(2) as pool: assert list(pool.map(go, range(2))) == [201, 201]
    with centre.engine.connect() as conn: assert one(conn, 'SELECT count(*) FROM school_closures') == 5 and one(conn, 'SELECT count(*) FROM operations') == 1

"""Concurrent (C-01..C-04) and deferred (D-01, D-02, D-04, D-05) scenarios of migration 014
on a real PostgreSQL 16 (Phase 1C.1, design 3.2, 3.6, 4 and 13).

Synthetic data only. Every concurrent scenario runs two transactions on two connections that
write their rows, meet at a barrier (both written, neither committed) and then commit: the
deferred checks run at COMMIT, serialised by the date lock of 011 (temporal_lock_date, the key
of lock_sessions). C-01 and C-02 repeat 50 times (design 13); C-03 and C-04 are deterministic.
A conflict is refused with SQLSTATE 23P01 by whichever of the three mechanisms of 3.1 runs
first: the trigger 3.6 (constraint ex_teacher_real_time), the GiST of 014 or the exclusion of
009; the API answers all three with one 409 (D-06, test_intervals_pg.py).

Two direct SQL writers that take no lock before inserting two conflicting assignments can
each wait, at COMMIT, for the other one's row in the exclusion check: PostgreSQL detects the
cycle and aborts one with 40P01 (design 4.3, "un escritor externo por SQL puede provocar un
ciclo"; the API retries it, 4.6). The application never gets there: it takes the date with
lock_sessions first (4.3), so the second writer waits before inserting and gets 23P01.
"""
import threading
import time
from datetime import date, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.services import lock_sessions
from .conftest import admin_engine
from .history_helpers import absence, assign, close, one, operation, post, seed_people, year

MONDAY = date(2099, 9, 7)
REPEAT = 50
CONFLICT = '23P01'
DEADLOCK = '40P01'  # declared for direct SQL writers without the application's lock order (4.3)
TRIGGER = 'ex_teacher_real_time'
# How the ABSENT branch names the assignment: by the old column (011's query, which runs first
# and sees the projection of 015) or by the assignment itself (014).
SEEN_AS = ('SUBSTITUTION', 'ASSIGNMENT')
ANY_MECHANISM = {TRIGGER, 'ex_duty_assignments_real_time', 'ex_duty_assignments_teacher_session'}


def mondays(count):
    """``count`` Mondays of the 2099/2100 year, one a week from MONDAY (the last, 2100-08-16)."""
    return [MONDAY + timedelta(weeks=k) for k in range(count)]


def outcome(error):
    orig = getattr(error, 'orig', None)
    return getattr(orig, 'sqlstate', None), getattr(getattr(orig, 'diag', None), 'constraint_name', None), str(orig)


def race(engine, *builds, delays=None, lock=None):
    """Runs each ``build(conn)`` in its own transaction and thread; all of them write, wait at
    a barrier and then commit (after ``delays[i]`` seconds). With ``lock`` = (date, timeslot_id)
    they follow the application instead: barrier, lock_sessions, write, commit. Returns, per
    build, 'committed' or (sqlstate, constraint, message)."""
    barrier = threading.Barrier(len(builds))
    results = [None] * len(builds)

    def run(i):
        try:
            with engine.connect() as conn:
                with conn.begin():
                    if lock:
                        barrier.wait(timeout=30)
                        lock_sessions(Session(bind=conn), lock)
                        builds[i](conn)
                    else:
                        builds[i](conn)
                        barrier.wait(timeout=30)
                    if delays: time.sleep(delays[i])
            results[i] = 'committed'
        except DBAPIError as error:
            results[i] = outcome(error)
        except Exception as error:  # a broken barrier or anything else: recorded, never hidden
            results[i] = ('unexpected', None, repr(error))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(builds))]
    for t in threads: t.start()
    for t in threads: t.join(timeout=120)
    return results


def one_committed_one_refused(results, constraints, deadlock_allowed=False):
    """Exactly one transaction committed and the other was refused with 23P01 by one of
    ``constraints`` (or, for direct SQL writers, aborted by the deadlock detector); returns the
    refusal."""
    committed = [r for r in results if r == 'committed']
    refused = [r for r in results if r != 'committed']
    assert len(committed) == 1 and len(refused) == 1, results
    sqlstate, constraint, _ = refused[0]
    if deadlock_allowed and sqlstate == DEADLOCK: return refused[0]
    assert sqlstate == CONFLICT and constraint in constraints, results
    return refused[0]


def school(engine, teachers=4):
    """Monday P1 08:25-09:20 and P2 09:20-10:15 of 2099/2100, ``teachers`` teachers."""
    with engine.begin() as conn:
        slots, people = seed_people(conn, teachers)
        year(conn, code='2099-2100', start='2099-09-01', end='2100-08-31')
    return slots, people


def odd_slot(engine):
    """A Tuesday session 09:00-09:55: on a Monday date it overlaps P1 (09:00-09:20) and P2
    (09:20-09:55) in real time without being either of them."""
    with engine.begin() as conn:
        return one(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Tuesday',1,'09:00','09:55') RETURNING id")


def incoherent_absence(day, slot, absent):
    """An absence on a Monday with the Tuesday session, written as the history backfill writes
    the old incoherent rows (without triggers, by the bootstrap superuser). The assignments that
    cover it copy the Tuesday hours: the only way two new assignments overlap partially."""
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        return one(conn, "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,academic_year_id,status) "
                         "VALUES (:d,:s,:a,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x',"
                         "(SELECT id FROM academic_years WHERE code = '2099-2100'),'ACTIVE') RETURNING id", d=day, s=slot, a=absent)


def occupied(engine, teacher):
    """Occupying assignments and active absences of ``teacher``, per date."""
    with engine.connect() as conn:
        return dict(conn.execute(text(
            "SELECT day, count(*) FROM ("
            " SELECT session_date AS day FROM duty_assignments WHERE teacher_id = :t AND status IN ('ASSIGNED','COMPLETED')"
            " UNION ALL SELECT date FROM absences WHERE absent_teacher_id = :t AND status = 'ACTIVE') x GROUP BY day"), {'t': teacher}).all())


# ------------------------------------------------------------------ C-01

@pytest.mark.parametrize('writer', ['application', 'direct_sql'])
def test_c01_two_conflicting_assignments_committed_together_one_gets_23p01(clean_db, writer):
    """50 races of two new assignments of one teacher: the even ones in the same session, a substitution and a corridor
    post (all three mechanisms see it; two substitutions would not get this far, because
    uq_substitute_per_slot is immediate), the odd ones in two sessions that overlap partially (the GiST and
    3.6 see it, 009 does not). With the application's lock order the loser always gets 23P01;
    direct SQL writers may instead get the declared 40P01 (4.3), never two commits."""
    (p1, _), t = school(clean_db)
    odd = odd_slot(clean_db)
    days = mondays(REPEAT)
    needs = []
    with clean_db.begin() as conn:
        for k, day in enumerate(days):
            first = absence(conn, day, p1, t[0])
            second = post(conn, day, p1) if k % 2 == 0 else None
            needs.append([first, second])
    for k, day in enumerate(days):
        if k % 2: needs[k][1] = incoherent_absence(day, odd, t[1])
    mechanisms = set()
    for k, (first, second) in enumerate(needs):
        results = race(clean_db, *(lambda c, n=n: assign(c, operation(c), t[2], **n) for n in ({'absence_id': first}, {'post_id' if k % 2 == 0 else 'absence_id': second})),
                       lock=(days[k], p1) if writer == 'application' else None)
        sqlstate, constraint, _ = one_committed_one_refused(results, ANY_MECHANISM if k % 2 == 0 else ANY_MECHANISM - {'ex_duty_assignments_teacher_session'},
                                                            deadlock_allowed=writer == 'direct_sql')
        mechanisms.add(constraint if sqlstate == CONFLICT else sqlstate)
    assert occupied(clean_db, t[2]) == {day: 1 for day in days}
    assert mechanisms <= ANY_MECHANISM | ({DEADLOCK} if writer == 'direct_sql' else set()), mechanisms


# ------------------------------------------------------------------ C-02

@pytest.mark.parametrize('first', ['assignment', 'absence'])
def test_c02_an_assignment_and_an_absence_of_one_teacher_committed_together(clean_db, first):
    """50 races per order: the transaction named ``first`` commits right after the barrier,
    the other one 0.1 s later and waits for the date lock while the first commits. The second
    sees the first and is refused by its own check: 3.6 (assignment against ABSENT) or the
    ABSENT branch of 014 (absence against ASSIGNMENT)."""
    (p1, _), t = school(clean_db)
    days = mondays(REPEAT)
    with clean_db.begin() as conn:
        needs = [absence(conn, day, p1, t[0]) for day in days]
    refused_side = {'assignment': 0, 'absence': 0}
    for day, need in zip(days, needs):
        builds = {'assignment': lambda c, n=need: assign(c, operation(c), t[2], absence_id=n),
                  'absence': lambda c, d=day: absence(c, d, p1, t[2])}
        order = [first, 'absence' if first == 'assignment' else 'assignment']
        results = race(clean_db, builds[order[0]], builds[order[1]], delays=(0, 0.1))
        _, _, message = one_committed_one_refused(results, {TRIGGER})
        side = order[results.index('committed') ^ 1]
        refused_side[side] += 1
        assert (f'{side} ' in message) and any(word in message for word in (('ABSENT',) if side == 'assignment' else SEEN_AS)), message
    assert occupied(clean_db, t[2]) == {day: 1 for day in days}
    assert refused_side[order[1]] >= 1, refused_side  # the order of the test was exercised at least once


# ------------------------------------------------------------------ C-03

def test_c03_an_assignment_against_a_corridor_post_partial_overlap_and_consecutive(clean_db):
    """Deterministic, once: a substitution in the Tuesday session (09:00-09:55 on Monday) and a
    corridor post in P1 (08:25-09:20) overlap 09:00-09:20 -> one of them is refused; a
    substitution in P2 and a corridor post in P1 are consecutive -> both commit."""
    (p1, p2), t = school(clean_db)
    odd = odd_slot(clean_db)
    overlap_day, consecutive_day = mondays(2)
    partial = incoherent_absence(overlap_day, odd, t[0])
    with clean_db.begin() as conn:
        corridor = post(conn, overlap_day, p1)
        corridor_p1 = post(conn, consecutive_day, p1)
        need_p2 = absence(conn, consecutive_day, p2, t[0])
    results = race(clean_db, lambda c: assign(c, operation(c), t[2], absence_id=partial),
                   lambda c: assign(c, operation(c), t[2], post_id=corridor))
    one_committed_one_refused(results, ANY_MECHANISM - {'ex_duty_assignments_teacher_session'}, deadlock_allowed=True)
    results = race(clean_db, lambda c: assign(c, operation(c), t[2], absence_id=need_p2),
                   lambda c: assign(c, operation(c), t[2], post_id=corridor_p1))
    assert results == ['committed', 'committed'], results
    assert occupied(clean_db, t[2]) == {overlap_day: 1, consecutive_day: 2}


# ------------------------------------------------------------------ C-04

def test_c04_direct_sql_waits_for_the_date_lock_taken_by_the_api(clean_db, app_sessionmaker):
    """The API (sustituye_app, lock_sessions) holds the date; a direct SQL transaction inserts
    an assignment for T and commits: its COMMIT waits for the date lock. The API records T's
    absence and commits; the SQL transaction then sees it and is refused (3.6, ABSENT)."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        need = absence(conn, MONDAY, p1, t[0])
    api = app_sessionmaker()
    try:
        lock_sessions(api, (MONDAY, p1))
        results = []

        def direct_sql():
            results.extend(race(clean_db, lambda c: assign(c, operation(c), t[2], absence_id=need)))

        worker = threading.Thread(target=direct_sql)
        worker.start()
        worker.join(timeout=2)
        assert worker.is_alive() and results == []  # blocked at COMMIT on the date lock
        api.execute(text("INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left) "
                         "VALUES (:d,:s,:t,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x')"),
                    {'d': MONDAY, 's': p1, 't': t[2]})  # the columns the API writes (R-05: never source)
        api.commit()
    finally:
        api.close()
    worker.join(timeout=30)
    assert not worker.is_alive()
    assert results[0][:2] == (CONFLICT, TRIGGER) and 'ABSENT' in results[0][2], results
    assert occupied(clean_db, t[2]) == {MONDAY: 1}  # only the absence


# ------------------------------------------------------------------ D-01, D-02, D-04, D-05

def test_d01_insert_and_release_in_one_transaction_with_a_committed_third_party(clean_db):
    """T already holds a committed assignment in P1 and an absence in P2. Inserting T in other
    needs of those sessions and releasing them in the same transaction commits without error:
    the exclusions skip the dead version and 3.6 re-reads a row that no longer occupies."""
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn:
        held = assign(conn, operation(conn), t[3], absence_id=absence(conn, MONDAY, p1, t[0]))
        absence(conn, MONDAY, p2, t[3])
        # a corridor in P1: a second substitution there is refused at once (uq_substitute_per_slot)
        other_p1, other_p2 = {'post_id': post(conn, MONDAY, p1)}, {'absence_id': absence(conn, MONDAY, p2, t[1])}
    with clean_db.begin() as conn:
        op_id = operation(conn)
        for need in (other_p1, other_p2):
            close(conn, assign(conn, op_id, t[3], **need), 'RELEASED', op_id, end_reason='TEACHER_ABSENT')
    with clean_db.connect() as conn:
        assert one(conn, "SELECT count(*) FROM duty_assignments WHERE teacher_id = :t AND status = 'RELEASED'", t=t[3]) == 2
        assert one(conn, "SELECT id FROM duty_assignments WHERE teacher_id = :t AND status = 'ASSIGNED'", t=t[3]) == held


def test_d02_insert_release_and_replace_validates_only_the_replacement(clean_db):
    """INSERT A (X), A -> RELEASED, INSERT B (Y, replaces = A): only Y is checked. X is absent
    in that session, so A would be refused if it were still checked; a busy Y is refused, a free
    Y commits. Variant of 13 (D-02 PG): releasing a teacher and inserting them in another
    overlapping need of the same session, in one transaction, commits without error."""
    (p1, _), t = school(clean_db, teachers=5)
    with clean_db.begin() as conn:
        need = absence(conn, MONDAY, p1, t[0])
        absence(conn, MONDAY, p1, t[1])  # X = t1 is absent in P1
        busy = assign(conn, operation(conn), t[4], post_id=post(conn, MONDAY, p1))  # t4 is busy in P1
        other = absence(conn, MONDAY, p1, t[3])
    created = {}

    def replace_with(substitute):
        def build(c):
            op_id = operation(c)
            first = assign(c, op_id, t[1], absence_id=need)
            close(c, first, 'RELEASED', op_id, end_reason='TEACHER_ABSENT')
            created['B'] = assign(c, op_id, substitute, absence_id=need, replaces=first)
        return build

    with clean_db.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin():
                replace_with(t[4])(conn)
    sqlstate, constraint, message = outcome(error.value)
    assert sqlstate == CONFLICT and constraint in ANY_MECHANISM, message
    # B (teacher t4) is the one checked, never A; seen by its row or by the column projected from it
    assert f'teacher {t[4]} ' in message or constraint != TRIGGER, message
    assert constraint != TRIGGER or f"assignment {created['B']} " in message or f'substitution of absence {need} ' in message, message
    with clean_db.begin() as conn:
        replace_with(t[2])(conn)
    with clean_db.begin() as conn:  # D-02 PG
        op_id = operation(conn)
        close(conn, busy, 'RELEASED', op_id, end_reason='TEACHER_ABSENT')
        moved = assign(conn, op_id, t[4], absence_id=other)
    with clean_db.connect() as conn:
        assert one(conn, "SELECT teacher_id FROM duty_assignments WHERE absence_id = :n AND status = 'ASSIGNED'", n=need) == t[2]
        assert one(conn, 'SELECT count(*) FROM duty_assignments WHERE replaces_assignment_id IS NOT NULL') == 1
        assert one(conn, "SELECT array_agg(id) FROM duty_assignments WHERE teacher_id = :t AND status = 'ASSIGNED'", t=t[4]) == [moved]


def test_d04_relocating_a_teacher_checks_the_new_assignment_against_the_rest(clean_db):
    """X holds A1 in P1 and A3 in P2 (committed). Releasing A1 and inserting X in a need that
    overlaps only P1 commits (A1 no longer counts); in a need that overlaps P1 AND P2 (the
    Tuesday session on a Monday) it is refused because of A3, the rest."""
    (p1, p2), t = school(clean_db, teachers=5)
    odd = odd_slot(clean_db)
    with clean_db.begin() as conn:
        a1 = assign(conn, operation(conn), t[4], absence_id=absence(conn, MONDAY, p1, t[0]))
        a3 = assign(conn, operation(conn), t[4], absence_id=absence(conn, MONDAY, p2, t[0]))
        same_session = absence(conn, MONDAY, p1, t[1])
    both_sessions = incoherent_absence(MONDAY, odd, t[2])

    def relocate(need):
        def build(c):
            op_id = operation(c)
            close(c, a1, 'RELEASED', op_id, end_reason='TEACHER_ABSENT')
            return assign(c, op_id, t[4], absence_id=need)
        return build

    with clean_db.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin():
                relocate(both_sessions)(conn)
    sqlstate, constraint, message = outcome(error.value)
    assert sqlstate == CONFLICT and constraint in ANY_MECHANISM - {'ex_duty_assignments_teacher_session'}, message
    assert constraint != TRIGGER or f'ASSIGNMENT {a3} ' in message
    with clean_db.begin() as conn:
        relocated = relocate(same_session)(conn)
    with clean_db.connect() as conn:
        rows = dict(conn.execute(text('SELECT id, status FROM duty_assignments WHERE teacher_id = :t'), {'t': t[4]}).all())
    assert rows == {a1: 'RELEASED', a3: 'ASSIGNED', relocated: 'ASSIGNED'}


def test_d05_repeated_events_of_one_row_give_the_same_result(clean_db):
    """An absence updated several times in one transaction queues one deferred event per
    statement: with a conflict all of them refuse (one 23P01, nothing kept); without one, the
    repeated checks are idempotent and the COMMIT succeeds."""
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn:
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))

    def absent_and_edited(slot):
        def build(c):
            mine = absence(c, MONDAY, slot, t[2])
            for note in ('a', 'b', 'c'):
                c.execute(text('UPDATE absences SET observations = :o WHERE id = :i'), {'o': note, 'i': mine})
            assert one(c, 'SELECT observations FROM absences WHERE id = :i', i=mine) == 'c'
        return build

    for _ in range(2):  # the same result each time
        with clean_db.connect() as conn:
            with pytest.raises(DBAPIError) as error:
                with conn.begin():
                    absent_and_edited(p1)(conn)
        assert outcome(error.value)[:2] == (CONFLICT, TRIGGER) and any(word in outcome(error.value)[2] for word in SEEN_AS)
    with clean_db.begin() as conn:
        absent_and_edited(p2)(conn)
    with clean_db.connect() as conn:
        assert one(conn, "SELECT array_agg(observations) FROM absences WHERE absent_teacher_id = :t", t=t[2]) == ['c']

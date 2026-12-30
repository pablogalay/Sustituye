"""Migration 013_guard_hardening on a real PostgreSQL 16 (AUD-01, AUD-07, AUD-09, AUD-10,
SERIALIZABLE, LEGACY closing and D-14). The reversibility of 013 is in test_migrations.py.

D-14 uses the REAL clock: sessions are placed THREE HOURS before or after the current time of
Madrid, never with a replaced clock. Window of fragility: at night and around weekends there
is no school session three hours away (sessions are Monday to Friday and cannot cross
midnight), so ``session_ending`` takes the nearest possible one further away. The expected
result is the same, with a larger margin; what is lost in those hours is only precision (a
session of another day does not prove that the TIME, and not just the date, is compared).
A test would only fail by time if it took three hours to run or if the clock of the machine
jumped.
"""
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.locking import date_lock_key
from app.services.sessions import WEEKDAYS
from .conftest import BACKEND_DIR, admin_engine, migrator_url, reset_schema, run_alembic
from .helpers import seed_school
from .history_helpers import absence, assign, cancel_post, change_absence, close, one, operation, post, seed_people, staffed_post, year
from .test_history_backfill import build_school, snapshot

MADRID = ZoneInfo('Europe/Madrid')
MONDAY = date(2099, 9, 7)
IN_USE = '23S01'
UNSUPPORTED = '0A000'  # feature_not_supported


def diag(error):
    """(SQLSTATE, constraint name) of a refused statement."""
    return getattr(error.orig, 'sqlstate', None), getattr(error.orig.diag, 'constraint_name', None)


def refused(engine, build, sqlstate, constraint=None, *, isolation=None):
    """Runs ``build`` in its own transaction and expects PostgreSQL to refuse it (at the
    statement or at COMMIT) with exactly that SQLSTATE and constraint name."""
    with engine.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin():
                if isolation: conn.execute(text(f'SET TRANSACTION ISOLATION LEVEL {isolation}'))
                build(conn)
    assert diag(error.value) == (sqlstate, constraint), error.value
    return error.value


def add_slot(conn, weekday='Monday', period=1, start='08:25', end='09:20'):
    return one(conn, 'INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES (:w,:p,:s,:e) RETURNING id', w=weekday, p=period, s=start, e=end)


def set_slot(conn, slot, **columns):
    conn.execute(text(f"UPDATE timeslots SET {', '.join(f'{c} = :{c}' for c in columns)} WHERE id = :id"), {**columns, 'id': slot})


# ------------------------------------------------------------------ AUD-10: weekday values

@pytest.mark.parametrize('weekday', ['monday', 'Lunes', 'Saturday', 'Sunday', ''])
def test_a_session_with_an_unknown_weekday_is_refused(clean_db, weekday):
    refused(clean_db, lambda c: add_slot(c, weekday), '23514', 'ck_timeslots_weekday')


def test_the_weekdays_of_the_application_are_accepted_and_cannot_be_updated_to_another(clean_db):
    with clean_db.begin() as conn:
        slots = [add_slot(conn, day) for day in WEEKDAYS]
    assert len(slots) == 5
    refused(clean_db, lambda c: set_slot(c, slots[0], weekday='Lunes'), '23514', 'ck_timeslots_weekday')


# ------------------------------------------------------------------ AUD-01: sessions in use

CHANGES = [{'weekday': 'Friday'}, {'start_time': '08:30'}, {'end_time': '09:10'}]
REFERENCES = ('absences', 'hallway_posts', 'availability', 'duty_assignments', 'load_adjustments', 'assignment_statistics')


def refer(conn, table, slot, teachers):
    """Leaves ``slot`` referenced by ``table`` (duty_assignments needs its absence too)."""
    if table == 'absences': absence(conn, MONDAY, slot, teachers[0])
    elif table == 'hallway_posts': post(conn, MONDAY, slot)
    elif table == 'availability':
        conn.execute(text("INSERT INTO availability (teacher_id,timeslot_id,duty_type) VALUES (:t,:s,'GUARD')"), {'t': teachers[0], 's': slot})
    elif table == 'assignment_statistics':
        conn.execute(text('INSERT INTO assignment_statistics (teacher_id,timeslot_id,assignment_count) VALUES (:t,:s,1)'), {'t': teachers[0], 's': slot})
    else:
        year_id = year(conn, start='2099-09-01', end='2100-08-31')
        if table == 'duty_assignments': assign(conn, operation(conn), teachers[1], absence_id=absence(conn, MONDAY, slot, teachers[0]))
        else:
            conn.execute(text("INSERT INTO load_adjustments (academic_year_id,teacher_id,activity_type,timeslot_id,amount,kind,operation_id) "
                              "VALUES (:y,:t,'SUBSTITUTION',:s,1,'MANUAL',:o)"), {'y': year_id, 't': teachers[0], 's': slot, 'o': operation(conn, 'LOAD_ADJUSTMENT', 'ADMIN', 'synthetic')})


def test_every_table_that_references_sessions_is_protected(clean_db):
    """A table added later with a foreign key to timeslots must be added to the guard."""
    with clean_db.connect() as conn:
        found = {r[0] for r in conn.execute(text("SELECT conrelid::regclass::text FROM pg_constraint WHERE contype = 'f' AND confrelid = 'public.timeslots'::regclass"))}
        source = {name: one(conn, 'SELECT prosrc FROM pg_proc WHERE oid = to_regprocedure(:f)', f=f'public.{name}()')
                  for name in ('timeslots_lock_references', 'timeslots_protect_referenced')}
    assert found == set(REFERENCES)
    for name, body in source.items(): assert all(f'public.{table}' in body for table in found), name


@pytest.mark.parametrize('table', REFERENCES)
def test_a_session_in_use_cannot_change(clean_db, table):
    with clean_db.begin() as conn:
        (slot, other), teachers = seed_people(conn)
        refer(conn, table, slot, teachers)
    for change in CHANGES:
        error = refused(clean_db, lambda c: set_slot(c, slot, **change), IN_USE, 'trg_timeslots_protect_referenced')
        assert isinstance(error, IntegrityError)  # drivers treat the code as an integrity error
        assert table in str(error.orig) and 'cannot change' in str(error.orig)
    with clean_db.begin() as conn:
        set_slot(conn, other, weekday='Friday', start_time='10:00', end_time='11:00')  # the one not in use can
        before = tuple(conn.execute(text('SELECT weekday, start_time::text, end_time::text FROM timeslots WHERE id = :i'), {'i': slot}).one())
    assert before == ('Monday', '08:25:00', '09:20:00')


@pytest.mark.parametrize('change', CHANGES)
def test_a_session_not_in_use_can_change_without_overlapping_another(clean_db, change):
    with clean_db.begin() as conn:
        (slot, other), _ = seed_people(conn)
        set_slot(conn, slot, **change)
        column, value = next(iter(change.items()))
        assert one(conn, f'SELECT {column}::text FROM timeslots WHERE id = :i', i=slot).startswith(value)
    refused(clean_db, lambda c: set_slot(c, slot, weekday='Monday', start_time='08:25', end_time='09:30'), '23P01', 'ex_timeslots_no_overlap')


def test_writing_the_same_values_or_another_column_is_not_a_change(clean_db):
    with clean_db.begin() as conn:
        (slot, _), teachers = seed_people(conn)
        refer(conn, 'absences', slot, teachers)
        set_slot(conn, slot, weekday='Monday', start_time='08:25', end_time='09:20')
        set_slot(conn, slot, period_number=7)
        assert one(conn, 'SELECT period_number FROM timeslots WHERE id = :i', i=slot) == 7


@pytest.mark.parametrize('isolation', ['REPEATABLE READ', 'SERIALIZABLE'])
def test_sessions_only_change_under_read_committed(clean_db, isolation):
    with clean_db.begin() as conn: slot = add_slot(conn)
    error = refused(clean_db, lambda c: set_slot(c, slot, end_time='09:10'), UNSUPPORTED, isolation=isolation)
    assert isolation in str(error.orig)


def wait_until_blocked(engine, pid, timeout=30):
    """Returns when backend ``pid`` is waiting for a lock: observed in PostgreSQL, so the
    order of events does not depend on how long anything takes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if one(conn, 'SELECT cardinality(pg_blocking_pids(:p))', p=pid): return
        time.sleep(0.02)
    raise AssertionError(f'backend {pid} never had to wait for a lock')


def in_background(pool, engine, build):
    """Runs ``build`` in its own transaction in another thread. Returns (backend pid, future
    with None if it was committed or the diag of the refusal)."""
    started, pid = threading.Event(), []

    def run():
        try:
            with engine.begin() as conn:
                pid.append(one(conn, 'SELECT pg_backend_pid()')); started.set()
                build(conn)
        except DBAPIError as error: return diag(error)
        finally: started.set()
    future = pool.submit(run)
    assert started.wait(timeout=30) and pid, 'the concurrent transaction never started'
    return pid[0], future


@pytest.mark.parametrize('change', CHANGES)
def test_changing_a_session_waits_for_a_record_being_inserted_and_is_refused(clean_db, change):
    """01-e, record first: its transaction is open when the change arrives."""
    with clean_db.begin() as conn: (slot, _), teachers = seed_people(conn)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with clean_db.connect() as writer:  # rolled back if anything fails, so the pool never hangs
            absence(writer, MONDAY, slot, teachers[0])
            pid, changing = in_background(pool, clean_db, lambda c: set_slot(c, slot, **change))
            wait_until_blocked(clean_db, pid)
            writer.commit()
        assert changing.result(timeout=30) == (IN_USE, 'trg_timeslots_protect_referenced')
    with clean_db.connect() as conn:
        assert tuple(conn.execute(text('SELECT weekday, (SELECT count(*) FROM absences) FROM timeslots WHERE id = :i'), {'i': slot}).one()) == ('Monday', 1)


def test_a_record_waits_for_a_session_being_changed_and_sees_the_new_weekday(clean_db):
    """01-e, change first: without the table lock the record would have read the old weekday
    before waiting on the foreign key, and both would have been committed."""
    with clean_db.begin() as conn: (slot, _), teachers = seed_people(conn)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with clean_db.connect() as changer:
            set_slot(changer, slot, weekday='Friday')
            pid, inserting = in_background(pool, clean_db, lambda c: absence(c, MONDAY, slot, teachers[0]))
            wait_until_blocked(clean_db, pid)
            changer.commit()
        assert inserting.result(timeout=30) == ('23514', 'ck_session_weekday')
    with clean_db.connect() as conn:
        assert tuple(conn.execute(text('SELECT weekday, (SELECT count(*) FROM absences) FROM timeslots WHERE id = :i'), {'i': slot}).one()) == ('Friday', 0)


# ------------------------------------------------------------------ AUD-07: search_path

PINNED = (
    'history_reject_modification()', 'history_check_record_change_entity()', 'history_need_academic_year()', 'history_touch_absence()',
    'history_reject_absence_delete()', 'history_reject_provenance_change()', 'history_reject_truncate()', 'history_reject_hallway_post_delete()',
    'history_availability_defaults()', 'history_guard_academic_year()', 'history_reject_assignment_delete()', 'history_guard_assignment()',
    'temporal_weekday_name(date)', 'temporal_check_session()', 'temporal_teacher_conflicts(integer,date,integer,text,integer)',
    'temporal_lock_date(date)', 'temporal_raise_conflict(integer,date,text,integer,text,integer,integer)', 'temporal_check_absence()',
    'temporal_check_hallway_post()', 'idempotency_check_completed()', 'timeslots_lock_references()', 'timeslots_protect_referenced()',
    # 014_assignment_intervals
    'duty_assignment_session_times()', 'duty_assignment_real_time_check()',
    'temporal_assignment_conflicts(integer,date,time without time zone,time without time zone,integer,boolean)',
    # 015_projection_and_ledgers
    'operation_transaction()', 'need_reject_reactivation()', 'need_cancelled_check()', 'load_adjustment_operation()', 'project_assignment()',
    'need_reject_projected_write()', 'need_recorded_check()',
    # 016_scheduler_runs
    'need_cancelled_by()',
    # 017_school_closures
    'school_closure_guard()')


@pytest.mark.parametrize('function', PINNED)
def test_the_function_has_a_fixed_search_path(clean_db, function):
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT proconfig FROM pg_proc WHERE oid = to_regprocedure(:f)', f=f'public.{function}') == ['search_path=pg_catalog, public']


def test_no_function_of_public_outside_extensions_is_left_without_search_path(clean_db):
    with clean_db.connect() as conn:
        rows = conn.execute(text(
            "SELECT p.oid::regprocedure::text, p.proconfig FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' "
            "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e')")).all()
    assert {name for name, _ in rows} == set(PINNED)
    assert [name for name, config in rows if config != ['search_path=pg_catalog, public']] == []


def test_a_schema_ahead_of_pg_catalog_cannot_impersonate_the_date_lock(clean_db, pg_sessionmaker):
    """07-b. Everything is created and rolled back inside the same transaction."""
    slots, teachers = seed_school(pg_sessionmaker)
    with clean_db.connect() as conn:
        conn.execute(text('CREATE SCHEMA impostor'))
        conn.execute(text("CREATE FUNCTION impostor.pg_advisory_xact_lock(bigint) RETURNS void LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'impostor executed'; END $$"))
        conn.execute(text('SET LOCAL search_path = impostor, pg_catalog, public'))
        with pytest.raises(DBAPIError, match='impostor executed'):  # the trap works for a call that is not protected
            with conn.begin_nested(): conn.execute(text('SELECT pg_advisory_xact_lock(CAST(1 AS bigint))'))
        staffed_post(conn, MONDAY, slots['Monday'], teachers[0])
        conn.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert held_date_lock(conn)
        conn.rollback()


# ------------------------------------------------------------------ isolation levels

def held_date_lock(conn, day=MONDAY):
    """The current transaction holds the advisory lock of the date (one 64-bit key)."""
    return one(conn, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objsubid = 1 AND granted AND pid = pg_backend_pid() "
                     'AND (classid::bigint << 32) + objid::bigint = :key', key=date_lock_key(day)) == 1


@pytest.mark.parametrize('kind', ['absence', 'post'])
def test_only_read_committed_can_write_the_activities_of_a_teacher(clean_db, pg_sessionmaker, kind):
    slots, teachers = seed_school(pg_sessionmaker)

    def write(conn):
        if kind == 'absence': absence(conn, MONDAY, slots['Monday'], teachers[0])
        else: staffed_post(conn, MONDAY, slots['Monday'], teachers[0])
    for isolation in ('SERIALIZABLE', 'REPEATABLE READ'):
        error = refused(clean_db, write, UNSUPPORTED, isolation=isolation)
        assert isolation in str(error.orig) and 'use READ COMMITTED' in str(error.orig)
    with clean_db.begin() as conn:
        conn.execute(text('SET TRANSACTION ISOLATION LEVEL READ COMMITTED'))
        write(conn)
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT (SELECT count(*) FROM absences) + (SELECT count(*) FROM hallway_posts)') == 1


# ------------------------------------------------------------------ LEGACY closing and D-14

MARGIN = timedelta(hours=3)


def session_ending(direction: int):
    """(date, start, end) of a school session that ended (-1) or will end (+1) at least three
    hours from now in Madrid: exactly three when that is a school day and the one-hour
    session does not cross midnight; otherwise the nearest one further away."""
    end = datetime.now(MADRID).replace(tzinfo=None, second=0, microsecond=0) + direction * MARGIN
    if end.hour < 1:  # would start on the previous day
        end = end.replace(hour=23, minute=0) - timedelta(days=1) if direction < 0 else end.replace(hour=1, minute=0)
    while end.weekday() > 4:
        end = (end + direction * timedelta(days=1)).replace(hour=12, minute=0)
    return end.date(), (end - timedelta(hours=1)).time(), end.time()


def place(engine, direction, mode='AUTO'):
    """One assignment in a session around now. LEGACY rows only come from the migration, so
    they are written without triggers by the bootstrap superuser (test database only)."""
    day, start, end = session_ending(direction)
    an_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)  # closings are recorded now, always later
    with engine.begin() as conn:
        teachers = [one(conn, "INSERT INTO teachers (first_name,last_name,email,active) VALUES ('G',:n,:m,true) RETURNING id",
                        n=f'T{i}', m=f'g{i}@x.test') for i in range(2)]
        one(conn, "INSERT INTO class_groups (name) VALUES ('GG') RETURNING id")
        one(conn, "INSERT INTO classrooms (name) VALUES ('GR') RETURNING id")
        year(conn, start=day - timedelta(days=30), end=day + timedelta(days=30))
        need = absence(conn, day, add_slot(conn, WEEKDAYS[day.weekday()], 1, start, end), teachers[0])
        if mode != 'LEGACY':
            return SimpleNamespace(engine=engine, id=assign(conn, operation(conn, at=an_hour_ago), teachers[1], absence_id=need))
        opened = operation(conn, 'LEGACY_MIGRATION', 'LEGACY', at=an_hour_ago)
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        # Without triggers nothing copies the session times (014): written as the backfill does.
        assignment = one(conn, "INSERT INTO duty_assignments (academic_year_id,activity_type,absence_id,session_date,timeslot_id,teacher_id,mode,opened_operation_id,"
                               "session_start,session_end) SELECT a.academic_year_id,'SUBSTITUTION',a.id,a.date,a.timeslot_id,:t,'LEGACY',:o,s.start_time,s.end_time "
                               "FROM absences a JOIN timeslots s ON s.id = a.timeslot_id WHERE a.id = :n RETURNING id",
                         t=teachers[1], o=opened, n=need)
    return SimpleNamespace(engine=engine, id=assignment)


def finish(conn, row, status, *, kind, actor, reason=None):
    """The closing a correct caller would write for each status."""
    op_id = operation(conn, kind, actor, reason)
    if status == 'ANNULLED':
        conn.execute(text("UPDATE duty_assignments SET status='ANNULLED', closed_operation_id=:o, end_reason='CORRECTION', annulled_operation_id=:o, "
                          "annulled_reason='RECORD_ERROR' WHERE id=:id"), {'o': op_id, 'id': row.id})
    else: close(conn, row.id, status, op_id, end_reason='TEACHER_ABSENT', evidence='SESSION_ENDED' if status == 'COMPLETED' else None)


def finished(row, status, **op):
    with row.engine.begin() as conn: finish(conn, row, status, **op)
    with row.engine.connect() as conn: assert one(conn, 'SELECT status FROM duty_assignments WHERE id = :i', i=row.id) == status


CORRECTION = dict(kind='CORRECTION', actor='ADMIN', reason='Registrada por error')


@pytest.mark.parametrize('status', ['RELEASED', 'CANCELLED', 'ANNULLED'])
def test_undoing_a_legacy_assignment_requires_an_admin_correction(clean_db, status):
    row = place(clean_db, +1, 'LEGACY')
    for op in (dict(kind='ABSENCE_UPDATE', actor='SYSTEM'), dict(kind='ABSENCE_UPDATE', actor='ADMIN', reason='x'),
               dict(kind='CORRECTION', actor='SYSTEM', reason='x')):
        refused(clean_db, lambda c: finish(c, row, status, **op), '23514', 'ck_duty_assignments_legacy_closing')
    # a correction without a reason cannot even be recorded (009)
    refused(clean_db, lambda c: finish(c, row, status, kind='CORRECTION', actor='ADMIN'), '23514', 'ck_operations_correction_reason')
    finished(row, status, **CORRECTION)


def test_completing_a_legacy_assignment_keeps_the_previous_rules(clean_db):
    finished(place(clean_db, -1, 'LEGACY'), 'COMPLETED', kind='SESSION_CLOSE', actor='SCHEDULER')


@pytest.mark.parametrize('status', ['RELEASED', 'CANCELLED'])
def test_a_legacy_assignment_is_not_released_after_its_session_even_with_a_correction(clean_db, status):
    row = place(clean_db, -1, 'LEGACY')
    refused(clean_db, lambda c: finish(c, row, status, **CORRECTION), '23514', 'ck_duty_assignments_closing_time')
    finished(row, 'ANNULLED', **CORRECTION)


# The result cannot depend on the time zone of the session that closes the assignment: the
# extreme zones are more hours away from Madrid than the margin.
ZONES = ['Europe/Madrid', 'Pacific/Kiritimati', 'Pacific/Pago_Pago']


@pytest.mark.parametrize('zone', ZONES)
@pytest.mark.parametrize('status', ['RELEASED', 'CANCELLED'])
def test_before_the_session_ends_an_assignment_can_be_released_or_cancelled(clean_db, status, zone):
    row = place(clean_db, +1)
    with clean_db.begin() as conn:
        conn.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
        finish(conn, row, status, kind='ABSENCE_UPDATE', actor='SYSTEM')
    with clean_db.connect() as conn: assert one(conn, 'SELECT status FROM duty_assignments WHERE id = :i', i=row.id) == status


@pytest.mark.parametrize('zone', ZONES)
@pytest.mark.parametrize('status', ['RELEASED', 'CANCELLED'])
def test_after_the_session_ends_it_can_no_longer_be_released_nor_cancelled(clean_db, status, zone):
    """S-05: the assignment is still ASSIGNED (nobody has closed the session) and it is refused
    all the same, also to an administrator's correction."""
    row = place(clean_db, -1)
    for op in (dict(kind='ABSENCE_UPDATE', actor='SYSTEM'), CORRECTION):
        def build(conn):
            conn.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
            finish(conn, row, status, **op)
        error = refused(clean_db, build, '23514', 'ck_duty_assignments_closing_time')
        assert 'only COMPLETED or ANNULLED' in str(error.orig)


@pytest.mark.parametrize('zone', ZONES)
@pytest.mark.parametrize('mode, op', [('AUTO', dict(kind='SESSION_CLOSE', actor='SCHEDULER')), ('AUTO', CORRECTION), ('LEGACY', dict(kind='SESSION_CLOSE', actor='SCHEDULER'))])
def test_h07_before_the_session_ends_it_cannot_be_completed(clean_db, mode, op, zone):
    """016 (design 2.2): COMPLETED says the session ended with it still assigned."""
    row = place(clean_db, +1, mode)
    def build(conn):
        conn.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
        finish(conn, row, 'COMPLETED', **op)
    refused(clean_db, build, '23514', 'ck_duty_assignments_completion_time')
    finished(row, 'RELEASED', **CORRECTION)


def test_after_the_session_ends_it_can_be_completed(clean_db):
    row = place(clean_db, -1)
    finished(row, 'COMPLETED', kind='SESSION_CLOSE', actor='SCHEDULER')
    refused(clean_db, lambda c: finish(c, row, 'RELEASED', **CORRECTION), '23514')  # final since 009: not a closing


def test_after_the_session_ends_it_can_be_annulled_by_a_correction(clean_db):
    row = place(clean_db, -1)
    refused(clean_db, lambda c: finish(c, row, 'ANNULLED', kind='ABSENCE_UPDATE', actor='SYSTEM'), '23514')
    finished(row, 'ANNULLED', **CORRECTION)


# ------------------------------------------------------------------ AUD-09: application and direct SQL

def wait_for_date_lock(engine, day, timeout=30):
    """Returns when some backend waits for the advisory lock whose key is the application's
    date_lock_key(day): proves that both writers use the same key."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if one(conn, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objsubid = 1 AND NOT granted "
                         'AND (classid::bigint << 32) + objid::bigint = :key', key=date_lock_key(day)): return
        time.sleep(0.02)
    raise AssertionError('nobody waited for the lock of the date')


# Whichever runs first at COMMIT: all of them answer 409 (D-06).
REAL_TIME = {'ex_teacher_real_time', 'ex_duty_assignments_real_time', 'ex_duty_assignments_teacher_session'}


def register(client, headers, slot, teacher):
    return client.post('/absences', headers=headers, json={'date': str(MONDAY), 'timeslot_id': slot, 'absent_teacher_id': teacher,
                                                           'class_group': 'PgG', 'classroom': 'PgR', 'task_left': 'x'})


@pytest.mark.parametrize('booked', ['absent', 'substitute'])
def test_a_direct_writer_waits_for_the_application_and_is_refused(pg_client, admin_headers, pg_sessionmaker, clean_db, monkeypatch, booked):
    """09-a, application first. POST /absences has chosen its substitute and is stopped before
    its COMMIT; a writer that knows nothing of the application books one of its teachers.
    The writer waits at its COMMIT, for the lock of the date or for the transaction of the
    application (exclusion constraint), whichever is checked first."""
    import app.routers.absences as routes
    slots, teachers = seed_school(pg_sessionmaker, teachers=2)
    teacher = teachers[0] if booked == 'absent' else teachers[1]
    chosen, go_on = threading.Event(), threading.Event()
    original = routes.assign_hallway_duties

    def paused(db, *args, **kw):
        result = original(db, *args, **kw)
        db.flush(); chosen.set()
        assert go_on.wait(timeout=60), 'the test never released the application'
        return result
    monkeypatch.setattr(routes, 'assign_hallway_duties', paused)

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            request = pool.submit(register, pg_client, admin_headers, slots['Monday'], teachers[0])
            assert chosen.wait(timeout=30), 'the application never reached the end of its flow'
            pid, direct = in_background(pool, clean_db, lambda c: staffed_post(c, MONDAY, slots['Monday'], teacher, 'DIRECT'))
            wait_until_blocked(clean_db, pid)
            assert not direct.done()
        finally: go_on.set()
        response, outcome = request.result(timeout=60), direct.result(timeout=60)
    assert response.status_code == 201 and response.json()['substitute_teacher_id'] == teachers[1], response.text
    assert outcome[0] == '23P01' and outcome[1] in REAL_TIME, outcome
    with clean_db.connect() as conn:
        assert one(conn, "SELECT count(*) FROM hallway_posts WHERE post = 'DIRECT' OR teacher_id = :t", t=teacher) == 0


def test_the_application_waits_for_a_direct_writer_and_chooses_another_teacher(pg_client, admin_headers, pg_sessionmaker, clean_db):
    """09-a, direct writer first: it holds the lock of the date that its own trigger took, and
    it has booked one of the two possible substitutes."""
    slots, teachers = seed_school(pg_sessionmaker, teachers=4)
    absent, booked, free, other_absent = teachers
    with ThreadPoolExecutor(max_workers=1) as pool:
        with clean_db.connect() as direct:
            need = absence(direct, MONDAY, slots['Monday'], other_absent)
            assign(direct, operation(direct), booked, absence_id=need)
            direct.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))  # the deferred check runs now, as at COMMIT
            assert held_date_lock(direct)
            request = pool.submit(register, pg_client, admin_headers, slots['Monday'], absent)
            wait_for_date_lock(clean_db, MONDAY)
            assert not request.done()
            direct.commit()
        response = request.result(timeout=60)
    assert response.status_code == 201 and response.json()['substitute_teacher_id'] == free, response.text
    with clean_db.connect() as conn:
        assert conn.execute(text('SELECT absent_teacher_id, substitute_teacher_id FROM absences ORDER BY id')).all() == [(other_absent, booked), (absent, free)]
        assert one(conn, 'SELECT count(*) FROM hallway_posts WHERE teacher_id IS NOT NULL') == 0  # nobody was left for the corridors


@pytest.mark.parametrize('need', ['absences', 'hallway_posts'])
def test_a_cancelled_need_is_not_reactivated_busy_or_not(clean_db, pg_sessionmaker, need):
    """09-c. 011 refused it only while the teacher was busy; since 015 (D-04) the reactivation
    itself is refused, also with the teacher free again."""
    slots, teachers = seed_school(pg_sessionmaker)
    slot, busy = slots['Monday'], teachers[1]
    with clean_db.begin() as conn:
        row = absence(conn, MONDAY, slot, teachers[1]) if need == 'absences' else post(conn, MONDAY, slot)
        change_absence(conn, row, 'CANCEL') if need == 'absences' else cancel_post(conn, row)
    with clean_db.begin() as conn:
        staffed_post(conn, MONDAY, slot, busy, 'DIRECT')
    reactivate = f"UPDATE {need} SET status = 'ACTIVE' WHERE id = :i"
    refused(clean_db, lambda c: c.execute(text(reactivate), {'i': row}), '23001', 'ck_need_reactivation')
    with clean_db.begin() as conn:
        assert one(conn, f'SELECT status FROM {need} WHERE id = :i', i=row) == 'CANCELLED'
        close(conn, one(conn, "SELECT id FROM duty_assignments WHERE status = 'ASSIGNED'"), 'RELEASED', operation(conn), end_reason='REASSIGNED')
    refused(clean_db, lambda c: c.execute(text(reactivate), {'i': row}), '23001', 'ck_need_reactivation')


# ------------------------------------------------------------------ the rehearsal clock (design 1.10)

def test_the_rehearsal_clock_still_works_and_leaves_nothing_in_013(pg_engine):
    """Same sequence as scripts/import_json_history_rehearsal.py, with its own functions: 010
    runs under the clock override and the later revisions, 013 included, without it."""
    from scripts import import_json_history_rehearsal as tool
    instant = datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc)
    try:
        reset_schema(pg_engine)
        run_alembic('upgrade', tool.IMPORT_REVISION)
        with pg_engine.begin() as conn: build_school(conn)
        with pg_engine.connect() as conn: before = snapshot(conn)
        run_alembic('upgrade', tool.SCHEMA_REVISION)
        tool.install_clock(pg_engine, instant)
        try:
            step = tool.alembic(migrator_url(), 'upgrade', tool.FINAL_REVISION, extra_env={'PGOPTIONS': f'-c search_path={tool.CLOCK_SCHEMA},pg_catalog,public'})
        finally: dependents = tool.remove_clock(pg_engine)
        assert step.returncode == 0, step.stderr[-2000:]
        assert dependents == []
        run_alembic('upgrade', 'head')
        with pg_engine.connect() as conn:
            assert one(conn, "SELECT occurred_at FROM operations WHERE kind = 'LEGACY_MIGRATION'") == instant  # the override was active in 010
            assert conn.execute(text(tool.CLOCK_TEXT_REFERENCES)).all() == []
            assert snapshot(conn) == before
        assert [row for row in tool.run_probes(pg_engine) if row[2] != 'OK'] == []
        done = subprocess.run([sys.executable, '-m', 'app.history_check'], cwd=BACKEND_DIR, env={**os.environ, 'DATABASE_URL': migrator_url()},
                              capture_output=True, text=True)
        assert done.returncode == 0, done.stdout
    finally:
        reset_schema(pg_engine)
        run_alembic('upgrade', 'head')

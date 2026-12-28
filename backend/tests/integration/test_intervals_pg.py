"""Migration 014_assignment_intervals on a real PostgreSQL 16 (Phase 1C.1, design 1.5 and 3.6).

Synthetic data only. The reversibility of 014 (013 -> 014 -> 013 with LEGACY data) is in
test_migrations.py; the concurrent scenarios (C-01..C-04) and the deferred ones (D-*) are in
test_intervals_concurrency_pg.py.
"""
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from .history_helpers import absence, assign, close, one, operation, seed_people, year

MONDAY = date(2099, 9, 7)
RESTRICT = '23001'  # restrict_violation, raised by the duty_assignments guard


def diag(error):
    return getattr(error.orig, 'sqlstate', None), getattr(error.orig.diag, 'constraint_name', None)


def refused(engine, build, sqlstate, constraint=None):
    """``build`` in its own transaction must be refused (statement or COMMIT) with that
    SQLSTATE and constraint name."""
    with engine.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin():
                build(conn)
    assert diag(error.value) == (sqlstate, constraint), error.value
    return error.value


def school(engine, teachers=4):
    """Monday P1 08:25-09:20 and P2 09:20-10:15 of 2099/2100, ``teachers`` teachers."""
    with engine.begin() as conn:
        slots, people = seed_people(conn, teachers)
        year(conn, code='2099-2100', start='2099-09-01', end='2100-08-31')
    return slots, people


def times(conn, assignment_id):
    return tuple(conn.execute(text('SELECT session_start::text, session_end::text FROM duty_assignments WHERE id = :i'), {'i': assignment_id}).one())


# ------------------------------------------------------------------ Q-01, Q-02: copied from timeslots

def test_session_times_are_copied_from_the_timeslot(clean_db):
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn:
        first = assign(conn, operation(conn), t[1], absence_id=absence(conn, MONDAY, p1, t[0]))
        second = assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p2, t[0]))
        assert times(conn, first) == ('08:25:00', '09:20:00')
        assert times(conn, second) == ('09:20:00', '10:15:00')


def test_session_times_sent_by_the_client_are_ignored(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        need = absence(conn, MONDAY, p1, t[0])
        assignment = one(conn, "INSERT INTO duty_assignments (academic_year_id,activity_type,absence_id,session_date,timeslot_id,teacher_id,mode,"
                               "availability_type,weight,opened_operation_id,session_start,session_end) "
                               "SELECT academic_year_id,'SUBSTITUTION',id,date,timeslot_id,:t,'AUTO','GUARD',1,:o,'12:00','23:59' FROM absences WHERE id = :n RETURNING id",
                         t=t[1], o=operation(conn), n=need)
        assert times(conn, assignment) == ('08:25:00', '09:20:00')


# ------------------------------------------------------------------ Q-04: NOT NULL and identity

def test_session_times_are_not_null_and_immutable(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        nullable = dict(conn.execute(text("SELECT column_name, is_nullable FROM information_schema.columns "
                                          "WHERE table_schema = 'public' AND table_name = 'duty_assignments' AND column_name IN ('session_start','session_end')")).all())
        assignment = assign(conn, operation(conn), t[1], absence_id=absence(conn, MONDAY, p1, t[0]))
    assert nullable == {'session_start': 'NO', 'session_end': 'NO'}
    for change in ("session_start = '08:00'", "session_end = '10:00'", "session_start = '08:25', session_end = '09:21'"):
        error = refused(clean_db, lambda c: c.execute(text(f'UPDATE duty_assignments SET {change} WHERE id = :i'), {'i': assignment}), RESTRICT)
        assert 'identity columns are immutable' in str(error.orig)
    with clean_db.connect() as conn:
        assert times(conn, assignment) == ('08:25:00', '09:20:00')


# ------------------------------------------------------------------ Q-03: the one-time fill

def test_the_guard_admits_one_fill_with_the_session_times_and_nothing_else(clean_db):
    """The rule 014 uses for its own backfill, exercised on a row put back to NULL inside a
    transaction that is rolled back (the migrator owns the table; nothing persists)."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        assignment = assign(conn, operation(conn), t[1], absence_id=absence(conn, MONDAY, p1, t[0]))
    with clean_db.connect() as conn:
        outer = conn.begin()
        conn.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))  # no pending events: ALTER TABLE is allowed below
        conn.execute(text('ALTER TABLE duty_assignments ALTER COLUMN session_start DROP NOT NULL, ALTER COLUMN session_end DROP NOT NULL'))
        conn.execute(text('ALTER TABLE duty_assignments DISABLE TRIGGER trg_duty_assignments_guard'))
        conn.execute(text('UPDATE duty_assignments SET session_start = NULL, session_end = NULL WHERE id = :i'), {'i': assignment})
        conn.execute(text('ALTER TABLE duty_assignments ENABLE TRIGGER trg_duty_assignments_guard'))

        def attempt(assignments):
            savepoint = conn.begin_nested()
            try:
                conn.execute(text(f'UPDATE duty_assignments SET {assignments} WHERE id = :i'), {'i': assignment})
            except DBAPIError as error:
                savepoint.rollback()
                return diag(error)[0], str(error.orig)
            savepoint.commit()
            return None

        wrong_value = attempt("session_start = '08:25', session_end = '09:30'")
        with_other_change = attempt("session_start = '08:25', session_end = '09:20', end_reason = 'X'")
        only_one = attempt("session_start = '08:25'")
        assert wrong_value[0] == with_other_change[0] == only_one[0] == RESTRICT, (wrong_value, with_other_change, only_one)
        assert 'one-time fill' in wrong_value[1]
        assert attempt("session_start = '08:25', session_end = '09:20'") is None  # the fill itself
        again = attempt("session_start = '08:20', session_end = '09:20'")
        assert again[0] == RESTRICT and 'identity columns are immutable' in again[1]
        assert times(conn, assignment) == ('08:25:00', '09:20:00')
        outer.rollback()


# ------------------------------------------------------------------ Q-05: D-14 reads session_end

def test_the_closing_rule_reads_the_assignments_own_session_end(clean_db):
    with clean_db.connect() as conn:
        source = one(conn, "SELECT prosrc FROM pg_proc WHERE oid = 'public.history_guard_assignment()'::regprocedure")
        config = one(conn, "SELECT proconfig::text FROM pg_proc WHERE oid = 'public.history_guard_assignment()'::regprocedure")
    assert "(OLD.session_date + OLD.session_end) AT TIME ZONE 'Europe/Madrid'" in source
    assert 'session_ends_at FROM public.timeslots' not in source.replace('\n', ' ').replace('  ', ' ')
    assert config == '{"search_path=pg_catalog, public"}'


# ------------------------------------------------------------------ Q-16: no new write privilege

def test_no_role_gains_a_write_privilege_and_the_readers_see_the_new_columns(clean_db):
    with clean_db.connect() as conn:
        def has(role, column, privilege):
            return one(conn, "SELECT has_column_privilege(:r, 'public.duty_assignments', :c, :p)", r=role, c=column, p=privilege)
        for column in ('session_start', 'session_end'):
            for privilege in ('INSERT', 'UPDATE', 'REFERENCES'):
                assert has('sustituye_app', column, privilege) is False, (column, privilege)
                assert has('sustituye_diag', column, privilege) is False, (column, privilege)
                assert has('sustituye_backup', column, privilege) is False, (column, privilege)
            for role in ('sustituye_app', 'sustituye_diag', 'sustituye_backup'):
                assert has(role, column, 'SELECT') is True, (role, column)
        for privilege in ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'TRIGGER'):
            assert one(conn, "SELECT has_table_privilege('sustituye_app', 'public.duty_assignments', :p)", p=privilege) is False, privilege
        functions = [r[0] for r in conn.execute(text(
            "SELECT p.oid::regprocedure::text FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace "
            "AND p.proname IN ('duty_assignment_session_times') AND p.prosecdef"))]
    assert functions == []  # no SECURITY DEFINER function arrives with 1C.1


# ------------------------------------------------------------------ Q-06: ex_duty_assignments_real_time

REAL_TIME = 'ex_duty_assignments_real_time'
SAME_SESSION = 'ex_duty_assignments_teacher_session'
EXCLUSION = '23P01'


def test_the_exclusion_constraint_is_the_one_of_the_design(clean_db):
    with clean_db.connect() as conn:
        definition = one(conn, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n", n=REAL_TIME)
        deferred = conn.execute(text('SELECT condeferrable, condeferred FROM pg_constraint WHERE conname = :n'), {'n': REAL_TIME}).one()
    assert definition == ("EXCLUDE USING gist (teacher_id WITH =, tsrange((session_date + session_start), (session_date + session_end), '[)'::text) WITH &&) "
                          "WHERE ((((status)::text = ANY ((ARRAY['ASSIGNED'::character varying, 'COMPLETED'::character varying])::text[])) "
                          "AND ((mode)::text <> 'LEGACY'::text))) DEFERRABLE INITIALLY DEFERRED")
    assert tuple(deferred) == (True, True)


def test_two_new_assignments_of_one_teacher_in_one_session_cannot_be_committed(clean_db):
    (p1, _), t = school(clean_db)

    def build(conn):
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[1]))  # accepted here: checked at COMMIT
    with clean_db.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin(): build(conn)
    sqlstate, constraint = diag(error.value)
    assert sqlstate == EXCLUSION and constraint in (REAL_TIME, SAME_SESSION), error.value  # either one, both answer 409 (D-06)
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT count(*) FROM duty_assignments') == 0


def test_the_real_time_exclusion_alone_detects_the_conflict_when_checked_immediately(clean_db):
    """The same conflict with the GiST constraint checked at the statement: it is this
    constraint, not the per-session one of 009, that refuses it."""
    (p1, _), t = school(clean_db)
    with clean_db.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin():
                conn.execute(text(f'SET CONSTRAINTS {REAL_TIME} IMMEDIATE'))
                assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
                assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[1]))
    assert diag(error.value) == (EXCLUSION, REAL_TIME)


def overlapping_sessions_on_one_date(conn, teachers):
    """Two needs of one date whose sessions are DIFFERENT and overlap in real time (09:00-09:20).
    Consistent data cannot have them (sessions of a weekday do not overlap and a need's date
    falls on its session's weekday), so the weekday check of 011 is disabled for this
    transaction only: it is the shape of the LEGACY anomalies of copia.json."""
    conn.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
    conn.execute(text('ALTER TABLE absences DISABLE TRIGGER trg_absences_session_weekday'))
    monday_p1 = one(conn, "SELECT id FROM timeslots WHERE weekday = 'Monday' AND period_number = 1")
    tuesday = one(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Tuesday',1,'09:00','09:55') RETURNING id")
    day = date(2099, 9, 8)  # a Tuesday
    return absence(conn, day, monday_p1, teachers[0]), absence(conn, day, tuesday, teachers[1])


def test_the_real_time_exclusion_compares_times_not_sessions(clean_db):
    """Different sessions overlapping on one date: the per-session constraint of 009 does not
    see it, the real-time one does (checked at the statement; everything is rolled back)."""
    _, t = school(clean_db)
    with clean_db.connect() as conn:
        outer = conn.begin()
        try:
            first, second = overlapping_sessions_on_one_date(conn, t)
            conn.execute(text(f'SET CONSTRAINTS {REAL_TIME} IMMEDIATE'))
            assign(conn, operation(conn), t[2], absence_id=first)
            with pytest.raises(DBAPIError) as error:
                with conn.begin_nested():
                    assign(conn, operation(conn), t[2], absence_id=second)
            assert diag(error.value) == (EXCLUSION, REAL_TIME)
        finally:
            outer.rollback()


def test_consecutive_sessions_and_other_dates_are_accepted(clean_db):
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn:
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))  # 08:25-09:20
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p2, t[1]))  # 09:20-10:15: [) intervals
        assign(conn, operation(conn), t[2], absence_id=absence(conn, date(2099, 9, 14), p1, t[0]))  # same session, next Monday
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT count(*) FROM duty_assignments WHERE teacher_id = :t', t=t[2]) == 3


def test_a_released_assignment_no_longer_occupies(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        first = assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
        close(conn, first, 'RELEASED', operation(conn), end_reason='TEACHER_ABSENT')
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[1]))
    with clean_db.connect() as conn:
        assert one(conn, "SELECT count(*) FROM duty_assignments WHERE teacher_id = :t AND status = 'ASSIGNED'", t=t[2]) == 1

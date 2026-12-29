"""Migration 014_assignment_intervals on a real PostgreSQL 16 (Phase 1C.1, design 1.5 and 3.6).

Synthetic data only. The reversibility of 014 (013 -> 014 -> 013 with LEGACY data) is in
test_migrations.py; the concurrent scenarios (C-01..C-04) and the deferred ones (D-*) are in
test_intervals_concurrency_pg.py.
"""
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from .conftest import admin_engine, reset_schema, run_alembic, truncate_all
from .history_helpers import absence, assign, change_absence, close, one, operation, post, seed_people, year
from .test_history_backfill import FUTURE

MONDAY = date(2099, 9, 7)
PAST_MONDAY = date(2025, 9, 8)  # an assignment is COMPLETED only once its session has ended (016)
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


def school(engine, teachers=4, past=False):
    """Monday P1 08:25-09:20 and P2 09:20-10:15 of 2099/2100, ``teachers`` teachers. With
    ``past``, of 2025/2026: PAST_MONDAY."""
    with engine.begin() as conn:
        slots, people = seed_people(conn, teachers)
        if past: year(conn, code='2025-2026', start='2025-09-01', end='2026-08-31')
        else: year(conn, code='2099-2100', start='2099-09-01', end='2100-08-31')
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

def test_only_the_application_writes_the_assignments_and_the_readers_see_the_new_columns(clean_db):
    """Design 6.3: INSERT and UPDATE of the whole table; the triggers of 014 copy the hours from
    the session and never let them change."""
    with clean_db.connect() as conn:
        def has(role, column, privilege):
            return one(conn, "SELECT has_column_privilege(:r, 'public.duty_assignments', :c, :p)", r=role, c=column, p=privilege)
        for column in ('session_start', 'session_end'):
            for privilege in ('INSERT', 'UPDATE', 'REFERENCES'):
                assert has('sustituye_app', column, privilege) is (privilege != 'REFERENCES'), (column, privilege)
                assert has('sustituye_diag', column, privilege) is False, (column, privilege)
                assert has('sustituye_backup', column, privilege) is False, (column, privilege)
            for role in ('sustituye_app', 'sustituye_diag', 'sustituye_backup'):
                assert has(role, column, 'SELECT') is True, (role, column)
        for privilege in ('DELETE', 'TRUNCATE', 'TRIGGER'):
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
        assign(conn, operation(conn), t[2], post_id=post(conn, MONDAY, p1))  # accepted here: checked at COMMIT
    with clean_db.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin(): build(conn)
    sqlstate, constraint = diag(error.value)
    # 3.6 (ex_teacher_real_time) or either exclusion constraint, whichever runs first at COMMIT: all answer 409 (D-06)
    assert sqlstate == EXCLUSION and constraint in ('ex_teacher_real_time', REAL_TIME, SAME_SESSION), error.value
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT count(*) FROM duty_assignments') == 0


def test_two_substitutions_of_one_teacher_in_one_session_are_refused_at_the_statement(clean_db):
    """uq_substitute_per_slot (001) is immediate and the projection of 015 feeds it: a swap must
    close every old assignment before opening the new ones (design 1.7 and 2.4)."""
    (p1, _), t = school(clean_db)
    with clean_db.connect() as conn:
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
        with pytest.raises(DBAPIError) as error: assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[1]))
        conn.rollback()
    assert diag(error.value) == ('23505', 'uq_substitute_per_slot')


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
    conn.execute(text('SET CONSTRAINTS ALL DEFERRED'))  # as usual again: each absence is recorded after it is written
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


# ------------------------------------------------------------------ Q-08: trigger 3.6

CONFLICT = ('23P01', 'ex_teacher_real_time')


def test_the_new_trigger_is_a_deferred_constraint_trigger_on_insert_only(clean_db):
    with clean_db.connect() as conn:
        definition = one(conn, "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgname = 'trg_duty_assignments_real_time'")
    assert definition == ('CREATE CONSTRAINT TRIGGER trg_duty_assignments_real_time AFTER INSERT ON public.duty_assignments '
                          'DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION duty_assignment_real_time_check()')


def test_a_new_assignment_of_an_absent_teacher_cannot_be_committed(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        absence(conn, MONDAY, p1, t[2])  # t2 is absent at 08:25-09:20
        need = absence(conn, MONDAY, p1, t[0])
    error = refused(clean_db, lambda c: assign(c, operation(c), t[2], absence_id=need), *CONFLICT)
    assert 'assignment' in str(error.orig) and 'ABSENT' in str(error.orig)


def test_a_cancelled_absence_and_a_consecutive_one_do_not_block_an_assignment(clean_db):
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn:
        cancelled = absence(conn, MONDAY, p1, t[2])
        change_absence(conn, cancelled, 'CANCEL')
        absence(conn, MONDAY, p2, t[2])  # 09:20-10:15, consecutive
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
    with clean_db.connect() as conn:
        assert one(conn, "SELECT count(*) FROM duty_assignments WHERE teacher_id = :t", t=t[2]) == 1


def test_an_assignment_that_is_released_in_the_same_transaction_is_not_checked(clean_db):
    """D-01 against an absence: the trigger re-reads the row and it no longer occupies."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        absence(conn, MONDAY, p1, t[2])
    with clean_db.begin() as conn:
        released = assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
        close(conn, released, 'RELEASED', operation(conn), end_reason='TEACHER_ABSENT')
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT status FROM duty_assignments WHERE id = :i', i=released) == 'RELEASED'


# ------------------------------------------------------------------ Q-09: the ABSENT branch

def test_an_absence_of_a_teacher_with_an_occupying_assignment_cannot_be_committed(clean_db):
    """The assignment is seen twice, by its row (014) and by the old column that projects it
    (011's query, kept: DT-03 of 029); either of them refuses the absence."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
        assert one(conn, 'SELECT count(*) FROM absences WHERE substitute_teacher_id IS NOT NULL') == 1
    error = refused(clean_db, lambda c: absence(c, MONDAY, p1, t[2]), *CONFLICT)
    assert 'ASSIGNMENT' in str(error.orig) or 'SUBSTITUTION' in str(error.orig)
    with clean_db.begin() as conn:
        absence(conn, date(2099, 9, 14), p1, t[2])  # another Monday: no conflict


def test_a_cancelled_absence_is_not_reactivated_over_an_assignment(clean_db):
    """Until 014 the interval rule refused it; since 015 no cancelled need is reactivated (D-04)."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        mine = absence(conn, MONDAY, p1, t[2])
        change_absence(conn, mine, 'CANCEL')
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
    refused(clean_db, lambda c: c.execute(text("UPDATE absences SET status = 'ACTIVE' WHERE id = :i"), {'i': mine}), RESTRICT, 'ck_need_reactivation')


def test_a_completed_assignment_occupies_and_a_released_one_does_not(clean_db):
    """Against the ABSENT branch, as for the new trigger: ASSIGNED and COMPLETED occupy."""
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn:
        year(conn, code='2025-2026', start='2025-09-01', end='2026-08-31', status='PLANNED')
        completed = assign(conn, operation(conn), t[2], absence_id=absence(conn, PAST_MONDAY, p1, t[0]))
        close(conn, completed, 'COMPLETED', operation(conn), evidence='SESSION_ENDED')
        released = assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p2, t[0]))
        close(conn, released, 'RELEASED', operation(conn), end_reason='TEACHER_ABSENT')
        absence(conn, MONDAY, p2, t[2])  # its only assignment there was released
    refused(clean_db, lambda c: absence(c, PAST_MONDAY, p1, t[2]), *CONFLICT)  # the COMPLETED one still occupies
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT count(*) FROM absences WHERE absent_teacher_id = :t', t=t[2]) == 1


# ------------------------------------------------------------------ C-05: new against LEGACY (backfill)

@pytest.fixture()
def legacy_school(pg_engine):
    """Data of the old schema migrated by the real backfill (010) and then to head: among it,
    a substitution recorded on a TUESDAY with a MONDAY session (08:25-09:20), the shape of the
    LEGACY double activities of copia.json. The backfill turns it into a LEGACY assignment."""
    from .test_history_backfill import build_school
    reset_schema(admin_engine())
    run_alembic('upgrade', '008_utc_timestamps')
    with pg_engine.begin() as conn:
        ids = build_school(conn)
        ids['tuesday'] = date(2026, 10, 6)
        ids['legacy'] = one(conn, "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,substitute_teacher_id) "
                                  "VALUES (:d,:s,:a,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x',:sub) RETURNING id",
                            d=ids['tuesday'], s=ids['slots'][0], a=ids['t'][0], sub=ids['t'][5])
    run_alembic('upgrade', 'head')  # 009-014 and the grants
    yield ids
    truncate_all()


def test_c05_a_new_assignment_overlapping_a_legacy_one_cannot_be_committed(legacy_school, pg_engine):
    ids = legacy_school
    with pg_engine.connect() as conn:
        legacy = conn.execute(text('SELECT id, mode, status, session_start::text, session_end::text FROM duty_assignments WHERE absence_id = :i'),
                              {'i': ids['legacy']}).one()
    assert legacy.mode == 'LEGACY' and legacy.status == 'COMPLETED' and (legacy.session_start, legacy.session_end) == ('08:25:00', '09:20:00')
    with pg_engine.begin() as conn:  # a real Tuesday session 09:00-09:55: overlaps the LEGACY one 09:00-09:20
        tuesday = one(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Tuesday',1,'09:00','09:55') RETURNING id")
        need = absence(conn, ids['tuesday'], tuesday, ids['t'][1])

    def build(conn):
        assign(conn, operation(conn), ids['t'][5], absence_id=need)
    error = refused(pg_engine, build, *CONFLICT)
    assert f"ASSIGNMENT {legacy.id}" in str(error.orig)  # neither the GiST (LEGACY left out) nor 009 (another session) see it
    with pg_engine.connect() as conn:
        assert one(conn, "SELECT count(*) FROM duty_assignments WHERE mode <> 'LEGACY'") == 0


@pytest.mark.parametrize('newcomer', ['assignment', 'absence'])
def test_a_live_legacy_assignment_occupies_until_a_correction_releases_it(legacy_school, pg_engine, newcomer):
    """Phase 4. t3 holds a future LEGACY substitution made by the backfill. While it lives, t3 gets
    neither another assignment nor an absence in that session; released by an ADMIN CORRECTION (the
    projection empties its old column, 3.3), both are accepted."""
    ids = legacy_school
    t3, session = ids['t'][3], ids['slots'][0]
    with pg_engine.begin() as conn:
        legacy = one(conn, "SELECT id FROM duty_assignments WHERE absence_id = :i AND mode = 'LEGACY' AND status = 'ASSIGNED'", i=ids['abs']['future_sub'])
        need = absence(conn, FUTURE, session, ids['t'][2])

    def build(conn):
        if newcomer == 'assignment': assign(conn, operation(conn), t3, absence_id=need)
        else: absence(conn, FUTURE, session, t3)

    with pg_engine.connect() as conn:
        with pytest.raises(DBAPIError) as error:
            with conn.begin(): build(conn)
    assert diag(error.value)[0] == EXCLUSION or diag(error.value) == ('23505', 'uq_substitute_per_slot'), error.value
    with pg_engine.begin() as conn:
        close(conn, legacy, 'RELEASED', operation(conn, 'CORRECTION', 'ADMIN', 'synthetic'), end_reason='CORRECTION')
        assert one(conn, 'SELECT substitute_teacher_id FROM absences WHERE id = :i', i=ids['abs']['future_sub']) is None
    with pg_engine.begin() as conn: build(conn)


def test_an_annulled_legacy_assignment_no_longer_occupies(legacy_school, pg_engine):
    """Phase 4. C-05 once the past LEGACY assignment is annulled by a correction: the new one commits."""
    ids = legacy_school
    with pg_engine.begin() as conn:
        tuesday = one(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Tuesday',1,'09:00','09:55') RETURNING id")
        need = absence(conn, ids['tuesday'], tuesday, ids['t'][1])
        conn.execute(text("UPDATE duty_assignments SET status = 'ANNULLED', annulled_operation_id = :o, annulled_reason = 'RECORD_ERROR' WHERE absence_id = :i"),
                     {'o': operation(conn, 'CORRECTION', 'ADMIN', 'synthetic'), 'i': ids['legacy']})
    with pg_engine.begin() as conn:
        assign(conn, operation(conn), ids['t'][5], absence_id=need)


# ------------------------------------------------------------------ Phase 4: order inside one transaction

@pytest.mark.parametrize('first', ['assignment', 'absence'])
def test_an_assignment_and_an_absence_in_one_transaction_are_refused_in_both_orders(clean_db, first):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn: need = absence(conn, MONDAY, p1, t[0])
    steps = [lambda c: assign(c, operation(c), t[2], absence_id=need), lambda c: absence(c, MONDAY, p1, t[2])]
    if first == 'absence': steps.reverse()
    refused(clean_db, lambda c: [step(c) for step in steps], *CONFLICT)


@pytest.mark.parametrize('obstacle', ['assignment', 'absence'])
def test_a_conflict_that_disappears_before_the_commit_is_not_a_conflict(clean_db, obstacle):
    """The new assignment is written FIRST, while the obstacle still stands, and the obstacle is
    removed afterwards in the same transaction: only the state at COMMIT counts (3.2)."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        need = absence(conn, MONDAY, p1, t[0])
        blocking = absence(conn, MONDAY, p1, t[2]) if obstacle == 'absence' else \
            assign(conn, operation(conn), t[2], post_id=post(conn, MONDAY, p1))
    with clean_db.begin() as conn:
        created = assign(conn, operation(conn), t[2], absence_id=need)
        if obstacle == 'assignment': close(conn, blocking, 'RELEASED', operation(conn), end_reason='TEACHER_ABSENT')
        else: change_absence(conn, blocking, 'CANCEL')
    with clean_db.connect() as conn:
        assert one(conn, "SELECT array_agg(id) FROM duty_assignments WHERE teacher_id = :t AND status = 'ASSIGNED'", t=t[2]) == [created]


@pytest.mark.parametrize('change', ['timeslot_id', 'date', 'absent_teacher_id'])
def test_an_absence_moved_onto_an_assignment_is_refused(clean_db, change):
    """Design 3.1, branch ABSENT: not only new absences; another session, date or absent teacher too."""
    (p1, p2), t = school(clean_db)
    other_day = date(2099, 9, 14)
    origin = {'timeslot_id': (MONDAY, p2, t[2]), 'date': (other_day, p1, t[2]), 'absent_teacher_id': (MONDAY, p1, t[3])}[change]
    target = {'timeslot_id': p1, 'date': MONDAY, 'absent_teacher_id': t[2]}[change]
    with clean_db.begin() as conn:
        assign(conn, operation(conn), t[2], absence_id=absence(conn, MONDAY, p1, t[0]))
        moved = absence(conn, *origin)
    refused(clean_db, lambda c: change_absence(c, moved, **{change: target}), *CONFLICT)


# ------------------------------------------------------------------ D-06: one 409 with one code (API)

def test_d06_the_api_answers_one_409_with_the_code_of_the_trigger(pg_client, admin_headers, pg_sessionmaker, monkeypatch):
    """T substitutes absence X. Registering T's own absence in that session with the release of
    the application disabled: the assignment still occupies, the old column projected from it
    too, the database refuses at COMMIT and nothing is kept."""
    monkeypatch.setattr('app.routers.absences.make_teacher_available_for', lambda *args: [])
    from .helpers import seed_school
    slots, teachers = seed_school(pg_sessionmaker, teachers=3)
    with pg_sessionmaker() as db:
        x = absence(db.connection(), MONDAY, slots['Monday'], teachers[0])
        assign(db.connection(), operation(db.connection()), teachers[1], absence_id=x)
        db.commit()
    response = pg_client.post('/absences', headers=admin_headers, json={'date': str(MONDAY), 'timeslot_id': slots['Monday'],
                                                                        'absent_teacher_id': teachers[1], 'class_group': 'PgG',
                                                                        'classroom': 'PgR', 'task_left': 'synthetic'})
    assert response.status_code == 409, response.text
    body = response.json()
    assert body['code'] == 'ex_teacher_real_time' and set(body) == {'detail', 'code'}
    assert 'ASSIGNMENT' not in body['detail'] and 'teacher ' not in body['detail']  # no PostgreSQL text (AUD-05)
    with pg_sessionmaker() as db:
        assert db.execute(text('SELECT count(*) FROM absences WHERE absent_teacher_id = :t'), {'t': teachers[1]}).scalar() == 0
        assert db.execute(text('SELECT substitute_teacher_id FROM absences WHERE id = :i'), {'i': x}).scalar() == teachers[1]


# ------------------------------------------------------------------ Q-16: history_check (I5)

def replica(sql, **params):
    """A write the guards would refuse, as a damaged or restored database could hold it:
    bootstrap superuser, replica mode (no triggers)."""
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        conn.execute(text(sql), params)


def integrity(engine):
    from app.history_check import run
    with engine.connect() as conn:
        failures, _ = run(conn)
    return {name: len(rows) for name, rows in failures.items()}


HOURS = 'every assignment keeps the hours of its session'
OVERLAP = 'no occupying assignment overlapping in real time (another one or an absence of its teacher) involving a non-LEGACY record'


def test_history_check_reports_assignments_whose_hours_are_not_their_session(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        first = assign(conn, operation(conn), t[1], absence_id=absence(conn, MONDAY, p1, t[0]))
    assert integrity(clean_db) == {}
    replica('UPDATE duty_assignments SET session_end = :e WHERE id = :i', e='09:30', i=first)
    assert integrity(clean_db) == {HOURS: 1}


@pytest.mark.parametrize('mode', ['AUTO', 'LEGACY'])
def test_history_check_reports_real_time_overlaps_of_assignments_not_legacy(clean_db, mode):
    """t2 holds two assignments that overlap 09:00-09:20 (Monday P1 and a Tuesday session on the
    same Monday) and is absent in P1: three pairs, refused by 014 unless every record is LEGACY."""
    legacy = mode == 'LEGACY'
    source = 'LEGACY' if legacy else 'MANUAL'
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        tuesday = one(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Tuesday',1,'09:00','09:55') RETURNING id")
        opened = operation(conn, 'LEGACY_MIGRATION', 'LEGACY') if legacy else operation(conn)
        year_id = one(conn, "SELECT id FROM academic_years WHERE code = '2099-2100'")
    new_absence = ("INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,academic_year_id,status,source) "
                   "VALUES (:d,:s,:a,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x',:y,'ACTIVE',:src)")
    replica(new_absence, d=MONDAY, s=p1, a=t[0], y=year_id, src=source)
    replica(new_absence, d=MONDAY, s=tuesday, a=t[1], y=year_id, src=source)
    known = 'NULL, NULL, NULL' if legacy else "'GUARD', 1, now()"
    replica(f"INSERT INTO duty_assignments (academic_year_id,activity_type,absence_id,session_date,timeslot_id,session_start,session_end,teacher_id,mode,"
            f"availability_type,weight,assigned_at,opened_operation_id) "
            f"SELECT a.academic_year_id,'SUBSTITUTION',a.id,a.date,a.timeslot_id,ts.start_time,ts.end_time,:t,:m,{known},:o "
            f"FROM absences a JOIN timeslots ts ON ts.id = a.timeslot_id WHERE a.date = :d", t=t[2], m=mode, o=opened, d=MONDAY)
    replica('UPDATE absences a SET substitute_teacher_id = d.teacher_id FROM duty_assignments d WHERE d.absence_id = a.id')  # as the projection
    replica(new_absence, d=MONDAY, s=p1, a=t[2], y=year_id, src=source)  # t2 absent in P1 too
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT count(*) FROM duty_assignments WHERE teacher_id = :t', t=t[2]) == 2
    found = integrity(clean_db)
    if legacy:
        assert found == {}, found  # history: kept, never failing
    else:  # assignment+assignment, P1 assignment+absence, Tuesday assignment+absence (the Monday/Tuesday absence also breaks the weekday rule)
        assert found[OVERLAP] == 3, found

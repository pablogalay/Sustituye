"""Migrations 009/010 against representative pre-history data on PostgreSQL 16.

Each test builds a database at revision 008 (the state before this phase), fills it with
raw SQL exactly as the old schema allows, runs the real Alembic CLI and inspects the
result. The fixture restores a migrated, empty schema afterwards for the other tests.
"""
import subprocess
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from .conftest import reset_schema, run_alembic

TODAY = date.today()
_SOON = TODAY + timedelta(days=14)
FUTURE = _SOON + timedelta(days=-_SOON.weekday() % 7)  # a Monday, like the seeded sessions
if not (date(2026, 9, 1) <= FUTURE <= date(2027, 8, 31)):
    pytest.skip('the backfill scenarios assume today is inside the 2026/27 academic year', allow_module_level=True)

LEGACY_PAST = date(2026, 3, 2)
AUGUST = date(2026, 8, 31)
AUGUST_EARLY = date(2026, 8, 10)
ACTIVE_PAST = date(2026, 10, 5)
CREATED = datetime(2026, 3, 1, 9, 30, tzinfo=timezone.utc)


@pytest.fixture()
def legacy_db(pg_engine):
    reset_schema(pg_engine)
    run_alembic('upgrade', '008_utc_timestamps')
    yield pg_engine
    reset_schema(pg_engine)
    run_alembic('upgrade', '010_history_backfill')


def q(conn, sql, **params):
    return conn.execute(text(sql), params)


def build_school(conn):
    """Old-schema data: 6 teachers, Monday P1/P2, availability, counters, absences and
    corridor posts in the legacy year, in August 2026, in the active year (past) and in
    the future, with and without substitute/holder."""
    ids = {}
    ids['slots'] = [q(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Monday',:p,:s,:e) RETURNING id",
                      p=p, s=s, e=e).scalar() for p, s, e in ((1, '08:25', '09:20'), (2, '09:20', '10:15'))]
    ids['t'] = [q(conn, "INSERT INTO teachers (first_name,last_name,email,active,duty_weight) VALUES ('L',:n,:m,true,:w) RETURNING id",
                  n=f'T{i}', m=f'l{i}@x.test', w=1.5 if i == 6 else 1.0).scalar() for i in range(1, 7)]
    g = q(conn, "INSERT INTO class_groups (name) VALUES ('LG') RETURNING id").scalar()
    r = q(conn, "INSERT INTO classrooms (name) VALUES ('LR') RETURNING id").scalar()
    s1, s2 = ids['slots']; t = ids['t']

    def absence(day, slot, absent, substitute, created=CREATED):
        return q(conn, 'INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,observations,substitute_teacher_id,created_at) '
                       "VALUES (:d,:s,:a,:g,:r,'tarea',NULL,:sub,:c) RETURNING id", d=day, s=slot, a=absent, g=g, r=r, sub=substitute, c=created).scalar()

    def hallway(day, slot, post, teacher, weight=1.0):
        return q(conn, 'INSERT INTO hallway_duties (date,timeslot_id,post,teacher_id,weight) VALUES (:d,:s,:p,:t,:w) RETURNING id',
                 d=day, s=slot, p=post, t=teacher, w=weight).scalar()

    ids['abs'] = {
        'legacy_sub': absence(LEGACY_PAST, s1, t[0], t[1]),
        'august_sub': absence(AUGUST, s1, t[0], t[2]),
        'august_none': absence(AUGUST_EARLY, s2, t[0], None),
        'active_past_sub': absence(ACTIVE_PAST, s1, t[0], t[1]),
        'future_sub': absence(FUTURE, s1, t[0], t[3]),
        'future_none': absence(FUTURE, s2, t[1], None),
    }
    ids['hall'] = {
        'legacy_held': hallway(LEGACY_PAST, s1, 'GROUND', t[4]),
        'legacy_empty': hallway(LEGACY_PAST, s1, 'FIRST', None),
        'active_part_time': hallway(ACTIVE_PAST, s1, 'GROUND', t[5], 1.5),
        'future_held': hallway(FUTURE, s1, 'GROUND', t[4]),
        'future_empty': hallway(FUTURE, s1, 'FIRST', None),
    }
    for teacher in t[1:]:
        for slot in (s1, s2):
            q(conn, "INSERT INTO availability (teacher_id,timeslot_id,duty_type) VALUES (:t,:s,'GUARD')", t=teacher, s=slot)
    for teacher, slot, count in ((t[1], s1, 2.0), (t[2], s1, 1.0), (t[3], s1, 1.0), (t[5], s1, 0.0), (t[1], s2, 3.5)):
        q(conn, 'INSERT INTO assignment_statistics (teacher_id,timeslot_id,assignment_count) VALUES (:t,:s,:c)', t=teacher, s=slot, c=count)
    return ids


def snapshot(conn):
    return {
        'absences': q(conn, 'SELECT id,date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,observations,substitute_teacher_id,created_at FROM absences ORDER BY id').all(),
        'hallway': q(conn, f"SELECT id,date,timeslot_id,post,teacher_id,weight FROM {'hallway_posts' if has_table(conn, 'hallway_posts') else 'hallway_duties'} ORDER BY id").all(),
        'availability': q(conn, 'SELECT id,teacher_id,timeslot_id,duty_type FROM availability ORDER BY id').all(),
        'statistics': q(conn, 'SELECT teacher_id,timeslot_id,assignment_count FROM assignment_statistics ORDER BY 1,2').all(),
    }


def has_table(conn, name):
    return q(conn, 'SELECT to_regclass(:n) IS NOT NULL', n=name).scalar()


def migrate_with(engine, populate):
    with engine.begin() as conn:
        ids = populate(conn)
    with engine.connect() as conn:
        before = snapshot(conn)
    run_alembic('upgrade', '010_history_backfill')
    return ids, before


def test_backfill_preserves_every_row_and_classifies_the_history(legacy_db):
    ids, before = migrate_with(legacy_db, build_school)
    t = ids['t']
    with legacy_db.connect() as conn:
        conn.execute(text("SET TIME ZONE 'Europe/Madrid'"))  # results must not depend on the session zone
        assert q(conn, 'SELECT version_num FROM alembic_version').scalar() == '010_history_backfill'
        assert snapshot(conn) == before  # ids, dates, created_at, holders, weights, counters untouched

        years = {r.code: r for r in q(conn, 'SELECT * FROM academic_years')}
        assert set(years) == {'LEGACY', '2026-2027'}
        legacy, active = years['LEGACY'], years['2026-2027']
        assert (legacy.starts_on, legacy.ends_on, legacy.status, legacy.is_legacy) == (LEGACY_PAST, date(2026, 8, 31), 'CLOSED', True)
        assert legacy.activated_at is None and legacy.closed_at is not None
        assert (active.name, active.starts_on, active.ends_on, active.status, active.is_legacy) == ('Curso 2026/27', date(2026, 9, 1), date(2027, 8, 31), 'ACTIVE', False)

        migration = q(conn, 'SELECT * FROM operations').one()
        assert (migration.kind, migration.actor_type, migration.actor_teacher_id) == ('LEGACY_MIGRATION', 'LEGACY', None)

        absences = {r.id: r for r in q(conn, 'SELECT id, academic_year_id, status, source, created_operation_id, updated_at, external_ref FROM absences')}
        for key, absence_id in ids['abs'].items():
            row = absences[absence_id]
            assert (row.status, row.source, row.created_operation_id, row.updated_at, row.external_ref) == ('ACTIVE', 'LEGACY', None, None, None), key
        for key in ('legacy_sub', 'august_sub', 'august_none'):
            assert absences[ids['abs'][key]].academic_year_id == legacy.id, key  # August 2026 is LEGACY
        for key in ('active_past_sub', 'future_sub', 'future_none'):
            assert absences[ids['abs'][key]].academic_year_id == active.id, key
        assert q(conn, 'SELECT created_at FROM absences WHERE id=:i', i=ids['abs']['legacy_sub']).scalar() == CREATED

        posts = {r.id: r for r in q(conn, 'SELECT id, academic_year_id, status, source, generated_at, generated_operation_id FROM hallway_posts')}
        assert all((p.status, p.source, p.generated_at, p.generated_operation_id) == ('ACTIVE', 'LEGACY', None, None) for p in posts.values())
        assert posts[ids['hall']['legacy_empty']].academic_year_id == legacy.id and posts[ids['hall']['future_held']].academic_year_id == active.id

        rows = {(r.activity_type, r.absence_id or r.hallway_post_id): r for r in q(conn, 'SELECT * FROM duty_assignments')}
        assert len(rows) == 4 + 3  # 4 substitutes + 3 corridor holders; empty posts / pending absences have none
        for key in ('august_none', 'future_none'):
            assert ('SUBSTITUTION', ids['abs'][key]) not in rows
        for key in ('legacy_empty', 'future_empty'):
            assert ('HALLWAY', ids['hall'][key]) not in rows
        for row in rows.values():
            assert row.mode == 'LEGACY' and row.availability_type is None and row.assigned_at is None and row.closed_at is None
            assert row.opened_operation_id == migration.id and row.replaces_assignment_id is None
            assert row.confirmed_operation_id is None and row.annulled_operation_id is None
        past = [rows[('SUBSTITUTION', ids['abs'][k])] for k in ('legacy_sub', 'august_sub', 'active_past_sub')] + \
               [rows[('HALLWAY', ids['hall'][k])] for k in ('legacy_held', 'active_part_time')]
        for row in past:  # completed, but nothing claims the activity was verified
            assert (row.status, row.completion_evidence, row.end_reason, row.closed_operation_id) == ('COMPLETED', 'LEGACY_RECORD', 'LEGACY_SESSION_ENDED', migration.id)
        for row in (rows[('SUBSTITUTION', ids['abs']['future_sub'])], rows[('HALLWAY', ids['hall']['future_held'])]):
            assert (row.status, row.completion_evidence, row.end_reason, row.closed_operation_id) == ('ASSIGNED', None, None, None)
        assert rows[('SUBSTITUTION', ids['abs']['legacy_sub'])].teacher_id == t[1]
        assert all(rows[('SUBSTITUTION', ids['abs'][k])].weight is None for k in ('legacy_sub', 'august_sub', 'active_past_sub', 'future_sub'))
        assert rows[('HALLWAY', ids['hall']['active_part_time'])].weight == 1.5 and rows[('HALLWAY', ids['hall']['legacy_held'])].weight == 1.0
        assert rows[('SUBSTITUTION', ids['abs']['legacy_sub'])].academic_year_id == legacy.id

        balances = q(conn, 'SELECT teacher_id, timeslot_id, amount, kind, activity_type, academic_year_id, operation_id FROM load_adjustments ORDER BY 1,2').all()
        assert [(b.teacher_id, b.timeslot_id, b.amount) for b in balances] == [tuple(s) for s in before['statistics']]
        assert {(b.kind, b.activity_type, b.academic_year_id, b.operation_id) for b in balances} == {('LEGACY_OPENING_BALANCE', 'SUBSTITUTION', active.id, migration.id)}

        availability = q(conn, 'SELECT DISTINCT academic_year_id, valid_from, valid_to FROM availability').all()
        assert availability == [(active.id, None, None)]  # start unknown, still in force


def test_counters_recomputed_from_the_history_match_the_old_ones(legacy_db):
    """The invariant later phases rely on: counter(teacher, session) = opening balances +
    weights of live assignments; corridor load = weights of live corridor assignments."""
    migrate_with(legacy_db, build_school)
    with legacy_db.connect() as conn:
        recomputed = q(conn, """
            SELECT teacher_id, timeslot_id, sum(amount) FROM (
                SELECT teacher_id, timeslot_id, amount FROM load_adjustments WHERE activity_type='SUBSTITUTION'
                UNION ALL SELECT teacher_id, timeslot_id, weight FROM duty_assignments
                          WHERE activity_type='SUBSTITUTION' AND status IN ('ASSIGNED','COMPLETED') AND weight IS NOT NULL) x
            GROUP BY 1,2 ORDER BY 1,2""").all()
        assert recomputed == q(conn, 'SELECT teacher_id, timeslot_id, assignment_count FROM assignment_statistics ORDER BY 1,2').all()
        corridor_new = q(conn, "SELECT teacher_id, sum(weight) FROM duty_assignments WHERE activity_type='HALLWAY' AND status IN ('ASSIGNED','COMPLETED') GROUP BY 1 ORDER BY 1").all()
        corridor_old = q(conn, 'SELECT teacher_id, sum(weight) FROM hallway_posts WHERE teacher_id IS NOT NULL GROUP BY 1 ORDER BY 1').all()
        assert corridor_new == corridor_old


def test_without_data_before_september_no_legacy_year_is_invented(legacy_db):
    def populate(conn):
        q(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Monday',1,'08:25','09:20')")
        q(conn, "INSERT INTO teachers (first_name,last_name,email,active) VALUES ('A','B','a@x.test',true), ('C','D','c@x.test',true)")
        q(conn, "INSERT INTO class_groups (name) VALUES ('G')"); q(conn, "INSERT INTO classrooms (name) VALUES ('R')")
        q(conn, "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left) "
                "SELECT :d, min(ts.id), min(t.id), min(g.id), min(r.id), 'x' FROM timeslots ts, teachers t, class_groups g, classrooms r", d=ACTIVE_PAST)
    migrate_with(legacy_db, populate)
    with legacy_db.connect() as conn:
        assert q(conn, 'SELECT code FROM academic_years').scalars().all() == ['2026-2027']


def test_empty_database_gets_only_the_active_year(legacy_db):
    run_alembic('upgrade', '010_history_backfill')
    with legacy_db.connect() as conn:
        assert q(conn, 'SELECT code, status FROM academic_years').all() == [('2026-2027', 'ACTIVE')]
        assert q(conn, 'SELECT count(*) FROM duty_assignments').scalar() == 0


def _expect_abort(engine, populate, message):
    with engine.begin() as conn:
        populate(conn)
    with engine.connect() as conn:
        before = snapshot(conn)
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_alembic('upgrade', '010_history_backfill')
    assert message in error.value.stderr
    with engine.connect() as conn:
        # the whole upgrade ran in one transaction: nothing was applied, nothing was lost
        assert q(conn, 'SELECT version_num FROM alembic_version').scalar() == '008_utc_timestamps'
        assert not has_table(conn, 'academic_years') and has_table(conn, 'hallway_duties')
        assert snapshot(conn) == before


def test_records_after_the_active_year_stop_the_migration(legacy_db):
    def populate(conn):
        build_school(conn)
        q(conn, "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left) "
                "SELECT '2027-09-13', min(ts.id), min(t.id), min(g.id), min(r.id), 'x' FROM timeslots ts, teachers t, class_groups g, classrooms r")
    _expect_abort(legacy_db, populate, 'after the active academic year')


def test_a_teacher_with_two_simultaneous_activities_stops_the_migration(legacy_db):
    def populate(conn):
        ids = build_school(conn)
        # the substitute of 'legacy_sub' (t[1]) also holds a corridor post in that very session
        q(conn, "INSERT INTO hallway_duties (date,timeslot_id,post,teacher_id) VALUES (:d,:s,'SECOND',:t)", d=LEGACY_PAST, s=ids['slots'][0], t=ids['t'][1])
    _expect_abort(legacy_db, populate, 'more than one activity in the same date and session')


def test_a_non_positive_corridor_weight_stops_the_migration(legacy_db):
    def populate(conn):
        ids = build_school(conn)
        q(conn, 'UPDATE hallway_duties SET weight=0 WHERE id=:i', i=ids['hall']['legacy_held'])
    _expect_abort(legacy_db, populate, 'non-positive weight')


def test_downgrade_restores_the_previous_schema_with_the_same_data(legacy_db):
    _, before = migrate_with(legacy_db, build_school)
    run_alembic('downgrade', '008_utc_timestamps')
    with legacy_db.connect() as conn:
        assert q(conn, 'SELECT version_num FROM alembic_version').scalar() == '008_utc_timestamps'
        assert not has_table(conn, 'academic_years') and not has_table(conn, 'duty_assignments') and has_table(conn, 'hallway_duties')
        assert snapshot(conn) == before
        columns = {r[0] for r in q(conn, "SELECT column_name FROM information_schema.columns WHERE table_name='absences'")}
        assert columns == {'id', 'date', 'timeslot_id', 'absent_teacher_id', 'class_group_id', 'classroom_id', 'task_left', 'observations', 'substitute_teacher_id', 'created_at'}
        assert q(conn, "SELECT confdeltype FROM pg_constraint WHERE conrelid='hallway_duties'::regclass AND contype='f' AND conname LIKE '%timeslot%'").scalar() == 'c'
    run_alembic('upgrade', '010_history_backfill')  # and it can be applied again
    with legacy_db.connect() as conn:
        assert snapshot(conn) == before
        assert q(conn, 'SELECT count(*) FROM duty_assignments').scalar() == 7


def test_downgrade_refuses_when_history_was_written_after_the_backfill(legacy_db):
    migrate_with(legacy_db, build_school)
    with legacy_db.begin() as conn:
        q(conn, "INSERT INTO operations (kind, actor_type) VALUES ('ABSENCE_CREATE', 'ADMIN')")
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_alembic('downgrade', '008_utc_timestamps')
    assert 'Refusing to downgrade' in error.value.stderr
    with legacy_db.connect() as conn:
        assert q(conn, 'SELECT version_num FROM alembic_version').scalar() == '010_history_backfill'


def test_legacy_rows_are_protected_once_migrated(legacy_db):
    ids, _ = migrate_with(legacy_db, build_school)
    from sqlalchemy.exc import IntegrityError
    for sql in ('DELETE FROM absences WHERE id=:i', 'UPDATE absences SET date=date+1 WHERE id=:i'):
        with legacy_db.connect() as conn, pytest.raises(IntegrityError):
            with conn.begin(): q(conn, sql, i=ids['abs']['legacy_sub'])
    with legacy_db.connect() as conn, pytest.raises(IntegrityError, match='LEGACY assignments'):
        with conn.begin():
            q(conn, "INSERT INTO duty_assignments (academic_year_id,activity_type,absence_id,session_date,timeslot_id,teacher_id,mode,opened_operation_id) "
                    "SELECT academic_year_id,'SUBSTITUTION',id,date,timeslot_id,:t,'LEGACY',(SELECT id FROM operations) FROM absences WHERE id=:i",
              t=ids['t'][4], i=ids['abs']['august_none'])
    with legacy_db.connect() as conn, pytest.raises(IntegrityError, match='not allowed|immutable|requires'):
        with conn.begin():
            q(conn, "UPDATE duty_assignments SET status='ANNULLED' WHERE absence_id=:i", i=ids['abs']['legacy_sub'])

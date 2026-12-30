"""Projection of the old columns by migration 015 (design 1.7, D-28) and the service
``commitments`` on a real PostgreSQL 16 (2.2, 2.3, 7.2). Synthetic data only."""
import subprocess
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.models import Absence, DutyAssignment, HallwayDuty
from app.services.locking import lock_loads
from app.services import commitments
from app.services.operations import SYSTEM, Actor, Recorder
from .conftest import admin_engine, run_alembic
from .history_helpers import absence, assign, close, one, operation, post
from .test_history_backfill import FUTURE
from .test_intervals_pg import MONDAY, PAST_MONDAY, legacy_school, school  # noqa: F401  (fixture)

DIVERGENT = """
SELECT 'absences', a.id FROM absences a WHERE a.substitute_teacher_id IS DISTINCT FROM
    (SELECT d.teacher_id FROM duty_assignments d WHERE d.absence_id = a.id AND d.status IN ('ASSIGNED','COMPLETED'))
UNION ALL SELECT 'hallway_posts', h.id FROM hallway_posts h WHERE h.teacher_id IS DISTINCT FROM
    (SELECT d.teacher_id FROM duty_assignments d WHERE d.hallway_post_id = h.id AND d.status IN ('ASSIGNED','COMPLETED'))
UNION ALL SELECT 'weight', h.id FROM hallway_posts h JOIN duty_assignments d ON d.hallway_post_id = h.id AND d.status IN ('ASSIGNED','COMPLETED')
    WHERE d.weight IS NOT NULL AND h.weight IS DISTINCT FROM d.weight"""


def divergent(conn): return conn.execute(text(DIVERGENT)).all()


def substitute(conn, need): return one(conn, 'SELECT substitute_teacher_id FROM absences WHERE id = :i', i=need)


def corridor(conn, row): return tuple(conn.execute(text('SELECT teacher_id, weight FROM hallway_posts WHERE id = :i'), {'i': row}).one())


# ------------------------------------------------------------------ 1.7: every event of the table

@pytest.mark.parametrize('status', ['RELEASED', 'CANCELLED', 'ANNULLED'])
def test_opening_projects_the_teacher_and_closing_empties_the_column(clean_db, status):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        need, row = absence(conn, MONDAY, p1, t[0]), post(conn, MONDAY, p1)
        held = assign(conn, operation(conn), t[1], absence_id=need)
        guard = assign(conn, operation(conn), t[2], post_id=row, weight=1.5)
        assert substitute(conn, need) == t[1] and corridor(conn, row) == (t[2], 1.5)
    with clean_db.begin() as conn:
        op = operation(conn, 'CORRECTION', 'ADMIN', 'synthetic')
        extra = ', annulled_operation_id = :o, annulled_reason = \'NOT_PERFORMED\'' if status == 'ANNULLED' else ''
        for row_id in (held, guard):
            conn.execute(text(f"UPDATE duty_assignments SET status = :s, closed_operation_id = :o, end_reason = 'CORRECTION'{extra} WHERE id = :i"),
                         {'s': status, 'o': op, 'i': row_id})
        assert substitute(conn, need) is None and corridor(conn, row)[0] is None


def test_completing_and_confirming_keep_the_teacher_and_annulling_afterwards_empties_it(clean_db):
    (p1, _), t = school(clean_db, past=True)
    with clean_db.begin() as conn:
        need = absence(conn, PAST_MONDAY, p1, t[0])
        held = assign(conn, operation(conn), t[1], absence_id=need)
        close(conn, held, 'COMPLETED', operation(conn, 'SESSION_CLOSE', 'SCHEDULER'), evidence='SESSION_ENDED')
        assert substitute(conn, need) == t[1]
        conn.execute(text("UPDATE duty_assignments SET completion_evidence = 'ADMIN_CONFIRMED', confirmed_operation_id = :o WHERE id = :i"),
                     {'o': operation(conn, 'COMPLETION_CONFIRM', 'ADMIN'), 'i': held})
        assert substitute(conn, need) == t[1]
        conn.execute(text("UPDATE duty_assignments SET status = 'ANNULLED', annulled_operation_id = :o, annulled_reason = 'NOT_PERFORMED' WHERE id = :i"),
                     {'o': operation(conn, 'CORRECTION', 'ADMIN', 'synthetic'), 'i': held})
        assert substitute(conn, need) is None


def test_the_projection_converges_after_a_correction(clean_db):
    """What a correction (Phase 1C.3) will do: annul who did not come and record who did, in one
    transaction. Twice, back to the first teacher."""
    (p1, _), t = school(clean_db, past=True)
    with clean_db.begin() as conn:
        need, row = absence(conn, PAST_MONDAY, p1, t[0]), post(conn, PAST_MONDAY, p1)
        held = {'absence_id': assign(conn, operation(conn), t[1], absence_id=need), 'post_id': assign(conn, operation(conn), t[2], post_id=row, weight=1.5)}
        for assignment in held.values(): close(conn, assignment, 'COMPLETED', operation(conn, 'SESSION_CLOSE', 'SCHEDULER'), evidence='SESSION_ENDED')
    needs = {'absence_id': need, 'post_id': row}
    for who, guard, weight in ((t[2], t[3], 0.5), (t[1], t[2], 2.0)):
        with clean_db.begin() as conn:
            op = operation(conn, 'CORRECTION', 'ADMIN', 'synthetic')
            for old in held.values():
                conn.execute(text("UPDATE duty_assignments SET status = 'ANNULLED', annulled_operation_id = :o, annulled_reason = 'WRONG_TEACHER' WHERE id = :i"), {'o': op, 'i': old})
            assert substitute(conn, need) is None and corridor(conn, row)[0] is None
            held = {column: assign(conn, op, teacher, mode='MANUAL', weight=load, replaces=held[column], **{column: needs[column]})
                    for column, teacher, load in (('absence_id', who, 1.0), ('post_id', guard, weight))}
            for assignment in held.values(): close(conn, assignment, 'COMPLETED', op, evidence='SESSION_ENDED')
        with clean_db.connect() as conn:
            assert divergent(conn) == [] and substitute(conn, need) == who and corridor(conn, row) == (guard, weight)


def test_h06_the_checks_see_a_weight_that_is_not_the_one_of_the_assignment(clean_db):
    """Written as no role can: without triggers, by the bootstrap superuser."""
    from app.history_check import run
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        row = post(conn, MONDAY, p1)
        assign(conn, operation(conn), t[1], post_id=row, weight=1.5)
    named = 'the weight of every corridor post is the one of its live assignment (projection)'
    with clean_db.connect() as conn: assert named not in run(conn)[0] and divergent(conn) == []
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        conn.execute(text('UPDATE hallway_posts SET weight = 2 WHERE id = :i'), {'i': row})
    with clean_db.connect() as conn:
        assert [tuple(r) for r in run(conn)[0][named]] == [(row, 2.0, 1.5)] and divergent(conn) == [('weight', row)]


def test_the_projection_never_writes_the_columns_that_define_a_need(clean_db):
    (p1, _), t = school(clean_db)
    defining = 'SELECT date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, observations, status, source FROM absences WHERE id = :i'
    with clean_db.begin() as conn:
        need = absence(conn, MONDAY, p1, t[0], source='MANUAL')
        before = conn.execute(text(defining), {'i': need}).one()
        close(conn, assign(conn, operation(conn), t[1], absence_id=need), 'RELEASED', operation(conn), end_reason='REASSIGNED')
        assert conn.execute(text(defining), {'i': need}).one() == before


def test_the_projection_runs_as_the_owner_and_nobody_can_call_it(clean_db, app_engine):
    """D-28: SECURITY DEFINER with a fixed search_path; the triggers run it, no role does."""
    with clean_db.connect() as conn:
        row = conn.execute(text("SELECT prosecdef, proconfig, pg_get_userbyid(proowner), prorettype::regtype::text FROM pg_proc WHERE proname = 'project_assignment'")).one()
        assert tuple(row) == (True, ['search_path=pg_catalog, public'], 'sustituye_migrator', 'trigger')
        assert conn.execute(text("SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosecdef ORDER BY 1")).scalars().all() == ['project_assignment']
        for role in ('public', 'sustituye_app', 'sustituye_diag', 'sustituye_backup'):
            assert one(conn, "SELECT has_function_privilege(:r, 'project_assignment()', 'EXECUTE')", r=role) is False, role
    with app_engine.connect() as conn:
        with pytest.raises(DBAPIError) as error: conn.execute(text('SELECT project_assignment()'))
    assert error.value.orig.sqlstate in ('42501', '0A000')


def test_dt03_the_old_column_is_always_the_live_assignment(clean_db):
    """The query of 011 kept in the ABSENT branch and the one over duty_assignments agree."""
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn:
        needs = [absence(conn, MONDAY, s, t[0]) for s in (p1, p2)]
        first = assign(conn, operation(conn), t[1], absence_id=needs[0])
        assign(conn, operation(conn), t[1], post_id=post(conn, MONDAY, p2))
        close(conn, first, 'RELEASED', operation(conn), end_reason='REASSIGNED')
        assign(conn, operation(conn), t[2], absence_id=needs[0], replaces=first, mode='CASCADE')
        assert divergent(conn) == [] and substitute(conn, needs[0]) == t[2] and substitute(conn, needs[1]) is None


def test_the_backfilled_history_already_agrees_and_015_refuses_a_database_that_does_not(legacy_school, pg_engine):  # noqa: F811
    with pg_engine.connect() as conn: assert divergent(conn) == [] and one(conn, 'SELECT count(*) FROM duty_assignments') > 0
    run_alembic('downgrade', '014_assignment_intervals')
    with pg_engine.begin() as conn:  # what the 1B code did: the old column, without an assignment
        drift = absence(conn, FUTURE + timedelta(days=7), legacy_school['slots'][0], legacy_school['t'][0])
        conn.execute(text('UPDATE absences SET substitute_teacher_id = :t WHERE id = :i'), {'t': legacy_school['t'][4], 'i': drift})
    with pytest.raises(subprocess.CalledProcessError) as error: run_alembic('upgrade', 'head')
    assert '015_projection_and_ledgers refused' in error.value.stderr and f'absences {drift}' in error.value.stderr, error.value.stderr
    with pg_engine.begin() as conn:
        assert one(conn, 'SELECT version_num FROM alembic_version') == '014_assignment_intervals'
        conn.execute(text('UPDATE absences SET substitute_teacher_id = NULL WHERE id = :i'), {'i': drift})
        unknown = absence(conn, FUTURE + timedelta(days=14), legacy_school['slots'][0], legacy_school['t'][0], source=None)
    with pytest.raises(subprocess.CalledProcessError) as error: run_alembic('upgrade', 'head')
    assert '1 need(s) without source' in error.value.stderr and f'absences {unknown}' in error.value.stderr, error.value.stderr
    with pg_engine.begin() as conn: conn.execute(text("UPDATE absences SET source = 'MANUAL' WHERE id = :i"), {'i': unknown})
    run_alembic('upgrade', 'head')


# ------------------------------------------------------------------ the service on PostgreSQL

def prepare(clean_db, factory):
    (p1, p2), t = school(clean_db, teachers=5)
    with clean_db.begin() as conn: ids = [absence(conn, MONDAY, p1, t[0]), absence(conn, MONDAY, p2, t[0]), post(conn, MONDAY, p1)]
    db = factory()
    lock_loads(db, [(MONDAY, p1), (MONDAY, p2)], *t)
    return db, (p1, p2), t, [db.get(Absence, ids[0]), db.get(Absence, ids[1]), db.get(HallwayDuty, ids[2])]


def cover(db, need, teacher, recorder=None, **more):
    return commitments.open_assignment(db, recorder or Recorder(db, 'AUTO_ASSIGN', SYSTEM), need, teacher,
                                       **{'mode': 'AUTO', 'availability_type': 'GUARD', 'weight': 1.0, **more})


def test_the_service_sees_what_the_trigger_projected(clean_db, pg_sessionmaker):
    db, (p1, _), t, (first, second, corridor_post) = prepare(clean_db, pg_sessionmaker)
    with db:
        held, guard = cover(db, first, t[1]), cover(db, corridor_post, t[2], weight=2.0)
        assert first.substitute_teacher_id == t[1] and (corridor_post.teacher_id, corridor_post.weight) == (t[2], 2.0)
        recorder = Recorder(db, 'ABSENCE_CREATE', Actor('ADMIN'))
        assert commitments.make_teacher_available_for(db, recorder, t[2], MONDAY, p1, 'TEACHER_ABSENT') == [guard]
        assert corridor_post.teacher_id is None and first.substitute_teacher_id == t[1]
        again = cover(db, corridor_post, t[3], recorder, mode='CASCADE', replaces=guard)
        db.commit()
        assert again.replaces_assignment_id == guard.id and corridor_post.teacher_id == t[3]
    with clean_db.connect() as conn: assert divergent(conn) == []


def test_the_service_cancels_a_need_with_its_assignment(clean_db, pg_sessionmaker):
    db, (p1, _), t, (first, _, _) = prepare(clean_db, pg_sessionmaker)
    with db:
        held = cover(db, first, t[1]); db.commit()
        lock_loads(db, [(MONDAY, p1)])  # the locks ended with the first transaction
        recorder = Recorder(db, 'ABSENCE_CANCEL', Actor('ADMIN'))
        assert commitments.cancel_need(db, recorder, first) is held
        db.commit()
    with clean_db.connect() as conn:
        row = conn.execute(text('SELECT status, end_reason, closed_operation_id FROM duty_assignments')).one()
        assert tuple(row) == ('CANCELLED', 'NEED_CANCELLED', recorder.id) and substitute(conn, first.id) is None and divergent(conn) == []


def test_a_legacy_assignment_blocks_the_service_without_writing(legacy_school, pg_engine, pg_sessionmaker):  # noqa: F811
    """7.6: t3 holds a future LEGACY substitution of the backfill."""
    ids = legacy_school
    with pg_engine.connect() as conn: before = conn.execute(text('SELECT * FROM duty_assignments ORDER BY id')).all()
    with pg_sessionmaker() as db:
        need = db.get(Absence, ids['abs']['future_sub'])
        with pytest.raises(commitments.CommitmentRequiresAdmin) as error:
            commitments.make_teacher_available_for(db, Recorder(db, 'ABSENCE_CREATE', Actor('ADMIN')), need.substitute_teacher_id, need.date, need.timeslot_id, 'TEACHER_ABSENT')
        assert error.value.ids['assignment_ids'] == [commitments.assignment_of(db, need).id]
        with pytest.raises(commitments.CommitmentRequiresAdmin): commitments.cancel_need(db, Recorder(db, 'ABSENCE_CANCEL', Actor('ADMIN')), need)
        db.commit()
    with pg_engine.connect() as conn:
        assert conn.execute(text('SELECT * FROM duty_assignments ORDER BY id')).all() == before
        assert one(conn, "SELECT count(*) FROM operations WHERE kind <> 'LEGACY_MIGRATION'") == 0


def test_a_failure_halfway_leaves_nothing(clean_db, pg_sessionmaker):
    """A-01/A-02 at the service: the refusal comes at COMMIT, after closing and opening rows."""
    db, (p1, _), t, (first, _, corridor_post) = prepare(clean_db, pg_sessionmaker)
    with db: cover(db, first, t[1]); db.commit()
    with clean_db.connect() as conn: before = one(conn, 'SELECT count(*) FROM operations')
    with pg_sessionmaker() as db:
        lock_loads(db, [(MONDAY, p1)], *t)
        recorder = Recorder(db, 'ABSENCE_CREATE', Actor('ADMIN'))
        need = db.get(Absence, first.id)
        [held] = commitments.make_teacher_available_for(db, recorder, t[1], MONDAY, p1, 'REASSIGNED')
        cover(db, need, t[2], recorder, mode='CASCADE', replaces=held)
        cover(db, db.get(HallwayDuty, corridor_post.id), t[0], recorder)  # t[0] is the absent teacher of that session
        with pytest.raises(DBAPIError) as error: db.commit()
        assert error.value.orig.diag.constraint_name == 'ex_teacher_real_time'
    with clean_db.connect() as conn:
        assert [tuple(r) for r in conn.execute(text('SELECT teacher_id, status FROM duty_assignments'))] == [(t[1], 'ASSIGNED')]
        assert substitute(conn, first.id) == t[1] and one(conn, 'SELECT count(*) FROM operations') == before and divergent(conn) == []


# ------------------------------------------------------------------ history_check (J6)
def integrity(engine):
    from app.history_check import run
    with engine.connect() as conn: return run(conn)


@pytest.mark.parametrize('damage, check', [
    ('UPDATE absences SET substitute_teacher_id = NULL WHERE substitute_teacher_id IS NOT NULL', 'the old column of every need'),
    ('UPDATE absences SET source = NULL', 'every need has a source'),
    ("INSERT INTO operations (kind, actor_type) VALUES ('ABSENCE_UPDATE', 'SYSTEM')", 'every operation has an effect'),
])
def test_history_check_finds_each_damage_of_1c2(clean_db, pg_sessionmaker, damage, check):
    from .conftest import admin_engine
    from .helpers import seed_school
    slots, teachers = seed_school(pg_sessionmaker)
    with clean_db.begin() as conn:
        assign(conn, operation(conn), teachers[1], absence_id=absence(conn, MONDAY, slots['Monday'], teachers[0]))
        conn.execute(text("INSERT INTO operations (kind, actor_type) VALUES ('BACKUP_EXPORT', 'SYSTEM')"))  # the declared exception
    failures, drift = integrity(clean_db)
    assert failures == {} and drift == {}
    with admin_engine().begin() as conn:  # no trigger: only the bootstrap superuser, in the test database
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        if 'SET source' in damage: conn.execute(text('ALTER TABLE absences DROP CONSTRAINT IF EXISTS ck_absences_source_present'))
        conn.execute(text(damage))
        failures, _ = __import__('app.history_check', fromlist=['run']).run(conn)
        conn.rollback()
    assert [name for name in failures if name.startswith(check)] and len(failures) == 1, failures

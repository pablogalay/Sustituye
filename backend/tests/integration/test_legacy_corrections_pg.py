"""Corrections of LEGACY assignments and confirmations (Phase 1C.5, design 2.2, 7.2, 7.5, D-06 and
D-07) on a real PostgreSQL 16, through the API as sustituye_app. Synthetic data only."""
import pytest
from sqlalchemy import text

from app import jobs
from app.history_check import run as history_check
from .conftest import admin_engine
from .history_helpers import one, operation, post
from .test_guard_hardening_pg import place
from .test_intervals_pg import refused


def row_of(engine, assignment):
    with engine.connect() as conn:
        return conn.execute(text('SELECT status, mode, end_reason, completion_evidence, annulled_reason, teacher_id FROM duty_assignments WHERE id = :i'), {'i': assignment}).one()


def ledger(engine):
    with engine.connect() as conn:
        return conn.execute(text('SELECT l.teacher_id, l.amount, l.kind, o.kind, o.actor_type, o.reason FROM load_adjustments l JOIN operations o ON o.id = l.operation_id ORDER BY l.id')).all()


def consistent(engine):
    with engine.connect() as conn: assert history_check(conn)[0] == {}


@pytest.fixture()
def call(pg_client, admin_headers):
    return lambda action, row, **body: pg_client.post(f'/assignments/{row.id}/{action}', headers=admin_headers, json=body)


def test_a_legacy_assignment_to_come_is_released_by_a_correction_with_reason(clean_db, call):
    row = place(clean_db, +1, 'LEGACY')
    assert call('release', row).status_code == 422
    assert call('annul', row, annulled_reason='RECORD_ERROR', reason='x').json()['code'] == 'session_not_ended'
    assert call('confirm', row).json()['code'] == 'session_not_ended'
    assert call('release', row, reason='Ya no hace falta').status_code == 204
    done = row_of(clean_db, row.id)
    assert done[:3] == ('RELEASED', 'LEGACY', 'CORRECTION')
    with clean_db.connect() as conn:
        assert conn.execute(text('SELECT status, substitute_teacher_id FROM absences')).one() == ('ACTIVE', None)
        written = one(conn, 'SELECT count(*) FROM operations')
    assert ledger(clean_db) == []  # D-06: the load does not change by itself
    assert call('release', row, reason='otra vez').status_code == 204
    with clean_db.connect() as conn: assert one(conn, 'SELECT count(*) FROM operations') == written
    consistent(clean_db)


@pytest.mark.parametrize('direction, action, extra', [(+1, 'release', {}), (-1, 'annul', {'annulled_reason': 'NOT_PERFORMED'})])
def test_d06_the_adjustment_goes_in_the_same_operation(clean_db, call, direction, action, extra):
    row = place(clean_db, direction, 'LEGACY')
    assert call(action, row, reason='x', load_adjustment=0, **extra).status_code == 422
    assert call(action, row, reason='No la hizo', load_adjustment=-1, **extra).status_code == 204
    teacher = row_of(clean_db, row.id).teacher_id
    assert ledger(clean_db) == [(teacher, -1.0, 'MANUAL', 'CORRECTION', 'ADMIN', 'No la hizo')]
    with clean_db.connect() as conn:
        assert one(conn, "SELECT load FROM v_teacher_load WHERE teacher_id = :t AND activity_type = 'SUBSTITUTION'", t=teacher) == -1
        assert one(conn, "SELECT count(*) FROM operations WHERE kind = 'CORRECTION'") == 1
    consistent(clean_db)


def test_only_a_legacy_substitution_takes_an_adjustment(clean_db, call):
    row = place(clean_db, -1)
    answer = call('annul', row, annulled_reason='NOT_PERFORMED', reason='x', load_adjustment=-1)
    assert (answer.status_code, answer.json()['code']) == (422, 'adjustment_not_applicable')
    assert row_of(clean_db, row.id).status == 'ASSIGNED' and ledger(clean_db) == []


def test_a_new_assignment_is_not_released_here(clean_db, call):
    row = place(clean_db, +1)
    assert call('release', row, reason='x').json()['code'] == 'assignment_not_legacy'
    ended = place_again(clean_db)
    assert call('release', ended, reason='x').json()['code'] == 'session_ended'


def place_again(engine):
    from .conftest import truncate_all
    truncate_all()
    return place(engine, -1, 'LEGACY')


@pytest.mark.parametrize('mode', ['AUTO', 'LEGACY'])
@pytest.mark.parametrize('closed', [False, True])
def test_a_completion_is_confirmed_once_and_changes_no_load(clean_db, call, app_engine, mode, closed):
    row = place(clean_db, -1, mode)
    load = 'SELECT sum(load) FROM v_teacher_load'
    if closed:
        with clean_db.connect() as conn: day = one(conn, 'SELECT session_date FROM duty_assignments')
        assert jobs.run(app_engine, 'SESSION_CLOSE', run_date=day)[1]['completed'] == 1
    with clean_db.connect() as conn: before, written = one(conn, load), one(conn, 'SELECT count(*) FROM operations')
    first = call('confirm', row)
    assert (first.status_code, first.json()['completion_evidence'], first.json()['resolution']) == (200, 'ADMIN_CONFIRMED', 'ANNUL'), first.text
    assert row_of(clean_db, row.id)[:4] == ('COMPLETED', mode, 'SESSION_ENDED', 'ADMIN_CONFIRMED')
    assert call('confirm', row).json() == first.json()
    with clean_db.connect() as conn:
        assert one(conn, load) == before and one(conn, 'SELECT count(*) FROM operations') == written + 1
        assert one(conn, "SELECT count(*) FROM operations WHERE kind = 'COMPLETION_CONFIRM' AND actor_type = 'ADMIN'") == 1
    assert call('annul', row, annulled_reason='NOT_PERFORMED', reason='x').status_code == 204  # confirming does not freeze it
    assert call('confirm', row).json()['code'] == 'assignment_not_live'
    consistent(clean_db)


def test_two_legacy_posts_whose_holders_are_absent_are_released_one_by_one(clean_db, call):
    """Restaffing after the first one finds the second still in the way: it must not undo it."""
    row = place(clean_db, +1)
    with clean_db.begin() as conn:
        day, slot, absent = conn.execute(text('SELECT date, timeslot_id, absent_teacher_id FROM absences')).one()
        busy = one(conn, 'SELECT teacher_id FROM duty_assignments')
        opened, needs = operation(conn, 'LEGACY_MIGRATION', 'LEGACY'), [post(conn, day, slot, name) for name in ('GROUND', 'FIRST')]
    with admin_engine().begin() as conn:  # LEGACY rows only come from the migration
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        held = [one(conn, "INSERT INTO duty_assignments (academic_year_id,activity_type,hallway_post_id,session_date,timeslot_id,teacher_id,mode,weight,opened_operation_id,session_start,session_end) "
                          "SELECT h.academic_year_id,'HALLWAY',h.id,h.date,h.timeslot_id,:t,'LEGACY',1,:o,s.start_time,s.end_time FROM hallway_posts h JOIN timeslots s ON s.id = h.timeslot_id "
                          'WHERE h.id = :n RETURNING id', t=t, o=opened, n=need) for need, t in zip(needs, (absent, busy))]
    for assignment in held:
        row.id = assignment
        assert call('release', row, reason='x').status_code == 204
    assert [row_of(clean_db, i).status for i in held] == ['RELEASED', 'RELEASED']


def test_v04_a_released_corridor_is_not_given_back_to_the_same_teacher(clean_db, call):
    """The only one on duty in that session: freed to be deactivated (D-25)."""
    row = place(clean_db, +1, 'LEGACY')
    with clean_db.begin() as conn:
        day, slot = conn.execute(text('SELECT date, timeslot_id FROM absences')).one()
        (teacher, opened), need = conn.execute(text('SELECT teacher_id, opened_operation_id FROM duty_assignments')).one(), post(conn, day, slot)
        conn.execute(text("INSERT INTO availability (teacher_id, timeslot_id, duty_type) VALUES (:t, :s, 'GUARD')"), {'t': teacher, 's': slot})
    with admin_engine().begin() as conn:  # LEGACY rows only come from the migration
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        conn.execute(text('DELETE FROM duty_assignments'))
        row.id = one(conn, "INSERT INTO duty_assignments (academic_year_id,activity_type,hallway_post_id,session_date,timeslot_id,teacher_id,mode,weight,opened_operation_id,session_start,session_end) "
                           "SELECT h.academic_year_id,'HALLWAY',h.id,h.date,h.timeslot_id,:t,'LEGACY',1,:o,s.start_time,s.end_time FROM hallway_posts h JOIN timeslots s ON s.id = h.timeslot_id "
                           'WHERE h.id = :n RETURNING id', t=teacher, o=opened, n=need)
    assert call('release', row, reason='Baja').status_code == 204
    with clean_db.connect() as conn: assert conn.execute(text('SELECT id, status FROM duty_assignments')).all() == [(row.id, 'RELEASED')]


# ------------------------------------------------------------------ G-01 and G-03: also from SQL

def test_g03_a_manual_adjustment_needs_an_administrator_and_a_reason(clean_db, app_engine):
    row = place(clean_db, -1, 'LEGACY')
    insert = ("INSERT INTO load_adjustments (academic_year_id, teacher_id, activity_type, timeslot_id, amount, kind, operation_id) "
              "SELECT academic_year_id, teacher_id, 'SUBSTITUTION', timeslot_id, -1, 'MANUAL', :o FROM duty_assignments WHERE id = :i")
    for actor, reason in (('SCHEDULER', 'x'), ('ADMIN', None), ('ADMIN', ' ')):
        refused(app_engine, lambda c: c.execute(text(insert), {'o': operation(c, 'LOAD_ADJUSTMENT', actor, reason), 'i': row.id}), '23514', 'ck_load_adjustments_operation')
    with app_engine.begin() as conn: conn.execute(text(insert), {'o': operation(conn, 'LOAD_ADJUSTMENT', 'ADMIN', 'x'), 'i': row.id})


def test_the_corrections_are_only_for_administrators(clean_db, pg_client, teacher_headers):
    row = place(clean_db, -1, 'LEGACY')
    for method, path in (('POST', f'/assignments/{row.id}/release'), ('POST', f'/assignments/{row.id}/confirm'), ('GET', f'/assignments?ids={row.id}')):
        assert pg_client.request(method, path, json={'reason': 'x'}).status_code == 401
        assert pg_client.request(method, path, json={'reason': 'x'}, headers=teacher_headers).status_code == 403


def test_the_details_say_which_correction_each_one_admits(clean_db, pg_client, admin_headers):
    seen = {}
    for direction in (-1, +1):
        for mode in ('AUTO', 'LEGACY'):
            from .conftest import truncate_all
            truncate_all()
            row = place(clean_db, direction, mode)
            (body,) = pg_client.get(f'/assignments?ids={row.id}', headers=admin_headers).json()
            assert pg_client.get(f"/assignments?absence_id={body['absence_id']}", headers=admin_headers).json() == [body]
            seen[direction, mode] = (body['ended'], body['resolution'], body['adjustable'])
    assert seen == {(-1, 'AUTO'): (True, 'ANNUL', False), (-1, 'LEGACY'): (True, 'ANNUL', True), (1, 'AUTO'): (False, None, False), (1, 'LEGACY'): (False, 'RELEASE', True)}
    assert pg_client.get('/assignments', headers=admin_headers).status_code == 422

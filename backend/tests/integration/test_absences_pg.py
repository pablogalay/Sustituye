"""Absences on a real PostgreSQL 16 (Phase 1C.3): the cascades of design 13.4 (K-01 to K-03) and
who may cancel what (D-05, D-12), through the API as sustituye_app. Synthetic data only."""
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.auth import hash_password
from .helpers import seed_school
from .history_helpers import absence, assign, close, one, operation
from .test_history_backfill import ACTIVE_PAST, FUTURE
from .test_history_compat import history_state, migrated  # noqa: F401  (fixture)
from .test_intervals_pg import MONDAY
from .test_writes_concurrency_pg import at_once, consistent


def payload(day, slot, absent, **extra):
    return {'date': str(day), 'timeslot_id': slot, 'absent_teacher_id': absent, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x', **extra}


def lived(engine, need):
    """Assignments of an absence: (teacher, status, mode, end_reason, id, replaces)."""
    with engine.connect() as conn:
        return conn.execute(text('SELECT teacher_id, status, mode, end_reason, id, replaces_assignment_id FROM duty_assignments WHERE absence_id = :i ORDER BY id'), {'i': need}).all()


def test_k01_the_absence_of_a_substitute_moves_their_duty_and_restaffs_the_corridors(pg_client, admin_headers, clean_db, pg_sessionmaker):
    slots, t = seed_school(pg_sessionmaker, teachers=8)
    first = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[0])).json()
    second = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], first['substitute_teacher_id']))
    assert second.status_code == 201, second.text
    released, refilled = lived(clean_db, first['id'])
    assert tuple(released)[:4] == (first['substitute_teacher_id'], 'RELEASED', 'AUTO', 'TEACHER_ABSENT')
    assert (refilled.status, refilled.mode, refilled.replaces_assignment_id) == ('ASSIGNED', 'CASCADE', released.id)
    with clean_db.connect() as conn:
        busy = {refilled.teacher_id, second.json()['substitute_teacher_id'], t[0], first['substitute_teacher_id']}
        corridors = set(conn.execute(text('SELECT teacher_id FROM hallway_posts')).scalars())
        assert len(busy) == 4 and len(corridors) == 3 and None not in corridors and not corridors & busy
        assert one(conn, "SELECT count(*) FROM operations") == 2  # one per request, cascade included
    consistent(clean_db)


@pytest.mark.parametrize('holder', [3, 4], ids=['substitution', 'corridor'])
def test_k02_a_cascade_that_reaches_a_legacy_assignment_is_refused(migrated, holder):  # noqa: F811
    client, headers, ids, engine = migrated
    before = history_state(engine)
    refused = client.post('/absences', headers=headers, json=payload(FUTURE, ids['slots'][0], ids['t'][holder]))
    assert (refused.status_code, refused.json()['code']) == (409, 'COMMITMENT_REQUIRES_ADMIN') and refused.json()['assignment_ids']
    assert history_state(engine) == before


def test_k03_an_absence_of_an_ended_session_is_recorded_alone_or_refused(migrated):  # noqa: F811
    """D-19 (a). The teacher of a COMPLETED assignment then: refused, for an administrator to review."""
    client, headers, ids, engine = migrated
    before = history_state(engine)
    refused = client.post('/absences', headers=headers, json=payload(ACTIVE_PAST, ids['slots'][0], ids['t'][1]))
    assert (refused.status_code, refused.json()['code']) == (409, 'COMMITMENT_REQUIRES_ADMIN')
    assert history_state(engine) == before
    recorded = client.post('/absences', headers=headers, json=payload(ACTIVE_PAST, ids['slots'][1], ids['t'][2]))
    assert (recorded.status_code, recorded.json()['substitute_teacher_id']) == (201, None)
    after = history_state(engine)
    assert after[1] == {**before[1], 'operations': before[1]['operations'] + 1, 'record_changes': before[1]['record_changes'] + 1}
    assert after[0]['hallway'] == before[0]['hallway']


def test_d12_a_teacher_cannot_cancel_an_absence_with_a_legacy_substitute(migrated):  # noqa: F811
    client, headers, ids, engine = migrated
    with engine.begin() as conn:
        for teacher in ids['t'][:2]: conn.execute(text('UPDATE teachers SET password_hash = :h WHERE id = :t'), {'h': hash_password('password123'), 't': teacher})
    def login(number):
        token = client.post('/auth/login', json={'email': f'l{number}@x.test', 'password': 'password123'}).json()['access_token']
        return {'Authorization': f'Bearer {token}'}
    before = history_state(engine)
    refused = client.delete(f"/absences/{ids['abs']['future_sub']}", headers=login(1))
    assert (refused.status_code, refused.json()['code']) == (409, 'COMMITMENT_REQUIRES_ADMIN')
    assert history_state(engine) == before
    assert client.delete(f"/absences/{ids['abs']['future_none']}", headers=login(1)).status_code == 403
    assert client.delete(f"/absences/{ids['abs']['future_none']}", headers=login(2)).status_code == 204
    with engine.connect() as conn:
        assert one(conn, "SELECT actor_teacher_id FROM operations WHERE kind = 'ABSENCE_CANCEL'") == ids['t'][1]


# ------------------------------------------------------------------ corrections (D-03, D-05, 2.2)

def edited(day, slot, substitute=None, **extra):
    return {'date': str(day), 'timeslot_id': slot, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x', 'observations': None, 'substitute_id': substitute, **extra}


def test_a_moved_absence_is_a_new_one_linked_to_the_old(pg_client, admin_headers, clean_db, pg_sessionmaker):
    slots, t = seed_school(pg_sessionmaker, teachers=8)
    old = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[0])).json()
    moved = pg_client.put(f"/absences/{old['id']}", headers=admin_headers, json=edited(MONDAY + timedelta(days=1), slots['Tuesday'], old['substitute_teacher_id']))
    assert moved.status_code == 200, moved.text
    with clean_db.connect() as conn:
        assert conn.execute(text('SELECT id, status, replaces_absence_id, substitute_teacher_id FROM absences ORDER BY id')).all() == [
            (old['id'], 'CANCELLED', None, None), (moved.json()['id'], 'ACTIVE', old['id'], old['substitute_teacher_id'])]
        assert one(conn, "SELECT count(*) FROM record_changes WHERE entity_type = 'ABSENCE' AND action = 'CORRECT'") == 2
        # the substitute of the old session is free again, and both corridors are staffed
        assert one(conn, "SELECT count(*) FROM duty_assignments WHERE activity_type = 'HALLWAY' AND status = 'ASSIGNED'") == 6
    consistent(clean_db)


def test_k04_two_substitutes_swapped_in_one_request(pg_client, admin_headers, clean_db, pg_sessionmaker):
    """Only two teachers are available: giving the first absence to the second's substitute
    sends the first one's to the second, without ever breaking uq_substitute_per_slot."""
    slots, t = seed_school(pg_sessionmaker, teachers=4)
    with clean_db.begin() as conn: conn.execute(text('DELETE FROM availability WHERE teacher_id IN (:a, :b)'), {'a': t[0], 'b': t[1]})
    first, second = (pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], absent)).json() for absent in t[:2])
    x, y = first['substitute_teacher_id'], second['substitute_teacher_id']
    assert {x, y} == set(t[2:])
    assert pg_client.put(f"/absences/{first['id']}", headers=admin_headers, json=edited(MONDAY, slots['Monday'], y)).status_code == 200
    assert [r.teacher_id for r in lived(clean_db, first['id']) if r.status == 'ASSIGNED'] == [y]
    assert [(r.teacher_id, r.mode) for r in lived(clean_db, second['id']) if r.status == 'ASSIGNED'] == [(x, 'CASCADE')]
    consistent(clean_db)


@pytest.mark.parametrize('status', ['ASSIGNED', 'COMPLETED'])
def test_an_ended_session_is_corrected_on_the_real_database(migrated, status):  # noqa: F811
    """The guards of 009 and 013 accept it: ANNULLED by a CORRECTION, then who did cover it."""
    client, headers, ids, engine = migrated
    slot, t = ids['slots'][1], ids['t']
    with engine.begin() as conn:
        need = absence(conn, ACTIVE_PAST, slot, t[0])
        held = assign(conn, operation(conn), t[2], absence_id=need)
        if status == 'COMPLETED': close(conn, held, 'COMPLETED', operation(conn, 'SESSION_CLOSE', 'SCHEDULER'), evidence='SESSION_ENDED')
    assert client.put(f'/absences/{need}', headers=headers, json=edited(ACTIVE_PAST, slot, t[3])).json()['code'] == 'reason_required'
    corrected = client.put(f'/absences/{need}', headers=headers, json=edited(ACTIVE_PAST, slot, t[3], reason='synthetic'))
    assert (corrected.status_code, corrected.json()['substitute_teacher_id']) == (200, t[3]), corrected.text
    assert [(r.teacher_id, r.status, r.mode) for r in lived(engine, need)] == [(t[2], 'ANNULLED', 'AUTO'), (t[3], 'ASSIGNED', 'CORRECTION')]
    # t[3] is reported absent then: refused until their duty is annulled (D-19)
    refused = client.post('/absences', headers=headers, json=payload(ACTIVE_PAST, slot, t[3]))
    assert refused.status_code == 409
    (duty,) = refused.json()['assignment_ids']
    assert client.post(f'/assignments/{duty}/annul', headers=headers, json={'annulled_reason': 'NOT_PERFORMED', 'reason': 'synthetic'}).status_code == 204
    assert client.post('/absences', headers=headers, json=payload(ACTIVE_PAST, slot, t[3])).status_code == 201
    moved = client.put(f'/absences/{need}', headers=headers, json=edited(FUTURE, slot, None, reason='synthetic'))
    assert moved.status_code == 200 and moved.json()['id'] != need, moved.text
    from app.history_check import run
    with engine.connect() as conn: assert run(conn)[0] == {}


def test_a_legacy_duty_that_prevents_an_absence_is_annulled_and_the_absence_registered(migrated):  # noqa: F811
    client, headers, ids, engine = migrated
    body = payload(ACTIVE_PAST, ids['slots'][0], ids['t'][1])
    refused = client.post('/absences', headers=headers, json=body).json()
    assert refused['code'] == 'COMMITMENT_REQUIRES_ADMIN'
    for held in refused['assignment_ids']:
        answer = client.post(f'/assignments/{held}/annul', headers=headers, json={'annulled_reason': 'NOT_PERFORMED', 'reason': 'x'})
        assert answer.status_code == 204, answer.text
    assert client.post('/absences', headers=headers, json=body).status_code == 201
    from app.history_check import run
    with engine.connect() as conn: assert run(conn)[0] == {}


# ------------------------------------------------------------------ K-05 and the same thing asked twice at once
SYNC_TOKEN = 'synthetic-sync-credential-0123456789'


def test_k05_a_cascade_has_one_level(pg_client, admin_headers, clean_db, pg_sessionmaker):
    """The absent teacher covers a class. Whoever takes it over may leave a corridor, never
    another class, and nothing opened by the operation is replaced again by it. (Two sessions
    that overlap cannot exist, ex_timeslots_no_overlap: a cascade never leaves its session.)"""
    slots, t = seed_school(pg_sessionmaker, teachers=9)
    with clean_db.begin() as conn:  # nobody chosen is then reported absent twice
        conn.execute(text('DELETE FROM availability WHERE teacher_id = ANY(:t)'), {'t': t[:2]})
    first = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[0])).json()
    pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[1])).json()
    absent = first['substitute_teacher_id']
    # only the holders of a corridor are left to take over both classes
    with clean_db.begin() as conn:
        conn.execute(text("DELETE FROM availability WHERE teacher_id NOT IN (SELECT teacher_id FROM duty_assignments WHERE status = 'ASSIGNED')"))
    answer = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], absent))
    assert answer.status_code == 201 and answer.json()['substitute_teacher_id'], answer.text
    with clean_db.connect() as conn:
        last = one(conn, 'SELECT max(id) FROM operations')
        closed = conn.execute(text('SELECT teacher_id, activity_type, timeslot_id FROM duty_assignments WHERE closed_operation_id = :o'), {'o': last}).all()
        assert [r.teacher_id for r in closed if r.activity_type == 'SUBSTITUTION'] == [absent]
        assert len([r for r in closed if r.activity_type == 'HALLWAY']) == 2
        assert {r.timeslot_id for r in closed} == {slots['Monday']}
        assert one(conn, 'SELECT count(*) FROM duty_assignments a JOIN duty_assignments b ON a.replaces_assignment_id = b.id '
                         'WHERE a.opened_operation_id = :o AND b.opened_operation_id = :o', o=last) == 0
    consistent(clean_db)


def test_simultaneous_syncs_and_administrators(pg_client, admin_headers, clean_db, pg_sessionmaker, monkeypatch):
    """Each answer arrives three times at once, mixed with manual absences: one absence each."""
    monkeypatch.setenv('SYNC_API_TOKEN', SYNC_TOKEN)
    sync = {'Authorization': f'Bearer {SYNC_TOKEN}'}
    slots, t = seed_school(pg_sessionmaker, teachers=10)
    for week in range(8):
        day = MONDAY + timedelta(weeks=week)
        def arrive(ref): return pg_client.post('/absences', headers=sync, json={**payload(day, slots['Monday'], t[ref]), 'external_ref': f'{week}{ref}'})
        answers = at_once(*[lambda ref=ref: arrive(ref) for ref in (0, 1) for _ in range(3)],
                          lambda: pg_client.post('/absences', headers=admin_headers, json=payload(day, slots['Monday'], t[2])))
        assert {a.status_code for a in answers} == {201}, [a.text for a in answers]
        assert len({a.json()['id'] for a in answers[:3]}) == len({a.json()['id'] for a in answers[3:6]}) == 1
    with clean_db.connect() as conn:
        assert conn.execute(text('SELECT source, count(*) FROM absences GROUP BY source ORDER BY source')).all() == [('MANUAL', 8), ('SYNC', 16)]
    consistent(clean_db)


def test_two_moves_of_one_absence_make_one_new_absence(pg_client, admin_headers, clean_db, pg_sessionmaker):
    slots, t = seed_school(pg_sessionmaker, teachers=8)
    for week in range(1, 9):
        need = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[0])).json()['id']
        day = MONDAY + timedelta(weeks=week)
        def move(): return pg_client.put(f'/absences/{need}', headers=admin_headers, json=edited(day, slots['Monday']))
        answers = at_once(move, move)
        assert sorted(a.status_code for a in answers) == [200, 409], [a.text for a in answers]
        assert next(a for a in answers if a.status_code == 409).json()['code'] == 'absence_cancelled'
        with clean_db.connect() as conn: assert one(conn, 'SELECT count(*) FROM absences WHERE replaces_absence_id = :i', i=need) == 1
    consistent(clean_db)


def test_moving_and_cancelling_at_once(pg_client, admin_headers, clean_db, pg_sessionmaker):
    slots, t = seed_school(pg_sessionmaker, teachers=8)
    for week in range(1, 9):
        need = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[0])).json()['id']
        moved, gone = at_once(lambda: pg_client.put(f'/absences/{need}', headers=admin_headers, json=edited(MONDAY + timedelta(weeks=week), slots['Monday'])),
                              lambda: pg_client.delete(f'/absences/{need}', headers=admin_headers))
        assert moved.status_code in (200, 409) and gone.status_code == 204, (moved.text, gone.text)
        with clean_db.connect() as conn:
            assert one(conn, 'SELECT status FROM absences WHERE id = :i', i=need) == 'CANCELLED'
            assert one(conn, 'SELECT count(*) FROM absences WHERE replaces_absence_id = :i', i=need) == (moved.status_code == 200)
    consistent(clean_db)

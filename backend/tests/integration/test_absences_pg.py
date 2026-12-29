"""Absences on a real PostgreSQL 16 (Phase 1C.3): the cascades of design 13.4 (K-01 to K-03) and
who may cancel what (D-05, D-12), through the API as sustituye_app. Synthetic data only."""
import pytest
from sqlalchemy import text

from app.auth import hash_password
from .helpers import seed_school
from .history_helpers import one
from .test_history_backfill import ACTIVE_PAST, FUTURE
from .test_history_compat import history_state, migrated  # noqa: F401  (fixture)
from .test_intervals_pg import MONDAY
from .test_writes_concurrency_pg import consistent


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

"""Load and corridor generation on a real PostgreSQL 16 (Phase 1C.4, design 1.8, D-06, D-20,
D-21), through the API as sustituye_app. Synthetic data only."""
import json
from datetime import timedelta

import pyrage
import pytest
from sqlalchemy import text

from scripts.verify_backup import verify_document

from .helpers import seed_school
from .history_helpers import absence, assign, one, operation
from .test_absences_pg import edited, payload
from .test_history_backfill import ACTIVE_PAST
from .test_history_compat import migrated  # noqa: F401  (fixture)
from .test_intervals_pg import MONDAY
from .test_writes_concurrency_pg import consistent


def view(engine):
    """(teacher, session or None) -> load, for each activity, as the database computes it."""
    found = {'SUBSTITUTION': {}, 'HALLWAY': {}}
    with engine.connect() as conn:
        for teacher, activity, slot, load in conn.execute(text('SELECT teacher_id, activity_type, timeslot_id, load FROM v_teacher_load')):
            found[activity][teacher, slot] = float(load)
    return found


def recounted(engine):
    """The same from the rows themselves: opening balances plus the weight of what is alive."""
    found = {'SUBSTITUTION': {}, 'HALLWAY': {}}
    with engine.connect() as conn:
        for teacher, activity, slot, amount in conn.execute(text(
                "SELECT teacher_id, activity_type, timeslot_id, amount FROM load_adjustments UNION ALL "
                "SELECT teacher_id, activity_type, timeslot_id, weight FROM duty_assignments WHERE status IN ('ASSIGNED', 'COMPLETED')")):
            key = (teacher, slot if activity == 'SUBSTITUTION' else None)
            found[activity][key] = found[activity].get(key, 0) + float(amount or 0)
    return found


def matches(client, headers, engine):
    """GET /statistics is the view, and the view is the rows. Returns the view."""
    loads = view(engine)
    assert loads == recounted(engine)
    answer = client.get('/statistics', headers=headers).json()
    assert {(p['teacher']['id'], s['timeslot_id']): s['count'] for p in answer for s in p['by_slot']} == loads['SUBSTITUTION']
    assert {(p['teacher']['id'], None): p['hallway_total'] for p in answer if p['hallway_total']} == {k: v for k, v in loads['HALLWAY'].items() if v}
    for person in answer: assert person['total'] == sum(s['count'] for s in person['by_slot'])
    return loads


def test_statistics_follow_every_change(pg_client, admin_headers, clean_db, pg_sessionmaker):
    slots, t = seed_school(pg_sessionmaker, teachers=8)
    with clean_db.begin() as conn: conn.execute(text('UPDATE teachers SET duty_weight = 1.5 WHERE id = ANY(:t)'), {'t': t[4:]})
    def check(): return matches(pg_client, admin_headers, clean_db)
    assert check() == {'SUBSTITUTION': {}, 'HALLWAY': {}}
    made = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[0])).json()
    first = made['substitute_teacher_id']
    assert list(check()['SUBSTITUTION']) == [(first, slots['Monday'])]
    other = next(i for i in t[1:] if i != first)
    assert pg_client.put(f"/absences/{made['id']}", headers=admin_headers, json=edited(MONDAY, slots['Monday'], other)).status_code == 200
    assert list(check()['SUBSTITUTION']) == [(other, slots['Monday'])]
    moved = pg_client.put(f"/absences/{made['id']}", headers=admin_headers, json=edited(MONDAY + timedelta(days=1), slots['Tuesday'], other)).json()
    assert list(check()['SUBSTITUTION']) == [(other, slots['Tuesday'])]
    assert pg_client.delete(f"/absences/{moved['id']}", headers=admin_headers).status_code == 204
    assert check()['SUBSTITUTION'] == {}
    # a later change of weight does not rewrite the load already earned
    before = check()
    with clean_db.begin() as conn: conn.execute(text('UPDATE teachers SET duty_weight = 3'))
    assert check() == before
    consistent(clean_db)


def test_a_correction_of_the_past_moves_the_load(migrated):  # noqa: F811
    """What was not performed stops counting, and opening balances are kept (D-06)."""
    client, headers, ids, engine = migrated
    slot, t = ids['slots'][1], ids['t']
    with engine.begin() as conn:
        need = absence(conn, ACTIVE_PAST, slot, t[0])
        assign(conn, operation(conn), t[2], absence_id=need)
    before = matches(client, headers, engine)['SUBSTITUTION']
    assert client.put(f'/absences/{need}', headers=headers, json=edited(ACTIVE_PAST, slot, t[3], reason='synthetic')).status_code == 200
    after = matches(client, headers, engine)['SUBSTITUTION']
    changed = {k: after.get(k, 0) - before.get(k, 0) for k in before.keys() | after.keys() if after.get(k, 0) != before.get(k, 0)}
    assert changed.keys() == {(t[2], slot), (t[3], slot)} and changed[t[2], slot] < 0 < changed[t[3], slot]


def roster(engine):
    with engine.connect() as conn:
        return (conn.execute(text('SELECT id, date, timeslot_id, post, teacher_id, weight FROM hallway_posts ORDER BY id')).all(),
                conn.execute(text('SELECT id, teacher_id, status FROM duty_assignments ORDER BY id')).all())


def test_generating_a_day_twice_changes_nothing(pg_client, admin_headers, clean_db, pg_sessionmaker):
    seed_school(pg_sessionmaker, teachers=5)
    def generate(): return pg_client.post('/hallway-duties/generate', headers=admin_headers, params={'day': str(MONDAY)})
    first = generate()
    assert first.status_code == 200 and len({d['teacher_id'] for d in first.json()['duties']} - {None}) == 3
    before, loads = roster(clean_db), matches(pg_client, admin_headers, clean_db)
    assert generate().json() == first.json()
    assert roster(clean_db) == before and matches(pg_client, admin_headers, clean_db) == loads
    consistent(clean_db)


@pytest.mark.parametrize('free', [0, 2])
def test_generation_neither_uses_the_absent_nor_retries_a_pending_absence(pg_client, admin_headers, clean_db, pg_sessionmaker, free):
    """D-20, D-21: an absence nobody could cover stays pending, also when somebody is free later."""
    slots, t = seed_school(pg_sessionmaker, teachers=4)
    with clean_db.begin() as conn:
        kept = conn.execute(text('DELETE FROM availability WHERE teacher_id <> :a RETURNING teacher_id, timeslot_id, duty_type'), {'a': t[0]}).all()
    need = pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY, slots['Monday'], t[0])).json()
    assert need['substitute_teacher_id'] is None
    with clean_db.begin() as conn:
        for row in kept:
            if row.teacher_id in t[1:1 + free]: conn.execute(text('INSERT INTO availability (teacher_id, timeslot_id, duty_type) VALUES (:a, :b, :c)'), {'a': row[0], 'b': row[1], 'c': row[2]})
    answer = pg_client.post('/hallway-duties/generate', headers=admin_headers, params={'day': str(MONDAY)})
    assert answer.status_code == 200, answer.text
    assert {d['teacher_id'] for d in answer.json()['duties']} - {None} == set(t[1:1 + free])
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT substitute_teacher_id FROM absences WHERE id = :i', i=need['id']) is None
        assert one(conn, "SELECT count(*) FROM duty_assignments WHERE activity_type = 'SUBSTITUTION'") == 0
    matches(pg_client, admin_headers, clean_db)
    consistent(clean_db)


def test_statistics_match_what_an_offline_copy_adds_up_to(pg_client, admin_headers, clean_db, pg_sessionmaker, monkeypatch):
    """The encrypted export, checked by the offline verifier, holds everything the load needs."""
    key = pyrage.x25519.Identity.generate()
    monkeypatch.setenv('BACKUP_RECIPIENT', str(key.to_public()))
    slots, t = seed_school(pg_sessionmaker, teachers=8)
    for week in range(3): pg_client.post('/absences', headers=admin_headers, json=payload(MONDAY + timedelta(weeks=week), slots['Monday'], t[week]))
    document = json.loads(pyrage.decrypt(pg_client.get('/backup/export/v2', headers=admin_headers).content, [key]))
    assert verify_document(document).errors == []
    tables = document['tables']
    loads = {}
    for row in tables['load_adjustments']: loads[row['teacher_id']] = loads.get(row['teacher_id'], 0) + float(row['amount'])
    for row in tables['duty_assignments']:
        if row['status'] in ('ASSIGNED', 'COMPLETED'): loads[row['teacher_id']] = loads.get(row['teacher_id'], 0) + float(row['weight'] or 0)
    answer = pg_client.get('/statistics', headers=admin_headers).json()
    assert {p['teacher']['id']: p['total'] + p['hallway_total'] for p in answer if p['total'] + p['hallway_total']} == loads and len(loads) > 3

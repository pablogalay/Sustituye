"""Phase 1C.2 under concurrency: the routes, the projection and the ledgers written at the same
time by several requests, each in its own transaction as sustituye_app (design 3.5, 4 and 13.7
A-03). After every race the same three things hold: no answer is a 500, history_check finds no
integrity failure, and an export passes the verifier. Synthetic data only.
"""
import json
import random
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pyrage
import pytest
from sqlalchemy import text

from app.history_check import run as history_check
from scripts.verify_backup import verify_document
from .helpers import seed_school
from .history_helpers import absence, assign, change_absence, one, operation, record
from .test_intervals_pg import MONDAY, refused, school

ROUNDS = 4
UNRECORDED = ('23514', 'ck_need_recorded')


def at_once(*requests):
    """Runs every request in its own thread, all released together. Returns the responses."""
    barrier = Barrier(len(requests))
    def released(request):
        barrier.wait(timeout=30)
        return request()
    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return [f.result(timeout=90) for f in [pool.submit(released, request) for request in requests]]


@pytest.fixture()
def api(pg_client, admin_headers, pg_sessionmaker, monkeypatch):
    slots, teachers = seed_school(pg_sessionmaker, teachers=8)
    key = pyrage.x25519.Identity.generate()
    monkeypatch.setenv('BACKUP_RECIPIENT', str(key.to_public()))

    class Api:
        slot, t = slots['Monday'], teachers
        def create(self, absent):
            return pg_client.post('/absences', headers=admin_headers, json={'date': str(MONDAY), 'timeslot_id': self.slot, 'absent_teacher_id': absent,
                                                                            'class_group': 'PgG', 'classroom': 'PgR', 'task_left': 'x'})
        def cancel(self, need): return pg_client.delete(f'/absences/{need}', headers=admin_headers)
        def assign(self, need, who):
            return pg_client.put(f'/absences/{need}', headers=admin_headers, json={'date': str(MONDAY), 'timeslot_id': self.slot, 'class_group': 'PgG', 'classroom': 'PgR',
                                                                                  'task_left': 'x', 'observations': None, 'substitute_id': who})
        def generate(self): return pg_client.post('/hallway-duties/generate', headers=admin_headers, params={'day': str(MONDAY)})
        def export(self):
            response = pg_client.get('/backup/export/v2', headers=admin_headers)
            assert response.status_code == 200, response.text
            return json.loads(pyrage.decrypt(response.content, [key]))
    return Api()


def consistent(engine):
    with engine.connect() as conn:
        failures, _ = history_check(conn)
        assert failures == {}
        assert one(conn, "SELECT count(*) FROM absences a JOIN duty_assignments d ON d.absence_id = a.id AND d.status IN ('ASSIGNED','COMPLETED') "
                         "WHERE a.status = 'CANCELLED'") == 0


def test_cancelling_and_assigning_the_same_absence(api, clean_db):
    for _ in range(ROUNDS):
        need = api.create(api.t[0]).json()['id']
        cancelled, forced = at_once(lambda: api.cancel(need), lambda: api.assign(need, api.t[5]))
        assert cancelled.status_code == 204 and forced.status_code in (200, 409), (cancelled.text, forced.text)
        with clean_db.connect() as conn:
            assert conn.execute(text('SELECT status, substitute_teacher_id FROM absences WHERE id = :i'), {'i': need}).one() == ('CANCELLED', None)
        consistent(clean_db)


def test_two_administrators_assigning_different_teachers(api, clean_db):
    need = api.create(api.t[0]).json()['id']
    for first, second in ((3, 4), (5, 6), (4, 3), (6, 5)):
        answers = at_once(lambda: api.assign(need, api.t[first]), lambda: api.assign(need, api.t[second]))
        assert {a.status_code for a in answers} <= {200, 409} and any(a.status_code == 200 for a in answers), [a.text for a in answers]
        with clean_db.connect() as conn:
            live = conn.execute(text("SELECT teacher_id FROM duty_assignments WHERE absence_id = :i AND status = 'ASSIGNED'"), {'i': need}).scalars().all()
            assert live == [one(conn, 'SELECT substitute_teacher_id FROM absences WHERE id = :i', i=need)]
        consistent(clean_db)


def test_the_same_cancellation_twice_is_one_operation(api, clean_db):
    need = api.create(api.t[0]).json()['id']
    assert [a.status_code for a in at_once(*[lambda: api.cancel(need)] * 3)] == [204] * 3
    with clean_db.connect() as conn:
        assert one(conn, "SELECT count(*) FROM record_changes WHERE entity_type = 'ABSENCE' AND entity_id = :i AND action = 'CANCEL'", i=need) == 1
        assert one(conn, "SELECT count(*) FROM operations WHERE kind = 'ABSENCE_CANCEL'") == 1
    consistent(clean_db)


def test_a_mixed_load_with_exports_in_the_middle(api, clean_db):
    """B-04 and A-03: absences, cancellations, corridor generation and exports at the same time.
    Every export is one coherent snapshot whatever was being written."""
    order = random.Random(29)
    for _ in range(ROUNDS):
        absent = order.sample(api.t, 3)
        answers = at_once(*[lambda who=who: api.create(who) for who in absent], api.generate, api.export)
        assert all(a.status_code in (200, 201, 409, 422) for a in answers[:-1]), [a.text for a in answers[:-1]]
        report = verify_document(answers[-1])
        assert report.errors == [] and report.warnings == []
        made = [a.json()['id'] for a in answers[:3] if a.status_code == 201]
        gone = at_once(*[lambda need=need: api.cancel(need) for need in made], api.export)
        assert all(a.status_code == 204 for a in gone[:-1]), [a.text for a in gone[:-1]]
        assert verify_document(gone[-1]).errors == []
        consistent(clean_db)


# ------------------------------------------------------------------ deferred checks and savepoints

def test_a_record_undone_by_a_savepoint_does_not_count(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn: need = absence(conn, MONDAY, p1, t[0])
    def build(conn):
        conn.execute(text("UPDATE absences SET task_left = 'y' WHERE id = :i"), {'i': need})
        undone = conn.begin_nested()
        record(conn, operation(conn, 'ABSENCE_UPDATE', 'ADMIN'), 'ABSENCE', need, 'UPDATE')
        undone.rollback()
    refused(clean_db, build, *UNRECORDED)


def test_a_change_undone_by_a_savepoint_needs_no_record(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn: need = absence(conn, MONDAY, p1, t[0])
    with clean_db.begin() as conn:
        undone = conn.begin_nested()
        conn.execute(text("UPDATE absences SET task_left = 'y' WHERE id = :i"), {'i': need})
        undone.rollback()
    with clean_db.begin() as conn:  # and one recorded inside a savepoint that is kept does count
        with conn.begin_nested(): change_absence(conn, need, task_left='z')


def test_the_projection_alone_needs_no_record(clean_db):
    """D-07: the history of the old columns is duty_assignments."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn: need = absence(conn, MONDAY, p1, t[0])
    with clean_db.begin() as conn: assign(conn, operation(conn), t[1], absence_id=need)
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT substitute_teacher_id FROM absences WHERE id = :i', i=need) == t[1]
        assert one(conn, "SELECT count(*) FROM record_changes WHERE entity_id = :i AND entity_type = 'ABSENCE'", i=need) == 1


# ------------------------------------------------------------------ D-25 against every way of giving a duty

@pytest.mark.parametrize('way', ['corridors', 'force', 'put'])
def test_deactivating_a_teacher_while_a_duty_is_being_given(api, pg_client, admin_headers, clean_db, monkeypatch, way):
    """The duty is stopped just before it is written, with the teacher already read as active;
    the deactivation is sent then. It must wait and be refused (or, had it been first, the duty
    be refused): never an inactive teacher with a duty still to come."""
    from app.services import assignment, hallway
    chosen = api.t[1]
    with clean_db.begin() as conn:
        conn.execute(text('DELETE FROM availability WHERE teacher_id <> :t'), {'t': chosen})
        if way != 'corridors': conn.execute(text('DELETE FROM availability'))
        email = one(conn, 'SELECT email FROM teachers WHERE id = :t', t=chosen)
    need = api.create(api.t[0]).json()['id'] if way != 'corridors' else None
    reading, go_on = Event(), Event()
    module = hallway if way == 'corridors' else assignment
    write = module.open_assignment

    def stopped(*args, **kwargs):
        reading.set(); go_on.wait(timeout=3)
        return write(*args, **kwargs)
    monkeypatch.setattr(module, 'open_assignment', stopped)
    give = {'corridors': api.generate, 'put': lambda: api.assign(need, chosen),
            'force': lambda: pg_client.patch(f'/absences/{need}/force-assign', headers=admin_headers, json={'substitute_id': chosen})}[way]

    def deactivate():
        assert reading.wait(timeout=30)
        try:
            return pg_client.put(f'/teachers/{chosen}', headers=admin_headers, json={'first_name': 'Pg', 'last_name': 'T', 'email': email, 'active': False})
        finally: go_on.set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        given, deactivated = (f.result(timeout=90) for f in [pool.submit(give), pool.submit(deactivate)])
    assert given.status_code == 200, given.text
    assert (deactivated.status_code, deactivated.json().get('code')) == (409, 'TEACHER_HAS_COMMITMENTS'), deactivated.text
    with clean_db.connect() as conn:
        assert one(conn, "SELECT count(*) FROM duty_assignments d JOIN teachers t ON t.id = d.teacher_id WHERE d.status = 'ASSIGNED' AND NOT t.active") == 0
    consistent(clean_db)

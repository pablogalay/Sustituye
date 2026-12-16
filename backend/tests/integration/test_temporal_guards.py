"""Phase 1B.1 on a real PostgreSQL 16: date/session validation and real-time exclusivity.

Covers both layers: the API (422/409 with a clear message, before writing anything) and
migration 011's triggers (which hold even for raw SQL, at COMMIT, and under concurrency).
Records stored with an incompatible session before 011 are simulated by inserting them
with session_replication_role = replica, in this disposable test database only.
"""
import threading
from datetime import date

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.models import Absence, HallwayDuty
from app.services import assign_substitute
from app.services.hallway import _free_teachers
from .conftest import admin_engine
from .helpers import seed_school
from .history_helpers import operation

MONDAY = date(2099, 9, 7)
TUESDAY = date(2099, 9, 8)
SATURDAY = date(2099, 9, 12)
SUNDAY = date(2099, 9, 13)


def absence_payload(day, slot, teacher, **extra):
    return {'date': str(day), 'timeslot_id': slot, 'absent_teacher_id': teacher, 'class_group': 'PgG', 'classroom': 'PgR',
            'task_left': f'task {teacher} {day}', **extra}


def constraint_of(error):
    return getattr(getattr(error.orig, 'diag', None), 'constraint_name', None)


def refused(engine, sql_steps, constraint):
    """Runs the statements in one transaction and expects PostgreSQL to refuse it (at the
    statement or at COMMIT) on ``constraint``."""
    with engine.connect() as conn:
        with pytest.raises(IntegrityError) as error:
            with conn.begin():
                for sql, params in sql_steps: conn.execute(text(sql), params)
    assert constraint_of(error.value) == constraint, error.value
    return error.value


def accepted(engine, sql_steps):
    with engine.begin() as conn:
        return [conn.execute(text(sql), params) for sql, params in sql_steps]


INSERT_ABSENCE = ("INSERT INTO absences (date,timeslot_id,absent_teacher_id,substitute_teacher_id,class_group_id,classroom_id,task_left) "
                  "VALUES (:d,:s,:t,:sub,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),:task)")
INSERT_POST = "INSERT INTO hallway_posts (date,timeslot_id,post,teacher_id) VALUES (:d,:s,:p,:t)"


def absence_row(day, slot, teacher, substitute=None, task='x'):
    return INSERT_ABSENCE, {'d': day, 's': slot, 't': teacher, 'sub': substitute, 'task': task}


def post_row(day, slot, teacher, post='GROUND'):
    return INSERT_POST, {'d': day, 's': slot, 'p': post, 't': teacher}


def insert_legacy(engine, sql_steps):
    """Simulates a record stored before migration 011 (no trigger runs). Test DB only.
    Environment preparation: only the bootstrap superuser can set session_replication_role
    (no application role can, which is the point), so ``engine`` is ignored here."""
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        for sql, params in sql_steps: conn.execute(text(sql), params)


def add_slot(engine, weekday, period, start, end):
    with engine.begin() as conn:
        return conn.execute(text('INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES (:w,:p,:s,:e) RETURNING id'),
                            {'w': weekday, 'p': period, 's': start, 'e': end}).scalar()


# ------------------------------------------------------------------ A. date / session (API)

def test_api_accepts_the_right_session_and_explains_a_wrong_one(pg_client, admin_headers, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    assert pg_client.post('/absences', headers=admin_headers, json=absence_payload(MONDAY, slots['Monday'], teachers[0])).status_code == 201
    wrong = pg_client.post('/absences', headers=admin_headers, json=absence_payload(TUESDAY, slots['Monday'], teachers[1]))
    assert wrong.status_code == 422
    assert 'es martes' in wrong.json()['detail'] and 'del lunes' in wrong.json()['detail']
    with pg_sessionmaker() as db:
        assert db.scalar(select(Absence.id).where(Absence.date == TUESDAY)) is None


@pytest.mark.parametrize('day, name', [(SATURDAY, 'sábado'), (SUNDAY, 'domingo')])
def test_api_rejects_weekends(pg_client, admin_headers, pg_sessionmaker, day, name):
    slots, teachers = seed_school(pg_sessionmaker)
    response = pg_client.post('/absences', headers=admin_headers, json=absence_payload(day, slots['Monday'], teachers[0]))
    assert response.status_code == 422 and name in response.json()['detail'] and 'fin de semana' in response.json()['detail']
    generated = pg_client.post('/hallway-duties/generate', headers=admin_headers, params={'day': str(day)})
    assert generated.status_code == 422 and 'fin de semana' in generated.json()['detail']
    with pg_sessionmaker() as db:
        assert db.scalar(select(HallwayDuty.id).where(HallwayDuty.date == day)) is None


def test_editing_date_or_session_is_validated(pg_client, admin_headers, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    created = pg_client.post('/absences', headers=admin_headers, json=absence_payload(MONDAY, slots['Monday'], teachers[0])).json()
    body = {'date': str(MONDAY), 'timeslot_id': slots['Monday'], 'class_group': 'PgG', 'classroom': 'PgR',
            'task_left': created['task_left'], 'substitute_id': created['substitute_teacher_id']}
    url = f"/absences/{created['id']}"
    assert pg_client.put(url, headers=admin_headers, json={**body, 'date': str(TUESDAY)}).status_code == 422          # new date, old session
    assert pg_client.put(url, headers=admin_headers, json={**body, 'timeslot_id': slots['Tuesday']}).status_code == 422  # new session, old date
    assert pg_client.put(url, headers=admin_headers, json={**body, 'date': str(SATURDAY)}).status_code == 422
    moved = pg_client.put(url, headers=admin_headers, json={**body, 'date': str(TUESDAY), 'timeslot_id': slots['Tuesday']})
    assert moved.status_code == 200 and moved.json()['date'] == str(TUESDAY)


def test_database_rejects_impossible_sessions_even_from_raw_sql(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    refused(clean_db, [absence_row(TUESDAY, slots['Monday'], teachers[0])], 'ck_session_weekday')
    refused(clean_db, [absence_row(SATURDAY, slots['Monday'], teachers[0])], 'ck_session_weekday')
    refused(clean_db, [post_row(SUNDAY, slots['Monday'], None)], 'ck_session_weekday')
    refused(clean_db, [post_row(TUESDAY, slots['Monday'], teachers[0])], 'ck_session_weekday')   # hallway in an incompatible session
    accepted(clean_db, [absence_row(MONDAY, slots['Monday'], teachers[0])])
    refused(clean_db, [("UPDATE absences SET date = :d", {'d': TUESDAY})], 'ck_session_weekday')


def test_overlapping_sessions_of_one_weekday_are_refused(clean_db, pg_sessionmaker):
    seed_school(pg_sessionmaker)  # Monday P1 08:25-09:20
    with pytest.raises(IntegrityError, match='ex_timeslots_no_overlap'):
        add_slot(clean_db, 'Monday', 9, '09:00', '09:50')
    with pytest.raises(IntegrityError, match='ck_timeslots_interval'):
        add_slot(clean_db, 'Monday', 9, '10:00', '10:00')
    assert add_slot(clean_db, 'Monday', 2, '09:20', '10:15')   # consecutive: [08:25,09:20) and [09:20,10:15) do not overlap


# ------------------------------------------------------------------ B. real-time exclusivity (database)

def test_two_corridor_posts_of_one_teacher_at_the_same_time_are_refused(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    refused(clean_db, [post_row(MONDAY, slots['Monday'], teachers[0], 'GROUND'), post_row(MONDAY, slots['Monday'], teachers[0], 'FIRST')],
            'ex_teacher_real_time')


def test_substitution_plus_corridor_post_at_the_same_time_is_refused(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    accepted(clean_db, [absence_row(MONDAY, slots['Monday'], teachers[0], substitute=teachers[1])])
    refused(clean_db, [post_row(MONDAY, slots['Monday'], teachers[1])], 'ex_teacher_real_time')


def test_two_simultaneous_substitutions_are_refused(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    # same session: already refused by the unique constraint; the trigger adds the cross-session (real time) case
    refused(clean_db, [absence_row(MONDAY, slots['Monday'], teachers[0], substitute=teachers[2]),
                       absence_row(MONDAY, slots['Monday'], teachers[1], substitute=teachers[2])], 'uq_substitute_per_slot')


def test_an_absent_teacher_cannot_hold_a_corridor_post(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    accepted(clean_db, [absence_row(MONDAY, slots['Monday'], teachers[0])])
    refused(clean_db, [post_row(MONDAY, slots['Monday'], teachers[0])], 'ex_teacher_real_time')
    # and the other way round: a corridor holder cannot be recorded absent then
    accepted(clean_db, [post_row(MONDAY, slots['Monday'], teachers[1])])
    refused(clean_db, [absence_row(MONDAY, slots['Monday'], teachers[1])], 'ex_teacher_real_time')


def test_release_then_reassign_inside_one_transaction_is_fine(clean_db, pg_sessionmaker):
    """Deferred: only the state at COMMIT counts (the flows release corridor posts after
    choosing a substitute)."""
    slots, teachers = seed_school(pg_sessionmaker)
    accepted(clean_db, [post_row(MONDAY, slots['Monday'], teachers[1])])
    accepted(clean_db, [absence_row(MONDAY, slots['Monday'], teachers[0], substitute=teachers[1]),
                        ('UPDATE hallway_posts SET teacher_id = NULL WHERE teacher_id = :t', {'t': teachers[1]})])


def monday_p2_and_odd_tuesday_slot(engine, teachers=()):
    """Monday P2 09:20-10:15 (with GUARD availability for ``teachers``) and a Tuesday
    session 09:45-10:40, which partially overlaps Monday P2 in clock time."""
    p2 = add_slot(engine, 'Monday', 2, '09:20', '10:15')
    odd = add_slot(engine, 'Tuesday', 7, '09:45', '10:40')
    with engine.begin() as conn:
        for t in teachers:
            conn.execute(text("INSERT INTO availability (teacher_id,timeslot_id,duty_type) VALUES (:t,:s,'GUARD')"), {'t': t, 's': p2})
    return p2, odd


def test_partial_overlap_with_a_legacy_record_blocks_new_activities(clean_db, pg_sessionmaker):
    """A LEGACY corridor post dated Monday but stored in a Tuesday session 09:45-10:40
    overlaps Monday P2 (09:20-10:15) in real time although the timeslot ids differ."""
    slots, teachers = seed_school(pg_sessionmaker)
    p2, odd = monday_p2_and_odd_tuesday_slot(clean_db, teachers)
    insert_legacy(clean_db, [post_row(MONDAY, odd, teachers[1])])
    refused(clean_db, [absence_row(MONDAY, p2, teachers[0], substitute=teachers[1])], 'ex_teacher_real_time')
    refused(clean_db, [absence_row(MONDAY, p2, teachers[1])], 'ex_teacher_real_time')
    refused(clean_db, [post_row(MONDAY, p2, teachers[1])], 'ex_teacher_real_time')
    # the application does not even propose that teacher
    with pg_sessionmaker() as db:
        free = {t.id for t, _ in _free_teachers(db, MONDAY, p2)}
        assert teachers[1] not in free and teachers[2] in free
        need = Absence(date=MONDAY, timeslot_id=p2, absent_teacher_id=teachers[0], class_group_id=1, classroom_id=1, task_left='x')
        db.add(need); db.flush()
        assert assign_substitute(db, need) not in (None, teachers[1])
        db.rollback()


def test_consecutive_sessions_never_conflict(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    p2 = add_slot(clean_db, 'Monday', 2, '09:20', '10:15')
    accepted(clean_db, [absence_row(MONDAY, slots['Monday'], teachers[0], substitute=teachers[2]), post_row(MONDAY, p2, teachers[2]),
                        absence_row(MONDAY, p2, teachers[3])])
    accepted(clean_db, [post_row(MONDAY, slots['Monday'], teachers[3], 'FIRST')])  # absent at P2 only


def test_legacy_rows_are_kept_and_only_revalidated_when_changed(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    insert_legacy(clean_db, [absence_row(TUESDAY, slots['Monday'], teachers[0], task='legacy'),  # impossible session
                             post_row(MONDAY, slots['Monday'], teachers[0])])                     # absent? no: other date; holder
    accepted(clean_db, [("UPDATE absences SET task_left = 'edited' WHERE task_left = 'legacy'", {})])  # untouched date/session: allowed
    refused(clean_db, [("UPDATE absences SET date = :d WHERE task_left = 'edited'", {'d': SATURDAY})], 'ck_session_weekday')
    with clean_db.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM absences WHERE date = :d"), {'d': TUESDAY}).scalar() == 1


def test_api_does_not_restaff_or_assign_on_a_legacy_incoherent_absence(pg_client, admin_headers, pg_sessionmaker, clean_db):
    slots, teachers = seed_school(pg_sessionmaker)
    insert_legacy(clean_db, [absence_row(TUESDAY, slots['Monday'], teachers[0], task='legacy'), post_row(TUESDAY, slots['Monday'], teachers[1])])
    with clean_db.connect() as conn:
        legacy_id = conn.execute(text("SELECT id FROM absences WHERE task_left = 'legacy'")).scalar()
    forced = pg_client.patch(f'/absences/{legacy_id}/force-assign', headers=admin_headers, json={'substitute_id': teachers[2]})
    assert forced.status_code == 422 and 'es martes' in forced.json()['detail']
    status = pg_client.get(f"/sessions/{TUESDAY}/{slots['Monday']}/teachers-status", headers=admin_headers)
    assert status.status_code == 422
    assert pg_client.delete(f'/absences/{legacy_id}', headers=admin_headers).status_code == 204
    with clean_db.connect() as conn:  # the LEGACY corridor post of that impossible session is untouched
        assert conn.execute(text('SELECT teacher_id FROM hallway_posts WHERE date = :d'), {'d': TUESDAY}).scalar() == teachers[1]
        assert conn.execute(text('SELECT count(*) FROM hallway_posts WHERE date = :d'), {'d': TUESDAY}).scalar() == 1


def test_api_answers_409_when_the_database_finds_a_real_time_conflict(pg_client, admin_headers, pg_sessionmaker, clean_db):
    """A LEGACY activity in an overlapping session is reported up front by force-assign
    (409, nothing written); another teacher can still be assigned."""
    slots, teachers = seed_school(pg_sessionmaker, teachers=3)
    p2, odd = monday_p2_and_odd_tuesday_slot(clean_db)  # no availability: the absence stays pending
    insert_legacy(clean_db, [post_row(MONDAY, odd, teachers[2])])
    created = pg_client.post('/absences', headers=admin_headers, json=absence_payload(MONDAY, p2, teachers[0])).json()
    assert created['substitute_teacher_id'] is None
    forced = pg_client.patch(f"/absences/{created['id']}/force-assign", headers=admin_headers, json={'substitute_id': teachers[2]})
    assert forced.status_code == 409 and 'se solapa' in forced.json()['detail']
    assert pg_client.patch(f"/absences/{created['id']}/force-assign", headers=admin_headers, json={'substitute_id': teachers[1]}).status_code == 200


@pytest.mark.parametrize('role, refusal', [('absent', 422), ('substitute', 409), ('post', 409)])
def test_a_cancelled_need_no_longer_occupies_the_teacher(pg_client, admin_headers, pg_sessionmaker, clean_db, role, refusal):
    """AUD-04: the same teacher is refused while the need is ACTIVE and accepted, by the API
    and by the triggers at COMMIT, once the migrations role cancels it. The activities of
    another overlapping session can only exist as records prior to migration 011."""
    slots, teachers = seed_school(pg_sessionmaker, teachers=3)
    p2, odd = monday_p2_and_odd_tuesday_slot(clean_db)  # no availability: the absence stays pending
    if role == 'absent': accepted(clean_db, [absence_row(MONDAY, p2, teachers[2], task='need')])
    elif role == 'substitute': insert_legacy(clean_db, [absence_row(MONDAY, odd, teachers[1], substitute=teachers[2], task='need')])
    else: insert_legacy(clean_db, [post_row(MONDAY, odd, teachers[2])])
    created = pg_client.post('/absences', headers=admin_headers, json=absence_payload(MONDAY, p2, teachers[0])).json()
    assert created['substitute_teacher_id'] is None
    url, body = f"/absences/{created['id']}/force-assign", {'substitute_id': teachers[2]}
    assert pg_client.patch(url, headers=admin_headers, json=body).status_code == refusal
    with clean_db.begin() as conn:
        if role == 'post':
            done = conn.execute(text("UPDATE hallway_posts SET status = 'CANCELLED' WHERE timeslot_id = :s"), {'s': odd})
        else:
            done = conn.execute(text("UPDATE absences SET status = 'CANCELLED', cancelled_operation_id = :op WHERE task_left = 'need'"), {'op': operation(conn)})
        assert done.rowcount == 1
    forced = pg_client.patch(url, headers=admin_headers, json=body)
    assert forced.status_code == 200 and forced.json()['substitute_teacher_id'] == teachers[2], forced.text


# ------------------------------------------------------------------ C. concurrency

def test_two_concurrent_transactions_cannot_both_book_one_teacher(clean_db, pg_sessionmaker):
    """Without any application lock, two transactions write a substitution and a corridor
    post for the same teacher at the same time and commit together: the deferred trigger
    serialises them on the date lock and the second one sees the first and fails."""
    slots, teachers = seed_school(pg_sessionmaker)
    barrier = threading.Barrier(2)
    outcomes = []

    def write(step):
        try:
            with clean_db.connect() as conn:
                with conn.begin():
                    conn.execute(text(step[0]), step[1])
                    barrier.wait(timeout=10)  # both rows written, neither committed
            outcomes.append('committed')
        except IntegrityError as error:
            outcomes.append(constraint_of(error))

    threads = [threading.Thread(target=write, args=(s,)) for s in
               (absence_row(MONDAY, slots['Monday'], teachers[0], substitute=teachers[3]), post_row(MONDAY, slots['Monday'], teachers[3]))]
    for t in threads: t.start()
    for t in threads: t.join()
    assert sorted(outcomes) == ['committed', 'ex_teacher_real_time'], outcomes
    with clean_db.connect() as conn:
        busy = conn.execute(text('SELECT (SELECT count(*) FROM absences WHERE substitute_teacher_id = :t) + '
                                 '(SELECT count(*) FROM hallway_posts WHERE teacher_id = :t)'), {'t': teachers[3]}).scalar()
    assert busy == 1


def test_repeatable_read_is_refused_by_the_real_time_check(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    with clean_db.connect() as conn:
        with pytest.raises(Exception, match='REPEATABLE READ'):
            with conn.begin():
                conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'))
                conn.execute(text(INSERT_POST), {'d': MONDAY, 's': slots['Monday'], 'p': 'GROUND', 't': teachers[0]})


# ------------------------------------------------------------------ D. diagnostics

def test_history_check_separates_legacy_anomalies_from_current_conflicts(clean_db, pg_sessionmaker):
    from app.history_check import legacy_anomalies, run
    slots, teachers = seed_school(pg_sessionmaker)
    insert_legacy(clean_db, [
        ("INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,source) "
         "VALUES (:d,:s,:t,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x','LEGACY')", {'d': TUESDAY, 's': slots['Monday'], 't': teachers[0]}),
        ("INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,source) "
         "VALUES (:d,:s,:t,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'y','LEGACY')", {'d': MONDAY, 's': slots['Monday'], 't': teachers[1]}),
        ("INSERT INTO hallway_posts (date,timeslot_id,post,teacher_id,source) VALUES (:d,:s,'GROUND',:t,'LEGACY')", {'d': MONDAY, 's': slots['Monday'], 't': teachers[1]}),
    ])
    with clean_db.connect() as conn:
        failures, _ = run(conn)
        legacy = legacy_anomalies(conn)
    assert not any('non-LEGACY' in name for name in failures), failures
    assert sum(len(rows) for name, rows in legacy.items() if 'data errors' in name) == 1
    assert sum(len(rows) for name, rows in legacy.items() if 'working while absent' in name) == 1
    # the same conflict on a record written after the migration is an integrity failure
    insert_legacy(clean_db, [("INSERT INTO hallway_posts (date,timeslot_id,post,teacher_id) VALUES (:d,:s,'FIRST',:t)",
                              {'d': MONDAY, 's': slots['Monday'], 't': teachers[1]})])
    with clean_db.connect() as conn:
        failures, _ = run(conn)
    assert any('overlapping activities' in name for name in failures), failures


def test_a_conflict_found_only_by_the_database_at_commit_answers_409(pg_client, admin_headers, pg_sessionmaker, clean_db, monkeypatch):
    """Defence in depth: with the application check disabled, the deferred trigger refuses
    the COMMIT and the global handler turns it into 409 (nothing is written)."""
    slots, teachers = seed_school(pg_sessionmaker, teachers=3)
    p2, odd = monday_p2_and_odd_tuesday_slot(clean_db)
    insert_legacy(clean_db, [post_row(MONDAY, odd, teachers[2])])
    created = pg_client.post('/absences', headers=admin_headers, json=absence_payload(MONDAY, p2, teachers[0])).json()
    monkeypatch.setattr('app.routers.absences.overlapping_commitments', lambda *args, **kwargs: [])
    forced = pg_client.patch(f"/absences/{created['id']}/force-assign", headers=admin_headers, json={'substitute_id': teachers[2]})
    assert forced.status_code == 409 and forced.json()['code'] == 'ex_teacher_real_time'
    with clean_db.connect() as conn:
        assert conn.execute(text('SELECT substitute_teacher_id FROM absences WHERE id = :id'), {'id': created['id']}).scalar() is None

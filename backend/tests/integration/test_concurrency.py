"""Row locks and concurrent writers on PostgreSQL."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError

from app.models import Absence, HallwayDuty
from app.services import assign_substitute, ensure_hallway_duties_for_date, lock_loads, lock_sessions
from app.services.locking import LOAD_LOCK_BASE
from app.services.operations import SYSTEM, Recorder
from .history_helpers import absence, change_absence
from .helpers import seed_school

DAY = date(2099, 9, 7)  # a Monday


def test_candidates_stay_locked_until_the_assigning_transaction_ends(clean_db, pg_sessionmaker):
    """lock_loads() takes the load lock of every candidate (Phase 1C.4): a second transaction
    that would choose among them, or change one, waits until the first one finishes."""
    slots, teachers = seed_school(pg_sessionmaker, teachers=2)
    with pg_sessionmaker() as first:
        absence = Absence(date=DAY, timeslot_id=slots['Monday'], absent_teacher_id=teachers[0], class_group_id=1, classroom_id=1, task_left='x', source='MANUAL')
        first.add(absence); first.flush()
        lock_loads(first, [(DAY, slots['Monday'])])
        assert assign_substitute(first, Recorder(first, 'AUTO_ASSIGN', SYSTEM), absence) == teachers[1]

        with pg_sessionmaker() as second:
            second.execute(text("SET LOCAL lock_timeout = '200ms'"))
            with pytest.raises(OperationalError, match='lock'):
                second.execute(text('SELECT pg_advisory_xact_lock(:k)'), {'k': LOAD_LOCK_BASE + teachers[1]})
            second.rollback()
        first.rollback()


def test_concurrent_absences_never_double_book_a_substitute(pg_client, admin_headers, pg_sessionmaker):
    """Several absences registered at the same time for the same session all succeed and
    end with distinct substitutes (before the per-session lock this deadlocked or failed
    on uq_substitute_per_slot)."""
    slots, teachers = seed_school(pg_sessionmaker, teachers=10)
    absent = teachers[:5]
    barrier = threading.Barrier(len(absent))

    def register(teacher_id):
        barrier.wait()
        return pg_client.post('/absences', headers=admin_headers, json={'date': str(DAY), 'timeslot_id': slots['Monday'], 'absent_teacher_id': teacher_id,
                                                                        'class_group': 'PgG', 'classroom': 'PgR', 'task_left': f'task {teacher_id}'})

    with ThreadPoolExecutor(max_workers=len(absent)) as pool:
        responses = list(pool.map(register, absent))

    statuses = [r.status_code for r in responses]
    with pg_sessionmaker() as db:
        rows = db.scalars(select(Absence).where(Absence.date == DAY)).all()
    substitutes = [r.substitute_teacher_id for r in rows if r.substitute_teacher_id is not None]
    assert len(substitutes) == len(set(substitutes)), 'a teacher was booked twice in the same session'
    assert not set(substitutes) & set(absent), 'an absent teacher was assigned as substitute'
    assert statuses == [201] * len(absent), statuses
    assert len(rows) == len(absent) and len(substitutes) == len(absent)


def test_concurrent_roster_generation_creates_each_post_once(clean_db, pg_sessionmaker):
    slots, _ = seed_school(pg_sessionmaker, teachers=8)
    barrier = threading.Barrier(4)
    errors = []

    def generate():
        barrier.wait()
        with pg_sessionmaker() as db:
            try:
                lock_sessions(db, (DAY, slots['Monday'])); lock_loads(db, [(DAY, slots['Monday'])])
                ensure_hallway_duties_for_date(db, Recorder(db, 'HALLWAY_GENERATE', SYSTEM), DAY); db.commit()
            except Exception as error:  # recorded, asserted below
                db.rollback(); errors.append(repr(error))

    threads = [threading.Thread(target=generate) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    with pg_sessionmaker() as db:
        posts = db.execute(select(HallwayDuty.timeslot_id, HallwayDuty.post, func.count()).where(HallwayDuty.date == DAY).group_by(HallwayDuty.timeslot_id, HallwayDuty.post)).all()
        staffed = db.scalars(select(HallwayDuty.teacher_id).where(HallwayDuty.date == DAY, HallwayDuty.teacher_id.is_not(None))).all()
    assert len(posts) == 3 and all(count == 1 for *_, count in posts)
    assert len(staffed) == len(set(staffed)), 'a teacher holds two corridor posts in the same session'
    print(f'\nconcurrent generation errors: {errors}')


@pytest.mark.parametrize('moved', ['date', 'session'])
@pytest.mark.parametrize('flow', ['delete', 'force-assign', 'put'])
def test_an_absence_moved_before_the_lock_is_obtained_answers_409(pg_client, admin_headers, pg_sessionmaker, app_sessionmaker, clean_db, monkeypatch, flow, moved):
    """AUD-03. Deterministic, without waiting on time: the test holds the locks of the old
    and new sessions with the move still uncommitted; the request reads the old date (it
    signals it right before asking for the lock) and only then is the move committed."""
    slots, teachers = seed_school(pg_sessionmaker, teachers=3)
    with clean_db.begin() as conn:
        second = conn.execute(text("INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Monday',2,'09:20','10:15') RETURNING id")).scalar()
    with pg_sessionmaker() as db:
        absence_id = absence(db.connection(), DAY, slots['Monday'], teachers[0], task='original'); db.commit()
    old = (DAY, slots['Monday'])
    new = (date(2099, 9, 14), slots['Monday']) if moved == 'date' else (DAY, second)

    has_read = threading.Event()

    def signalling_lock(db, *sessions):
        has_read.set()
        lock_sessions(db, *sessions)

    monkeypatch.setattr('app.routers.absences.lock_sessions', signalling_lock)
    url = f'/absences/{absence_id}'

    def request():
        if flow == 'delete': return pg_client.delete(url, headers=admin_headers)
        if flow == 'force-assign': return pg_client.patch(f'{url}/force-assign', headers=admin_headers, json={'substitute_id': teachers[2]})
        return pg_client.put(url, headers=admin_headers, json={'date': str(DAY), 'timeslot_id': slots['Monday'], 'class_group': 'PgG', 'classroom': 'PgR',
                                                               'task_left': 'edited', 'observations': None, 'substitute_id': teachers[2]})

    with ThreadPoolExecutor(max_workers=1) as pool:
        with app_sessionmaker() as other:  # closed (rolled back) before the pool waits, so a failure cannot hang
            lock_sessions(other, old, new)
            change_absence(other.connection(), absence_id, date=new[0], timeslot_id=new[1])
            pending = pool.submit(request)
            assert has_read.wait(timeout=30), 'the request never reached the lock'
            other.commit()
        response = pending.result(timeout=30)

    assert response.status_code == 409, response.text
    assert response.json()['code'] == 'absence_moved_concurrently'
    with clean_db.connect() as conn:  # only the other transaction's change is stored
        row = conn.execute(text('SELECT date, timeslot_id, substitute_teacher_id, task_left FROM absences WHERE id = :id'), {'id': absence_id}).one()
        assert tuple(row) == (*new, None, 'original')
        assert conn.execute(text('SELECT (SELECT count(*) FROM duty_assignments) + (SELECT count(*) FROM hallway_posts)')).scalar() == 0

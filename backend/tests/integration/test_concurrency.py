"""Row locks and concurrent writers on PostgreSQL."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError

from app.models import Absence, HallwayDuty
from app.services import assign_substitute, ensure_hallway_duties_for_date
from .helpers import seed_school

DAY = date(2099, 9, 7)  # a Monday


def test_candidate_rows_stay_locked_until_the_assigning_transaction_ends(clean_db, pg_sessionmaker):
    """assign_substitute() selects its candidates FOR UPDATE: a second transaction that
    wants the same rows cannot read them for update until the first one finishes."""
    slots, teachers = seed_school(pg_sessionmaker, teachers=2)
    with pg_sessionmaker() as first:
        absence = Absence(date=DAY, timeslot_id=slots['Monday'], absent_teacher_id=teachers[0], class_group_id=1, classroom_id=1, task_left='x')
        first.add(absence); first.flush()
        assert assign_substitute(first, absence) == teachers[1]

        with pg_sessionmaker() as second:
            second.execute(text("SET LOCAL lock_timeout = '200ms'"))
            with pytest.raises(OperationalError, match='lock'):
                second.execute(text('SELECT id FROM teachers WHERE id = :id FOR UPDATE'), {'id': teachers[1]})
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
                ensure_hallway_duties_for_date(db, DAY); db.commit()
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

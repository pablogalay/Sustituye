"""Database constraints enforced by PostgreSQL itself (not only by application code)."""
from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import Availability
from .helpers import seed_school
from .history_helpers import absence, assign, operation, post

DAY = date(2099, 9, 7)  # a Monday


def test_a_substitute_cannot_cover_two_absences_in_the_same_session(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    with clean_db.connect() as conn:
        first, second = (absence(conn, DAY, slots['Monday'], t) for t in teachers[:2])
        assign(conn, operation(conn), teachers[2], absence_id=first)
        with pytest.raises(IntegrityError, match='uq_substitute_per_slot'):
            assign(conn, operation(conn), teachers[2], absence_id=second)  # refused by the column projected from it


def test_any_number_of_pending_absences_may_share_a_session(clean_db, pg_sessionmaker):
    """NULL substitutes are distinct for the unique constraint in PostgreSQL."""
    slots, teachers = seed_school(pg_sessionmaker)
    with clean_db.begin() as conn:
        for t in teachers[:3]: absence(conn, DAY, slots['Monday'], t)


def test_a_corridor_post_exists_once_per_session(clean_db, pg_sessionmaker):
    slots, _ = seed_school(pg_sessionmaker)
    with clean_db.connect() as conn:
        post(conn, DAY, slots['Monday'])
        with pytest.raises(IntegrityError, match='uq_hallway_duty_post'):
            post(conn, DAY, slots['Monday'])


def test_availability_is_unique_per_teacher_and_session(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    with pg_sessionmaker() as db:
        db.add(Availability(teacher_id=teachers[0], timeslot_id=slots['Monday'], duty_type='SUPPORT'))
        with pytest.raises(IntegrityError):
            db.commit()


def test_absences_reference_existing_sessions(clean_db, pg_sessionmaker):
    _, teachers = seed_school(pg_sessionmaker)
    with clean_db.connect() as conn:
        with pytest.raises(IntegrityError):
            absence(conn, DAY, 999, teachers[0])

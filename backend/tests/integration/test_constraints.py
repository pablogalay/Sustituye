"""Database constraints enforced by PostgreSQL itself (not only by application code)."""
from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import Absence, Availability, HallwayDuty
from .helpers import seed_school

DAY = date(2099, 9, 7)  # a Monday


def test_a_substitute_cannot_cover_two_absences_in_the_same_session(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    with pg_sessionmaker() as db:
        db.add(Absence(date=DAY, timeslot_id=slots['Monday'], absent_teacher_id=teachers[0], class_group_id=1, classroom_id=1, task_left='x', substitute_teacher_id=teachers[2]))
        db.add(Absence(date=DAY, timeslot_id=slots['Monday'], absent_teacher_id=teachers[1], class_group_id=1, classroom_id=1, task_left='y', substitute_teacher_id=teachers[2]))
        with pytest.raises(IntegrityError, match='uq_substitute_per_slot'):
            db.commit()


def test_any_number_of_pending_absences_may_share_a_session(clean_db, pg_sessionmaker):
    """NULL substitutes are distinct for the unique constraint in PostgreSQL."""
    slots, teachers = seed_school(pg_sessionmaker)
    with pg_sessionmaker() as db:
        db.add_all([Absence(date=DAY, timeslot_id=slots['Monday'], absent_teacher_id=t, class_group_id=1, classroom_id=1, task_left='x') for t in teachers[:3]])
        db.commit()


def test_a_corridor_post_exists_once_per_session(clean_db, pg_sessionmaker):
    slots, _ = seed_school(pg_sessionmaker)
    with pg_sessionmaker() as db:
        db.add_all([HallwayDuty(date=DAY, timeslot_id=slots['Monday'], post='GROUND'), HallwayDuty(date=DAY, timeslot_id=slots['Monday'], post='GROUND')])
        with pytest.raises(IntegrityError, match='uq_hallway_duty_post'):
            db.commit()


def test_availability_is_unique_per_teacher_and_session(clean_db, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    with pg_sessionmaker() as db:
        db.add(Availability(teacher_id=teachers[0], timeslot_id=slots['Monday'], duty_type='SUPPORT'))
        with pytest.raises(IntegrityError):
            db.commit()


def test_absences_reference_existing_sessions(clean_db, pg_sessionmaker):
    _, teachers = seed_school(pg_sessionmaker)
    with pg_sessionmaker() as db:
        db.add(Absence(date=DAY, timeslot_id=999, absent_teacher_id=teachers[0], class_group_id=1, classroom_id=1, task_left='x'))
        with pytest.raises(IntegrityError):
            db.commit()

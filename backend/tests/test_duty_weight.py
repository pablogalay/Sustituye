"""Tests for the per-teacher duty_weight used to balance guard duties (substitutions and
corridor posts) fairly when some teachers work part-time. Instead of a flat +1 per duty,
the load counters increase by the assigned teacher's duty_weight, so a part-time teacher
configured above 1 accumulates load faster per duty and is chosen less often than a
full-time colleague with the same number of actual duties."""
from datetime import date, time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Absence, Availability, HallwayDuty, Teacher, TimeSlot
from app.services import assign_hallway_duties, assign_substitute, commitments
from sqlite_school import balance, cover, load_of, open_year, recorder

MONDAY = date(2026, 9, 7)


@pytest.fixture()
def db():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    open_year(session)
    yield session
    session.close()


def make_slot(db):
    slot = TimeSlot(weekday='Monday', period_number=1, start_time=time(8), end_time=time(9))
    db.add(slot)
    db.flush()
    return slot


def absence_for(db, slot, absent_id, day=MONDAY):
    x = Absence(date=day, timeslot_id=slot.id, absent_teacher_id=absent_id, class_group_id=1, classroom_id=1, task_left='x')
    db.add(x)
    db.flush()
    return x


# --- default weight preserves the previous +1 behaviour ----------------------


def test_default_duty_weight_is_one(db):
    teacher = Teacher(first_name='A', last_name='A', email='a@x.test')
    db.add(teacher)
    db.flush()
    assert teacher.duty_weight == 1.0


# --- assign_substitute increments by the chosen teacher's weight -------------


def test_assignment_counter_increases_by_the_teachers_duty_weight(db):
    slot = make_slot(db)
    absent = Teacher(first_name='Absent', last_name='One', email='absent@x.test')
    part_time = Teacher(first_name='Part', last_name='Time', email='part@x.test', duty_weight=1.5)
    db.add_all([absent, part_time])
    db.flush()
    db.add(Availability(teacher_id=part_time.id, timeslot_id=slot.id, duty_type='GUARD'))
    db.commit()

    absence = absence_for(db, slot, absent.id)
    assert assign_substitute(db, recorder(db), absence) == part_time.id

    assert load_of(db, part_time.id, slot.id) == 1.5


def test_full_time_teacher_still_counts_as_one(db):
    slot = make_slot(db)
    absent = Teacher(first_name='Absent', last_name='One', email='absent2@x.test')
    full_time = Teacher(first_name='Full', last_name='Time', email='full@x.test')
    db.add_all([absent, full_time])
    db.flush()
    db.add(Availability(teacher_id=full_time.id, timeslot_id=slot.id, duty_type='GUARD'))
    db.commit()

    absence = absence_for(db, slot, absent.id)
    assign_substitute(db, recorder(db), absence)

    assert load_of(db, full_time.id, slot.id) == 1.0


def test_part_timer_with_same_duty_count_is_deprioritized_over_full_timer(db):
    """Both teachers have covered this slot twice before; the part-time teacher's counter
    (2 x 1.5) is now higher than the full-timer's (2 x 1.0), so the next pick goes to the
    full-timer even though they have done the exact same number of real duties so far."""
    slot = make_slot(db)
    absent = Teacher(first_name='Absent', last_name='One', email='absent3@x.test')
    part_time = Teacher(first_name='Part', last_name='Time', email='pt@x.test', duty_weight=1.5)
    full_time = Teacher(first_name='Full', last_name='Time', email='ft@x.test')
    db.add_all([absent, part_time, full_time])
    db.flush()
    db.add_all([
        Availability(teacher_id=part_time.id, timeslot_id=slot.id, duty_type='GUARD'),
        Availability(teacher_id=full_time.id, timeslot_id=slot.id, duty_type='GUARD'),
    ])
    balance(db, part_time.id, slot.id, 3.0)  # 2 duties x 1.5
    cover(db, absence_for(db, slot, absent.id, date(2026, 9, 14)), full_time.id)  # 2 duties x 1.0
    cover(db, absence_for(db, slot, absent.id, date(2026, 9, 21)), full_time.id)
    db.commit()

    absence = absence_for(db, slot, absent.id)
    assert assign_substitute(db, recorder(db), absence) == full_time.id


# --- releasing an assignment undoes exactly the weight it added ---------------


def test_releasing_an_assignment_subtracts_the_weight_it_was_made_with(db):
    """The weight is the assignment's own, even if the teacher's has changed since."""
    slot = make_slot(db)
    teacher = Teacher(first_name='Part', last_name='Time', email='release@x.test', duty_weight=1.5)
    db.add(teacher)
    db.flush()
    held = cover(db, absence_for(db, slot, 99), teacher.id, weight=1.5)
    cover(db, absence_for(db, slot, 98, date(2026, 9, 14)), teacher.id, weight=1.5)
    teacher.duty_weight = 2.0
    db.flush()
    assert load_of(db, teacher.id, slot.id) == 3.0

    commitments.release(db, recorder(db), [held], 'TEACHER_ABSENT')

    assert load_of(db, teacher.id, slot.id) == 1.5


# --- hallway duty load is weighted the same way -------------------------------


def test_hallway_duty_records_the_assigned_teachers_weight(db):
    slot = make_slot(db)
    teacher = Teacher(first_name='Part', last_name='Time', email='hallway@x.test', duty_weight=1.5)
    db.add(teacher)
    db.flush()
    db.add(Availability(teacher_id=teacher.id, timeslot_id=slot.id, duty_type='GUARD'))
    db.commit()

    duties = assign_hallway_duties(db, recorder(db), MONDAY, slot.id)

    ground = next(d for d in duties if d.post == 'GROUND')
    assert ground.teacher_id == teacher.id
    assert ground.weight == 1.5


def test_part_timer_with_same_corridor_duty_count_is_deprioritized(db):
    """Both teachers have already covered two corridor posts (recorded with their own
    weight); the part-timer's weighted total is higher, so the next open post goes to the
    full-timer despite an equal number of real corridor duties so far."""
    slot = make_slot(db)
    other_slot = TimeSlot(weekday='Monday', period_number=2, start_time=time(9), end_time=time(10))
    db.add(other_slot)
    db.flush()
    part_time = Teacher(first_name='Part', last_name='Time', email='pt2@x.test', duty_weight=1.5)
    full_time = Teacher(first_name='Full', last_name='Time', email='ft2@x.test')
    db.add_all([part_time, full_time])
    db.flush()
    db.add_all([
        Availability(teacher_id=part_time.id, timeslot_id=slot.id, duty_type='GUARD'),
        Availability(teacher_id=full_time.id, timeslot_id=slot.id, duty_type='GUARD'),
    ])
    # Two prior corridor duties each, on other dates and another slot so they don't collide
    # with this session's own posts.
    for teacher, day in ((part_time, 14), (part_time, 21), (full_time, 28), (full_time, 7)):
        post = HallwayDuty(date=date(2026, 9, day), timeslot_id=other_slot.id, post='GROUND')
        db.add(post)
        db.flush()
        cover(db, post, teacher.id, weight=teacher.duty_weight)
    db.commit()

    duties = assign_hallway_duties(db, recorder(db), MONDAY, slot.id)

    ground = next(d for d in duties if d.post == 'GROUND')
    assert ground.teacher_id == full_time.id

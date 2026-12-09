"""Small data builders shared by the PostgreSQL integration tests."""
from datetime import time
from app.models import Availability, ClassGroup, Classroom, Teacher, TimeSlot

WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')


def seed_school(session_factory, teachers=6, duty_type='GUARD'):
    """Five weekdays with one session each and ``teachers`` active teachers available
    for guard duty in every session. Returns (slot ids by weekday, teacher ids)."""
    with session_factory() as db:
        slots = [TimeSlot(weekday=day, period_number=1, start_time=time(8, 25), end_time=time(9, 20)) for day in WEEKDAYS]
        people = [Teacher(first_name=f'Pg{i}', last_name=f'Teacher{i:02}', email=f'pg{i}@x.test', active=True) for i in range(1, teachers + 1)]
        db.add_all(slots + people + [ClassGroup(name='PgG'), Classroom(name='PgR')])
        db.flush()
        db.add_all([Availability(teacher_id=t.id, timeslot_id=s.id, duty_type=duty_type) for t in people for s in slots])
        db.commit()
        return {s.weekday: s.id for s in slots}, [t.id for t in people]

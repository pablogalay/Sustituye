"""Small data builders shared by the PostgreSQL integration tests."""
from datetime import date, time
from app.core.clock import now_utc
from app.models import AcademicYear, Availability, ClassGroup, Classroom, Teacher, TimeSlot

WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')


def seed_school(session_factory, teachers=6, duty_type='GUARD'):
    """Five weekdays with one session each and ``teachers`` active teachers available
    for guard duty in every session, in the academic year 2099/2100. Returns (slot ids by weekday, teacher ids)."""
    with session_factory() as db:
        slots = [TimeSlot(weekday=day, period_number=1, start_time=time(8, 25), end_time=time(9, 20)) for day in WEEKDAYS]
        people = [Teacher(first_name=f'Pg{i}', last_name=f'Teacher{i:02}', email=f'pg{i}@x.test', active=True) for i in range(1, teachers + 1)]
        db.add(AcademicYear(code='2099-2100', name='Curso 2099-2100', starts_on=date(2099, 9, 1), ends_on=date(2100, 8, 31), status='ACTIVE', is_legacy=False, activated_at=now_utc()))
        db.add_all(slots + people + [ClassGroup(name='PgG'), Classroom(name='PgR')])
        db.flush()
        db.add_all([Availability(teacher_id=t.id, timeslot_id=s.id, duty_type=duty_type) for t in people for s in slots])
        db.commit()
        return {s.weekday: s.id for s in slots}, [t.id for t in people]

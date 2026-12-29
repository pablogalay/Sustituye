"""Service ``commitments`` (Phase 1C.2, design 2.1 to 2.4) on SQLite, where the projection of
the old columns is done in Python. The same service on PostgreSQL:
integration/test_projection_pg.py, test_history_compat.py and test_writes_concurrency_pg.py."""
import os
os.environ.setdefault('JWT_SECRET', 'test-secret')

from datetime import date, datetime, time, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Absence, AcademicYear, DutyAssignment, HallwayDuty, Operation, RecordChange, TimeSlot
from app.services import commitments, sessions
from app.services.operations import SYSTEM, Actor, Recorder

DAY = date(2099, 9, 7)


@pytest.fixture()
def db():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)() as session:
        session.add_all([AcademicYear(id=1, code='2099-2100', name='x', starts_on=date(2099, 9, 1), ends_on=date(2100, 8, 31), status='ACTIVE'),
                         TimeSlot(id=1, weekday='Monday', period_number=1, start_time=time(8, 25), end_time=time(9, 20)),
                         TimeSlot(id=2, weekday='Monday', period_number=2, start_time=time(9, 20), end_time=time(10, 15)),
                         TimeSlot(id=3, weekday='Tuesday', period_number=1, start_time=time(9, 0), end_time=time(9, 55))])
        session.commit()
        yield session


def need(db, day=DAY, slot=1, absent=1):
    item = Absence(date=day, timeslot_id=slot, absent_teacher_id=absent, class_group_id=1, classroom_id=1, task_left='x', status='ACTIVE', source='MANUAL')
    db.add(item); db.flush()
    return item


def corridor(db, slot=1, post='GROUND'):
    item = HallwayDuty(date=DAY, timeslot_id=slot, post=post, status='ACTIVE', source='GENERATED')
    db.add(item); db.flush()
    return item


def cover(db, item, teacher, recorder=None, mode='AUTO', weight=1.0, **more):
    return commitments.open_assignment(db, recorder or Recorder(db, 'AUTO_ASSIGN', SYSTEM), item, teacher, mode=mode, availability_type='GUARD', weight=weight, **more)


def test_opening_copies_the_need_and_projects_the_teacher(db):
    absence, post = need(db), corridor(db, slot=2)
    held, guard = cover(db, absence, 2), cover(db, post, 3, weight=1.5)
    assert (held.academic_year_id, held.session_date, held.timeslot_id, held.session_start, held.session_end) == (1, DAY, 1, time(8, 25), time(9, 20))
    assert held.activity_type == 'SUBSTITUTION' and guard.activity_type == 'HALLWAY'
    assert held.assigned_at.replace(tzinfo=None) == db.get(Operation, held.opened_operation_id).occurred_at.replace(tzinfo=None)  # SQLite drops the zone
    assert absence.substitute_teacher_id == 2 and (post.teacher_id, post.weight) == (3, 1.5)
    assert commitments.assignment_of(db, absence) is held and commitments.assignment_of(db, need(db, absent=4)) is None


def test_a_date_without_academic_year_is_refused(db):
    with pytest.raises(commitments.NoAcademicYear) as error: cover(db, need(db, day=date(2110, 9, 8)), 2)
    assert (error.value.status, error.value.code) == (422, 'no_academic_year')


def test_everything_overlapping_in_real_time_is_released_and_nothing_else(db):
    """The Tuesday session 09:00-09:55 stored on this Monday overlaps both others (old data)."""
    first, second, odd = need(db, slot=1), need(db, slot=2, absent=4), need(db, slot=3, absent=5)
    a, b, other = cover(db, first, 2), cover(db, second, 3), cover(db, odd, 2)
    recorder = Recorder(db, 'ABSENCE_CREATE', Actor('ADMIN'))
    assert commitments.make_teacher_available_for(db, recorder, 2, DAY, 2, 'TEACHER_ABSENT') == [other]
    assert (other.status, other.end_reason, other.closed_operation_id) == ('RELEASED', 'TEACHER_ABSENT', recorder.id) and odd.substitute_teacher_id is None
    assert a.status == b.status == 'ASSIGNED' and first.substitute_teacher_id == 2
    replaced = cover(db, odd, 6, mode='CASCADE', replaces=other)
    assert replaced.replaces_assignment_id == other.id and odd.substitute_teacher_id == 6


def test_nothing_to_release_writes_no_operation(db):
    recorder = Recorder(db, 'ABSENCE_CREATE', Actor('ADMIN'))
    assert commitments.make_teacher_available_for(db, recorder, 2, DAY, 1, 'TEACHER_ABSENT') == [] and recorder.used is False


@pytest.mark.parametrize('why', ['LEGACY', 'COMPLETED', 'ENDED'])
def test_what_requires_an_administrator_blocks_everything(db, monkeypatch, why):
    """Teacher 2 holds one releasable and one blocking assignment: none of them is touched."""
    free = cover(db, need(db, slot=1), 2)
    blocked = cover(db, need(db, slot=3, absent=5), 2)
    if why == 'LEGACY': blocked.mode = 'LEGACY'
    elif why == 'COMPLETED': blocked.status, blocked.completion_evidence, blocked.end_reason, blocked.closed_operation_id, blocked.closed_at = (
        'COMPLETED', 'SESSION_ENDED', 'SESSION_ENDED', blocked.opened_operation_id, blocked.assigned_at)
    else: monkeypatch.setattr(sessions, 'now_utc', lambda: datetime(2099, 9, 7, 7, 55, tzinfo=timezone.utc))  # 09:55 in Madrid
    db.flush()
    recorder = Recorder(db, 'ABSENCE_CREATE', Actor('ADMIN'))
    with pytest.raises(commitments.CommitmentRequiresAdmin) as error:
        commitments.make_teacher_available_for(db, recorder, 2, DAY, 1, 'TEACHER_ABSENT')
    assert (error.value.status, error.value.code) == (409, 'COMMITMENT_REQUIRES_ADMIN')
    assert error.value.ids == {'assignment_ids': [free.id, blocked.id] if why == 'ENDED' else [blocked.id]}
    assert free.status == 'ASSIGNED' and recorder.used is False


@pytest.mark.parametrize('instant, ended', [(datetime(2099, 9, 7, 7, 19, 59, tzinfo=timezone.utc), False), (datetime(2099, 9, 7, 7, 20, tzinfo=timezone.utc), True)])
def test_a_session_ends_at_its_end_time_in_madrid(instant, ended):
    assert sessions.session_ended(DAY, time(9, 20), instant) is ended


def test_cancelling_a_need_closes_its_assignment_and_leaves_one_record(db):
    item = need(db); held = cover(db, item, 2)
    recorder = Recorder(db, 'ABSENCE_CANCEL', Actor('ADMIN'))
    assert commitments.cancel_need(db, recorder, item) is held
    assert (held.status, held.end_reason) == ('CANCELLED', 'NEED_CANCELLED') and item.substitute_teacher_id is None
    assert (item.status, item.cancelled_operation_id) == ('CANCELLED', recorder.id)
    [change] = db.scalars(select(RecordChange)).all()
    assert (change.operation_id, change.action, change.before['status'], change.after['status']) == (recorder.id, 'CANCEL', 'ACTIVE', 'CANCELLED')


def test_an_ended_or_legacy_need_is_not_cancelled(db):
    old = need(db, day=date(2020, 9, 7))
    with pytest.raises(commitments.SessionEnded): commitments.cancel_need(db, Recorder(db, 'ABSENCE_CANCEL', Actor('ADMIN')), old)
    item = need(db); cover(db, item, 2).mode = 'LEGACY'
    with pytest.raises(commitments.CommitmentRequiresAdmin): commitments.cancel_need(db, Recorder(db, 'ABSENCE_CANCEL', Actor('ADMIN')), item)
    assert old.status == item.status == 'ACTIVE' and db.scalars(select(RecordChange)).all() == []


def test_the_pending_commitments_of_a_teacher_leave_out_ended_sessions(db):
    held = cover(db, need(db), 2)
    db.add(DutyAssignment(academic_year_id=1, activity_type='SUBSTITUTION', absence_id=99, session_date=date(2020, 9, 7), timeslot_id=1, session_start=time(8, 25),
                          session_end=time(9, 20), teacher_id=2, mode='LEGACY', status='ASSIGNED', opened_operation_id=1))
    assert commitments.pending_commitments(db, 2) == [held]

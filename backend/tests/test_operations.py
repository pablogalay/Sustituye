"""Services ``operations`` and ``load`` (Phase 1C.2, design 1.4, 1.8 and 7.3) on SQLite."""
import os
os.environ.setdefault('JWT_SECRET', 'test-secret')

from datetime import date, time

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Absence, DutyAssignment, LoadAdjustment, Operation, RecordChange
from app.services import load
from app.services.operations import ADMIN_USER_LABEL_LENGTH, Actor, Recorder, actor_of, snapshot


@pytest.fixture()
def db():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)() as session: yield session


def test_an_operation_is_written_only_when_something_uses_it(db):
    recorder = Recorder(db, 'HALLWAY_GENERATE', Actor('SCHEDULER'))
    assert recorder.used is False and db.scalars(select(Operation)).all() == []
    first = recorder.id
    assert recorder.id == first and recorder.used is True
    [stored] = db.scalars(select(Operation)).all()
    assert (stored.id, stored.kind, stored.actor_type, stored.actor_teacher_id) == (first, 'HALLWAY_GENERATE', 'SCHEDULER', None)
    assert stored.occurred_at is not None


def test_the_actor_comes_from_the_token_without_storing_the_address():
    teacher = actor_of({'role': 'teacher', 'teacher_id': 7, 'sub': 'someone@x.test'})
    assert (teacher.type, teacher.teacher_id, teacher.label) == ('TEACHER', 7, None)
    admin = actor_of({'role': 'admin', 'sub': 'boss@x.test'})
    assert admin.type == 'ADMIN' and admin.teacher_id is None
    assert admin.label.startswith('ADMIN:') and len(admin.label) == ADMIN_USER_LABEL_LENGTH and 'boss' not in admin.label


def test_a_correction_without_a_reason_is_refused_before_writing(db):
    for reason in (None, '', '   '):
        with pytest.raises(ValueError): Recorder(db, 'CORRECTION', Actor('ADMIN'), reason=reason)


def absence(**changes):
    values = dict(date=date(2099, 9, 7), timeslot_id=1, absent_teacher_id=1, class_group_id=1, classroom_id=1, task_left='x', observations=None)
    return Absence(**{**values, **changes})


def test_changes_are_recorded_with_the_state_before_and_after(db):
    item = absence(); db.add(item); db.flush()
    recorder = Recorder(db, 'ABSENCE_UPDATE', Actor('ADMIN'))
    created = snapshot(item)
    assert set(created) == {'date', 'timeslot_id', 'absent_teacher_id', 'class_group_id', 'classroom_id', 'task_left', 'observations', 'status'}
    assert created['date'] == '2099-09-07' and 'substitute_teacher_id' not in created  # projected: not part of the need
    recorder.created(item)
    before = snapshot(item)
    assert recorder.changed(item, 'UPDATE', before) is False  # nothing changed: nothing recorded
    item.task_left = 'y'; db.flush()
    assert recorder.changed(item, 'UPDATE', before) is True
    rows = db.execute(select(RecordChange.action, RecordChange.entity_type, RecordChange.entity_id, RecordChange.before, RecordChange.after).order_by(RecordChange.id)).all()
    assert [r[:3] for r in rows] == [('CREATE', 'ABSENCE', item.id), ('UPDATE', 'ABSENCE', item.id)]
    assert rows[0].before is None and rows[1].before['task_left'] == 'x' and rows[1].after['task_left'] == 'y'


def assignment(teacher, **changes):
    values = dict(academic_year_id=1, activity_type='SUBSTITUTION', absence_id=1, session_date=date(2099, 9, 7), timeslot_id=1, session_start=time(8),
                  session_end=time(9), teacher_id=teacher, mode='AUTO', availability_type='GUARD', weight=1.0, status='ASSIGNED', opened_operation_id=1)
    return DutyAssignment(**{**values, **changes})


def test_the_load_is_read_from_the_view(db):
    db.add_all([assignment(1, weight=1.5), assignment(1, status='COMPLETED'), assignment(1, status='RELEASED'), assignment(1, mode='LEGACY', weight=None),
                assignment(1, timeslot_id=2), assignment(2, activity_type='HALLWAY', absence_id=None, hallway_post_id=1, weight=2.0),
                LoadAdjustment(academic_year_id=1, teacher_id=2, activity_type='SUBSTITUTION', timeslot_id=1, amount=4.0, kind='LEGACY_OPENING_BALANCE', operation_id=1)])
    assert load.substitution_loads(db, 1, [1, 2, 3]) == {1: 2.5, 2: 4.0}  # not flushed by the caller: the service does it
    assert load.substitution_loads(db, 1, []) == {}
    assert load.hallway_loads(db, [1, 2]) == {2: 2.0}
    assert {(r.teacher_id, r.activity_type, r.timeslot_id): r.load for r in load.all_loads(db)} == {
        (1, 'SUBSTITUTION', 1): 2.5, (1, 'SUBSTITUTION', 2): 1.0, (2, 'SUBSTITUTION', 1): 4.0, (2, 'HALLWAY', None): 2.0}

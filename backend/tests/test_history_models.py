"""History models on SQLite (the unit-test database): they create cleanly next to the
existing tables, mirror the simple CHECKs, and the guards that refuse destructive legacy
operations only engage once the history has been initialised. The PostgreSQL-only
guarantees (exclusion constraints, triggers, composite FKs) are covered in tests/integration."""
from datetime import date, time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.backup import history_initialised
from app.database import Base
from app.models import AcademicYear, Absence, DutyAssignment, HallwayDuty, HallwayPost, Operation


@pytest.fixture()
def db():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_hallway_model_maps_the_renamed_table_and_keeps_its_old_name():
    assert HallwayDuty.__tablename__ == 'hallway_posts' and HallwayPost is HallwayDuty


def test_new_absence_columns_are_deferred_so_current_responses_do_not_change():
    deferred = {name for name, prop in Absence.__mapper__.column_attrs.items() if prop.deferred}
    assert deferred == {'academic_year_id', 'status', 'source', 'external_ref', 'created_operation_id', 'cancelled_operation_id', 'updated_at', 'replaces_absence_id'}


def test_history_guards_engage_only_once_a_year_exists(db):
    assert history_initialised(db) is False
    db.add(AcademicYear(code='2026-2027', name='Curso 2026/27', starts_on=date(2026, 9, 1), ends_on=date(2027, 8, 31), status='ACTIVE'))
    db.commit()
    assert history_initialised(db) is True


def test_assignment_requires_the_need_matching_its_activity(db):
    db.add(Operation(kind='AUTO_ASSIGN', actor_type='SYSTEM'))
    db.flush()
    db.add(DutyAssignment(academic_year_id=1, activity_type='HALLWAY', absence_id=1, session_date=date(2026, 10, 5), timeslot_id=1,
                          session_start=time(8, 25), session_end=time(9, 20),  # PostgreSQL copies them by trigger (014); SQLite has none
                          teacher_id=1, mode='AUTO', status='ASSIGNED', opened_operation_id=1))
    with pytest.raises(IntegrityError, match='ck_duty_assignments_need'):
        db.flush()

"""Transactions behave atomically on PostgreSQL: a failure in the middle of a write
endpoint leaves no partial changes, and GETs commit nothing."""
from datetime import date

import pytest
from sqlalchemy import func, select

from app.models import Absence, AssignmentStatistic, HallwayDuty
from .helpers import seed_school

DAY = date(2099, 9, 7)  # a Monday


def _absence(client, headers, slot, absent, **extra):
    payload = {'date': str(DAY), 'timeslot_id': slot, 'absent_teacher_id': absent, 'class_group': 'PgG', 'classroom': 'PgR', 'task_left': 'x', **extra}
    return client.post('/absences', headers=headers, json=payload)


def test_absence_registration_assigns_and_staffs_corridors(pg_client, admin_headers, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker)
    response = _absence(pg_client, admin_headers, slots['Monday'], teachers[0])
    assert response.status_code == 201
    substitute = response.json()['substitute_teacher_id']
    assert substitute in teachers[1:]
    with pg_sessionmaker() as db:
        assert db.get(AssignmentStatistic, (substitute, slots['Monday'])).assignment_count == 1.0
        staffed = db.scalars(select(HallwayDuty.teacher_id).where(HallwayDuty.date == DAY)).all()
        assert len(staffed) == 3 and substitute not in staffed and teachers[0] not in staffed


def test_cascade_reassignment_when_the_substitute_becomes_absent(pg_client, admin_headers, pg_sessionmaker):
    slots, teachers = seed_school(pg_sessionmaker, teachers=3)
    first = _absence(pg_client, admin_headers, slots['Monday'], teachers[0]).json()
    covering = first['substitute_teacher_id']
    second = _absence(pg_client, admin_headers, slots['Monday'], covering, task_left='own')
    assert second.status_code == 201
    with pg_sessionmaker() as db:
        moved = db.get(Absence, first['id']).substitute_teacher_id
        assert moved not in (None, covering, teachers[0])
        assert db.get(AssignmentStatistic, (covering, slots['Monday'])).assignment_count == 0.0


def test_failed_admin_edit_rolls_back_everything(pg_client, admin_headers, pg_sessionmaker, monkeypatch):
    slots, teachers = seed_school(pg_sessionmaker)
    created = _absence(pg_client, admin_headers, slots['Monday'], teachers[0]).json()
    with pg_sessionmaker() as db:
        before = (db.get(Absence, created['id']).task_left, db.scalars(select(AssignmentStatistic.assignment_count).order_by(AssignmentStatistic.teacher_id)).all())

    def boom(db, day, timeslot_id): raise RuntimeError('simulated failure')
    monkeypatch.setattr('app.routers.absences.assign_hallway_duties', boom)
    other = next(t for t in teachers[1:] if t != created['substitute_teacher_id'])
    with pytest.raises(RuntimeError):
        pg_client.put(f"/absences/{created['id']}", headers=admin_headers, json={'date': str(DAY), 'timeslot_id': slots['Monday'], 'class_group': 'PgG',
                                                                                  'classroom': 'Other', 'task_left': 'changed', 'substitute_id': other})
    with pg_sessionmaker() as db:
        after = (db.get(Absence, created['id']).task_left, db.scalars(select(AssignmentStatistic.assignment_count).order_by(AssignmentStatistic.teacher_id)).all())
    assert after == before


def test_get_endpoints_do_not_write_on_postgres(pg_client, admin_headers, pg_sessionmaker):
    seed_school(pg_sessionmaker)
    for day in ('2026-09-07', str(DAY)):
        assert pg_client.get('/hallway-duties', headers=admin_headers, params={'day': day}).status_code == 200
    assert pg_client.get('/dashboard', headers=admin_headers).status_code == 200
    with pg_sessionmaker() as db:
        assert db.scalar(select(func.count()).select_from(HallwayDuty)) == 0

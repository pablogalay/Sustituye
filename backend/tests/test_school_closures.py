"""Days without class (Phase 1C.6, migration 017): the routes, and what a closed day refuses."""
from datetime import date

import pytest
from sqlalchemy import select

from app.models import AcademicYear, DutyAssignment, HallwayDuty, Operation, SchoolClosure
from test_history_routes import DAY, admin, available, client, login, register, sessions  # noqa: F401 (fixtures)

TUESDAY = '2099-09-08'


def mark(client, headers, start=DAY, end=None, reason='Festivo local'):
    return client.post('/school-closures', headers=headers, json={'starts_on': start, 'ends_on': end, 'reason': reason})


def kinds(sessions):
    with sessions() as db: return list(db.scalars(select(Operation.kind).order_by(Operation.id)))


def test_a_day_is_marked_once_and_withdrawn_once(client, admin, sessions):
    first = mark(client, admin, reason='  Festivo local ')
    assert first.status_code == 201 and [(x['date'], x['reason']) for x in first.json()] == [(DAY, 'Festivo local')]
    assert mark(client, admin, reason='Otro').json() == first.json() == client.get('/school-closures', headers=admin).json()
    assert kinds(sessions) == ['SCHOOL_CLOSURE_CREATE']  # repeating it wrote nothing
    path = f"/school-closures/{first.json()[0]['id']}"
    assert [client.delete(path, headers=admin).status_code for _ in range(2)] == [204, 204]
    assert client.get('/school-closures', headers=admin).json() == [] and kinds(sessions) == ['SCHOOL_CLOSURE_CREATE', 'SCHOOL_CLOSURE_CANCEL']
    again = mark(client, admin)  # another row: the first one is history
    assert again.status_code == 201 and again.json()[0]['id'] != first.json()[0]['id']
    with sessions() as db: assert [x.cancelled_operation_id for x in db.scalars(select(SchoolClosure).order_by(SchoolClosure.id))] == [2, None]
    assert client.delete('/school-closures/999', headers=admin).status_code == 404


def test_a_range_marks_its_weekdays_in_one_operation(client, admin, sessions):
    mark(client, admin, TUESDAY, reason='Local')
    answer = mark(client, admin, DAY, '2099-09-14', 'Vacaciones')  # Monday to Monday
    assert [x['date'][-2:] for x in answer.json()] == ['07', '08', '09', '10', '11', '14']
    assert [x['reason'] for x in answer.json()][:2] == ['Vacaciones', 'Local'] and len(kinds(sessions)) == 2


@pytest.mark.parametrize('body, status', [
    ({'starts_on': '2099-09-12', 'ends_on': '2099-09-13'}, 422), ({'starts_on': '2020-09-07'}, 409), ({'starts_on': DAY, 'ends_on': '2099-09-04'}, 422),
    ({'starts_on': DAY, 'ends_on': '2100-06-30'}, 422), ({'starts_on': DAY, 'reason': '  '}, 422), ({'starts_on': DAY, 'reason': 'x' * 201}, 422),
    ({'starts_on': '2101-09-05'}, 422)])
def test_what_cannot_be_marked(client, admin, sessions, body, status):
    """A weekend, the past, a range backwards or too long, no reason, and a date without a year."""
    assert client.post('/school-closures', headers=admin, json={'reason': 'Festivo', **body}).status_code == status
    assert kinds(sessions) == []


def test_a_closed_year_admits_no_new_day(client, admin, sessions):
    with sessions() as db: db.scalars(select(AcademicYear)).one().status = 'CLOSED'; db.commit()
    assert mark(client, admin).json()['code'] == 'academic_year_closed'


def test_only_administrators(client, sessions):
    teacher = login(client, 'hist1@x.test', 'password123')
    assert mark(client, teacher).status_code == client.get('/school-closures', headers=teacher).status_code == 403
    assert client.delete('/school-closures/1', headers=teacher).status_code == client.delete(f'/hallway-duties?day={DAY}', headers=teacher).status_code == 403
    assert client.post('/school-closures', json={}).status_code == 401


def test_a_closed_day_refuses_corridors_and_absences(client, admin, sessions):
    available(sessions, 2, 3)
    elsewhere = register(client, admin, day='2099-09-14').json()
    mark(client, admin)
    before = kinds(sessions)
    refused = [client.post(f'/hallway-duties/generate?day={DAY}', headers=admin), register(client, admin),
               client.put(f"/absences/{elsewhere['id']}", headers=admin, json={'date': DAY, 'timeslot_id': 1, 'class_group': 'G', 'classroom': 'R', 'task_left': 'x',
                                                                              'substitute_id': None})]
    assert [(r.status_code, r.json()['code']) for r in refused] == [(422, 'school_closed')] * 3 and 'Festivo local' in refused[0].json()['detail']
    assert kinds(sessions) == before
    roster = client.get(f'/hallway-duties?day={DAY}', headers=login(client, 'hist1@x.test', 'password123')).json()
    assert (roster['closed_reason'], roster['duties'], roster['pending_count']) == ('Festivo local', [], 0)
    assert client.get('/hallway-duties?day=2099-09-14', headers=admin).json()['closed_reason'] is None


def test_a_day_with_activity_is_marked_only_after_cancelling_it(client, admin, sessions):
    available(sessions, 2, 3, 4, 5)
    client.post(f'/hallway-duties/generate?day={DAY}', headers=admin); need = register(client, admin).json()['id']
    answer = mark(client, admin, DAY, '2099-09-11')
    assert answer.status_code == 409 and (answer.json()['code'], answer.json()['days']) == ('day_has_activity', [DAY])
    assert client.get('/school-closures', headers=admin).json() == []  # none of the range
    assert client.delete(f'/hallway-duties?day={DAY}', headers=admin).status_code == 204
    assert mark(client, admin).status_code == 409  # the absence is still in force
    assert client.delete(f'/absences/{need}', headers=admin).status_code == 204
    assert mark(client, admin).status_code == 201
    assert all(row['hallway_total'] == row['total'] == 0 for row in client.get('/statistics', headers=admin).json())


def test_cancelled_corridors_are_shown_as_such_and_never_come_back(client, admin, sessions):
    available(sessions, 2, 3, 4)
    client.post(f'/hallway-duties/generate?day={DAY}', headers=admin)
    before = len(kinds(sessions))
    assert [client.delete(f'/hallway-duties?day={DAY}', headers=admin).status_code for _ in range(2)] == [204, 204]
    assert kinds(sessions)[before:] == ['HALLWAY_CANCEL']  # one for the three, and nothing the second time
    roster = client.post(f'/hallway-duties/generate?day={DAY}', headers=admin).json()
    assert [(x['cancelled'], x['generated'], x['teacher_id']) for x in roster['duties']] == [(True, True, None)] * 3
    with sessions() as db: assert len(db.scalars(select(HallwayDuty)).all()) == 3


def test_once_a_session_has_ended_nobody_is_sent_to_correct_a_duty_for_nothing(client, admin, sessions, monkeypatch):
    available(sessions, 2, 3, 4)
    client.post(f'/hallway-duties/generate?day={DAY}', headers=admin)
    with sessions() as db:
        for duty in db.scalars(select(DutyAssignment)): duty.mode = 'LEGACY'
        db.commit()
    asked = client.delete(f'/hallway-duties?day={DAY}', headers=admin).json()
    assert asked['code'] == 'COMMITMENT_REQUIRES_ADMIN' and asked['assignment_ids']
    monkeypatch.setattr('app.routers.hallway.session_ended', lambda day, end: True)
    answer = client.delete(f'/hallway-duties?day={DAY}', headers=admin)
    assert answer.status_code == 409 and answer.json()['code'] == 'session_ended' and 'assignment_ids' not in answer.json()
    with sessions() as db: assert {x.status for x in db.scalars(select(DutyAssignment))} == {'ASSIGNED'}


def test_corridors_of_the_past_are_not_cancelled(client, admin):
    assert client.delete('/hallway-duties?day=2020-09-07', headers=admin).status_code == 409


def test_the_dashboard_says_that_today_has_no_class(client, admin, sessions, monkeypatch):
    monkeypatch.setattr('app.routers.statistics.today_local', lambda: date(2099, 9, 7))
    assert client.get('/dashboard', headers=admin).json()['closed_reason'] is None
    mark(client, admin)
    body = client.get('/dashboard', headers=admin).json()
    assert (body['closed_reason'], body['hallway_duties'], body['hallway_pending_count']) == ('Festivo local', [], 0)

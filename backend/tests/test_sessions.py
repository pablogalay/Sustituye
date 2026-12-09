"""Phase 1B.1 date/session validation (pure functions; the database guards are covered
by tests/integration/test_temporal_guards.py)."""
from datetime import date, time

import pytest

from app.models import TimeSlot
from app.services.sessions import InvalidSession, session_problem, weekday_name

MONDAY_P1 = TimeSlot(id=14, weekday='Monday', period_number=1, start_time=time(8, 25), end_time=time(9, 20))


@pytest.mark.parametrize('day, expected', [(date(2026, 9, 14), 'Monday'), (date(2026, 9, 15), 'Tuesday'),
                                           (date(2026, 9, 19), 'Saturday'), (date(2026, 9, 20), 'Sunday')])
def test_weekday_name(day, expected):
    assert weekday_name(day) == expected


def test_a_date_on_the_session_weekday_is_valid():
    assert session_problem(date(2026, 9, 14), MONDAY_P1) is None


def test_a_wrong_weekday_is_explained():
    problem = session_problem(date(2026, 9, 15), MONDAY_P1)
    assert problem.startswith('La fecha 2026-09-15 es martes, pero la sesión elegida (1ª, 08:25-09:20) es del lunes')


@pytest.mark.parametrize('day, name', [(date(2026, 9, 19), 'sábado'), (date(2026, 9, 20), 'domingo')])
def test_weekends_have_no_sessions(day, name):
    assert session_problem(day, MONDAY_P1) == f'La fecha {day.isoformat()} es {name}: no hay sesiones lectivas en fin de semana'


def test_unknown_session():
    assert session_problem(date(2026, 9, 14), None) == 'La sesión indicada no existe'
    assert issubclass(InvalidSession, ValueError)

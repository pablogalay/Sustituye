"""School sessions in time: which (date, timeslot) pairs are real, and which sessions
overlap in real time (Phase 1B.1).

A ``timeslot`` is a weekly session (weekday + period + start/end time). A need (absence or
corridor post) happens on a concrete ``date`` in one timeslot, so the date must fall on the
timeslot's weekday and never at a weekend. Before this check existed the backend accepted
any pair, which produced records such as a Tuesday absence stored in a Monday session.

Simultaneity is decided by real time, never by ``timeslot_id`` alone: two activities of the
same teacher clash when they are on the same date and their sessions' half-open intervals
``[start_time, end_time)`` overlap (consecutive sessions, 09:20 end / 09:20 start, do not).
On consistent data this is the same as "same timeslot", because the sessions of one
weekday never overlap (migration 011); it matters for records stored with an incompatible
session, which are kept unchanged as history. PostgreSQL enforces the same rules with the
triggers of migration 011; these helpers let the application avoid the conflict up front
and answer with a clear message.

A CANCELLED need occupies nobody (AUD-04), as in those triggers. IS DISTINCT FROM keeps the
rows whose status is NULL, which count as active.
"""
from datetime import date, datetime, time
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, aliased
from ..core.clock import SCHOOL_TZ, now_utc
from ..models import Absence, HallwayDuty, TimeSlot

# TimeSlot.weekday values indexed by date.weekday(); Saturday and Sunday have no sessions.
WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')
_ALL_DAYS = WEEKDAYS + ('Saturday', 'Sunday')
DAY_NAMES_ES = {'Monday': 'lunes', 'Tuesday': 'martes', 'Wednesday': 'miércoles', 'Thursday': 'jueves', 'Friday': 'viernes',
                'Saturday': 'sábado', 'Sunday': 'domingo'}


class InvalidSession(ValueError):
    """A (date, timeslot) pair that is not a real school session."""


def weekday_name(day: date) -> str:
    return _ALL_DAYS[day.weekday()]


def session_ended(day: date, end: time, now: datetime | None = None) -> bool:
    """``end`` is a local time of Madrid, exclusive."""
    return datetime.combine(day, end, SCHOOL_TZ) <= (now or now_utc())


def session_problem(day: date, slot: TimeSlot | None) -> str | None:
    """Why (day, slot) is not a school session, in Spanish; None when it is one."""
    if slot is None: return 'La sesión indicada no existe'
    real = weekday_name(day)
    if day.weekday() >= len(WEEKDAYS):
        return f'La fecha {day.isoformat()} es {DAY_NAMES_ES[real]}: no hay sesiones lectivas en fin de semana'
    if slot.weekday != real:
        return (f'La fecha {day.isoformat()} es {DAY_NAMES_ES[real]}, pero la sesión elegida ({slot.period_number}ª, '
                f'{slot.start_time.strftime("%H:%M")}-{slot.end_time.strftime("%H:%M")}) es del '
                f'{DAY_NAMES_ES.get(slot.weekday, slot.weekday)}. Elige una sesión del {DAY_NAMES_ES[real]}.')
    return None


def session_is_valid(db: Session, day: date, timeslot_id: int) -> bool:
    return session_problem(day, db.get(TimeSlot, timeslot_id)) is None


def check_session(db: Session, day: date, timeslot_id: int) -> TimeSlot:
    """Returns the timeslot or raises InvalidSession (service layer)."""
    slot = db.get(TimeSlot, timeslot_id)
    problem = session_problem(day, slot)
    if problem: raise InvalidSession(problem)
    return slot


def require_session(db: Session, day: date, timeslot_id: int) -> TimeSlot:
    """Endpoint helper: 404 for an unknown session, 422 for an impossible date/session pair."""
    slot = db.get(TimeSlot, timeslot_id)
    if slot is None: raise HTTPException(404, 'Session not found')
    problem = session_problem(day, slot)
    if problem: raise HTTPException(422, problem)
    return slot


def overlapping_slot_ids(timeslot_id: int):
    """SELECT of the timeslots whose interval overlaps that of ``timeslot_id`` (itself
    included), whatever their weekday: records stored with an incompatible session can
    sit on any date, so the weekday cannot be used to narrow the search."""
    me = aliased(TimeSlot)
    return (select(TimeSlot.id).join(me, me.id == timeslot_id)
            .where(TimeSlot.start_time < me.end_time, me.start_time < TimeSlot.end_time))


def absent_teacher_ids(day: date, timeslot_id: int):
    """Teachers absent at any moment of the session's real interval on ``day``."""
    return select(Absence.absent_teacher_id).where(Absence.date == day, Absence.timeslot_id.in_(overlapping_slot_ids(timeslot_id)),
                                                   Absence.status.is_distinct_from('CANCELLED'))


def substituting_teacher_ids(day: date, timeslot_id: int):
    """Teachers covering an absence whose real interval overlaps the session on ``day``
    (the session itself included)."""
    return select(Absence.substitute_teacher_id).where(Absence.date == day, Absence.timeslot_id.in_(overlapping_slot_ids(timeslot_id)),
                                                       Absence.substitute_teacher_id.is_not(None), Absence.status.is_distinct_from('CANCELLED'))


def other_session_hallway_teacher_ids(day: date, timeslot_id: int):
    """Teachers holding a corridor post in ANOTHER session that overlaps this one on
    ``day``. Posts of the session itself are excluded on purpose: the flows release them
    (a substitution always wins over a corridor post of the same session)."""
    return select(HallwayDuty.teacher_id).where(HallwayDuty.date == day, HallwayDuty.timeslot_id != timeslot_id,
                                                HallwayDuty.timeslot_id.in_(overlapping_slot_ids(timeslot_id)),
                                                HallwayDuty.teacher_id.is_not(None), HallwayDuty.status.is_distinct_from('CANCELLED'))


def overlapping_commitments(db: Session, teacher_id: int, day: date, timeslot_id: int, exclude_absence_id: int | None = None) -> list[str]:
    """Activities of ``teacher_id`` on ``day`` in OTHER sessions overlapping this one, which
    no flow can release (descriptions with internal ids, for the error message)."""
    substitutions = select(Absence.id).where(Absence.date == day, Absence.substitute_teacher_id == teacher_id, Absence.timeslot_id != timeslot_id,
                                             Absence.timeslot_id.in_(overlapping_slot_ids(timeslot_id)), Absence.status.is_distinct_from('CANCELLED'))
    if exclude_absence_id is not None: substitutions = substitutions.where(Absence.id != exclude_absence_id)
    found = [f'sustitución de la ausencia {absence_id}' for absence_id in db.scalars(substitutions)]
    found += [f'puesto de pasillo {post_id}' for post_id in db.scalars(
        select(HallwayDuty.id).where(HallwayDuty.date == day, HallwayDuty.teacher_id == teacher_id, HallwayDuty.timeslot_id != timeslot_id,
                                     HallwayDuty.timeslot_id.in_(overlapping_slot_ids(timeslot_id)), HallwayDuty.status.is_distinct_from('CANCELLED')))]
    return found


def teacher_absent_in(db: Session, teacher_id: int, day: date, timeslot_id: int) -> bool:
    return db.scalar(select(Absence.id).where(Absence.absent_teacher_id == teacher_id, Absence.date == day,
                                              Absence.timeslot_id.in_(overlapping_slot_ids(timeslot_id)),
                                              Absence.status.is_distinct_from('CANCELLED')).limit(1)) is not None

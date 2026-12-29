"""Serialises concurrent writes that touch the same school date and session.

Every write flow that assigns substitutes or corridor posts reads "who is free" and then
writes based on that answer. Under PostgreSQL's READ COMMITTED two such flows running at
once could both read the same free teacher (each statement only sees what was committed
when it started) and either deadlock on the row locks or both pick the same teacher.

Three kinds of transaction-scoped advisory locks are taken, always in the same order:

1. One per DATE (single 64-bit key ``DATE_LOCK_BASE + date.toordinal()``). Since Phase 1B.1
   a teacher's activities clash by real time across sessions of the same date, so every
   write of a date is serialised. Migration 011's deferred triggers take this same lock
   before checking a teacher's real-time exclusivity at COMMIT; the application already
   holds it (advisory locks are re-entrant), so the trigger never waits on, nor deadlocks
   with, an application flow. Writers outside the application are serialised by the
   trigger itself.
2. One per (date, timeslot) (two 32-bit keys; PostgreSQL keeps the one-key and two-key
   lock spaces apart, so they never collide with the date locks). Redundant with the
   date lock today, kept so the per-session contract stays explicit.

3. One per TEACHER whose load may be read or changed (``LOAD_LOCK_BASE + teacher_id``, Phase
   1C.4, design 4.4), always after the dates and in ascending order. ``lock_loads`` finds them:
   everybody available in, or holding a duty of, the sessions the operation can reach. Who is
   available, active or weighs more changes WITHOUT the date lock (PUT /availability and
   /teachers), so those flows take only this one, and the set is read again once locked.

``LockSet.require`` is the check of every write of an assignment: a teacher or a session nobody
locked is a bug of the application, and the whole transaction is refused (500).

Every lock is released automatically on commit/rollback. No-op on databases without
advisory locks (the SQLite unit tests).
"""
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session
from ..core.history import OCCUPYING_STATUSES
from ..models import Availability, DutyAssignment
from .sessions import occupying

# Must match DATE_LOCK_BASE in alembic/versions/011_temporal_guards.py.
DATE_LOCK_BASE = 7_311_000_000_000
LOAD_LOCK_BASE = 7_312_000_000_000  # design 4.2: far from any date
LOCK_TIMEOUT_MS = 5000
HINT, LOCKS = 'load_locks_hint', 'load_locks'  # keys of Session.info


def limit_waiting(db: Session) -> None:
    """Waiting longer than this for a lock (55P03) starts the request again (transactions.py)."""
    db.execute(text("SELECT set_config('lock_timeout', :value, true)"), {'value': f'{LOCK_TIMEOUT_MS}ms'})


def date_lock_key(day: date) -> int:
    return DATE_LOCK_BASE + day.toordinal()


def lock_dates(db: Session, *days: date) -> None:
    """The dates alone, in ascending order: for what changes no load and chooses nobody."""
    if db.get_bind().dialect.name != 'postgresql': return
    limit_waiting(db)
    for day in sorted(set(days)): db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': date_lock_key(day)})


def lock_sessions(db:Session, *sessions:tuple[date,int]) -> None:
    """Locks the dates, then each (date, timeslot_id), for the rest of the transaction,
    always in ascending order so two flows locking several of them cannot deadlock."""
    if db.get_bind().dialect.name != 'postgresql': return
    lock_dates(db, *(day for day,_ in sessions))
    for day,timeslot_id in sorted(set(sessions)):
        db.execute(text('SELECT pg_advisory_xact_lock(:day, :timeslot)'), {'day':day.toordinal(),'timeslot':timeslot_id})


def acquire(db: Session, teacher_ids: Iterable[int]) -> None:
    """The only place that takes load locks: to change to one global lock (D-26), change this."""
    if db.get_bind().dialect.name != 'postgresql': return
    limit_waiting(db)
    # one statement: unnest() returns the array in its order, and each row takes its lock
    db.execute(text('SELECT pg_advisory_xact_lock(:base + t) FROM unnest(CAST(:ids AS bigint[])) AS t'),
               {'base': LOAD_LOCK_BASE, 'ids': sorted(set(teacher_ids))})


def lock_teachers(db: Session, *teacher_ids: int) -> None:
    """For the flows that change who can be chosen, or their weight, and no need: they take no
    date, so they never wait for one while holding a teacher (design 4.3)."""
    db.flush()
    acquire(db, teacher_ids)
    db.expire_all()


class ConcurrentChange(Exception):
    """The candidates changed while they were being locked: start again, with these as well."""

    def __init__(self, teachers: Iterable[int]):
        super().__init__('the set of teachers changed while it was being locked')
        self.teachers = frozenset(teachers)


class NotLocked(RuntimeError):
    """A write outside the sessions or teachers locked by its transaction (a bug)."""


@dataclass(frozen=True)
class LockSet:
    sessions: frozenset
    teachers: frozenset

    def require(self, teacher_id: int, day: date, timeslot_id: int) -> None:
        if teacher_id not in self.teachers or (day, timeslot_id) not in self.sessions:
            raise NotLocked(f'assignment of teacher {teacher_id} on {day.isoformat()}, timeslot {timeslot_id}, without its lock')


@event.listens_for(Session, 'after_transaction_end')
def _forget_locks(session, transaction) -> None:
    if transaction.parent is None: session.info.pop(LOCKS, None)


def require_locked(db: Session, teacher_id: int, day: date, timeslot_id: int) -> None:
    held = db.info.get(LOCKS)
    if held is not None: held.require(teacher_id, day, timeslot_id)
    elif db.get_bind().dialect.name == 'postgresql': raise NotLocked('assignment written without locking its teacher')


def _reach(db: Session, sessions: Iterable[tuple[date, int]], teachers: frozenset) -> tuple[frozenset, frozenset]:
    """S and P of design 4.4: the sessions a cascade may reach, all on the same dates, and the
    teachers whose load may be read or changed in them."""
    reached = {(day, slot) for day, slot in sessions}
    if teachers:
        for day, slot in sorted(reached):
            reached.update((day, other) for other in db.scalars(select(DutyAssignment.timeslot_id).where(
                occupying(day, slot), DutyAssignment.teacher_id.in_(teachers))))
    found = set(teachers) | set(db.scalars(select(Availability.teacher_id).where(Availability.timeslot_id.in_({slot for _, slot in reached}))))
    for day in {day for day, _ in reached}:
        found.update(db.scalars(select(DutyAssignment.teacher_id).where(
            DutyAssignment.session_date == day, DutyAssignment.timeslot_id.in_({slot for d, slot in reached if d == day}),
            DutyAssignment.status.in_(OCCUPYING_STATUSES))))
    return frozenset(reached), frozenset(found)


def lock_loads(db: Session, sessions: Iterable[tuple[date, int]], *teachers: int | None) -> LockSet:
    """Steps 4 to 8 of design 4.4. The caller holds the dates (``lock_sessions``) and has
    written nothing. ``teachers``: the absent one and whoever is assigned by hand. Everything
    read before is expired, so what follows decides on what is committed now."""
    sessions, named = list(sessions), frozenset(t for t in teachers if t is not None)
    db.flush()
    reached, found = _reach(db, sessions, named)
    found |= db.info.get(HINT, frozenset())
    acquire(db, found)
    db.expire_all()
    again, needed = _reach(db, sessions, named)
    if again != reached or not needed <= found: raise ConcurrentChange(found | needed)
    locks = db.info[LOCKS] = LockSet(reached, found)
    return locks

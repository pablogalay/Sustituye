"""Serialises concurrent writes that touch the same school date and session.

Every write flow that assigns substitutes or corridor posts reads "who is free" and then
writes based on that answer. Under PostgreSQL's READ COMMITTED two such flows running at
once could both read the same free teacher (each statement only sees what was committed
when it started) and either deadlock on the row locks or both pick the same teacher.

Two kinds of transaction-scoped advisory locks are taken, always in the same order:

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

Every lock is released automatically on commit/rollback. No-op on databases without
advisory locks (the SQLite unit tests).
"""
from datetime import date
from sqlalchemy import text
from sqlalchemy.orm import Session

# Must match DATE_LOCK_BASE in alembic/versions/011_temporal_guards.py.
DATE_LOCK_BASE = 7_311_000_000_000


def date_lock_key(day: date) -> int:
    return DATE_LOCK_BASE + day.toordinal()


def lock_sessions(db:Session, *sessions:tuple[date,int]) -> None:
    """Locks the dates, then each (date, timeslot_id), for the rest of the transaction,
    always in ascending order so two flows locking several of them cannot deadlock."""
    if db.get_bind().dialect.name != 'postgresql': return
    for day in sorted({day for day,_ in sessions}):
        db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key':date_lock_key(day)})
    for day,timeslot_id in sorted(set(sessions)):
        db.execute(text('SELECT pg_advisory_xact_lock(:day, :timeslot)'), {'day':day.toordinal(),'timeslot':timeslot_id})

"""Repeats a whole write request that lost a race (Phase 1C.4, design 4.4 and 4.6).

What PostgreSQL undoes so that somebody else can go on (a deadlock, a serialization failure, a
lock waited for too long) and what the locks found changed while they were being taken
(``ConcurrentChange``) are nobody's error: the transaction is rolled back and the request runs
again from its first statement, idempotency key included, at most twice more. Then 503.
"""
import logging
import random
import time
from functools import wraps

from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from .commitments import CommitmentError
from .locking import HINT, ConcurrentChange

log = logging.getLogger('sustituye.api')

MAX_RETRIES = 2
RETRYABLE = {'40P01', '40001', '55P03'}  # deadlock_detected, serialization_failure, lock_not_available


class TooMuchContention(CommitmentError):
    status = 503
    headers = {'Retry-After': '2'}

    def __init__(self):
        super().__init__('Hay otros cambios en curso sobre las mismas guardias. No se ha guardado ningún cambio: vuelve a intentarlo '
                         'en unos segundos.', 'CONCURRENT_CHANGE')


def _lost_race(error: Exception) -> bool:
    return isinstance(error, ConcurrentChange) or getattr(getattr(error, 'orig', None), 'sqlstate', None) in RETRYABLE


def retried(route):
    """Decorator of a write route whose session parameter is ``db``. Nothing is repeated once
    something was committed: what comes after (the emails) is not part of the transaction."""
    @wraps(route)
    def run(*args, **kwargs):
        db: Session = kwargs['db']
        committed = []
        def note(session):  # it is also called when a SAVEPOINT ends, which confirms nothing
            if not session.in_nested_transaction(): committed.append(True)
        event.listen(db, 'after_commit', note)
        try:
            for attempt in range(MAX_RETRIES + 1):
                try: return route(*args, **kwargs)
                except (ConcurrentChange, OperationalError) as error:
                    if committed or not _lost_race(error): raise
                    db.rollback(); db.expunge_all()
                    db.info[HINT] = db.info.get(HINT, frozenset()) | getattr(error, 'teachers', frozenset())
                    log.warning('%s lost a race (%s), attempt %d', route.__name__,
                                getattr(getattr(error, 'orig', None), 'sqlstate', None) or 'candidates changed', attempt + 1)
                    if attempt < MAX_RETRIES: time.sleep(random.uniform(0.02, 0.2) * (attempt + 1))
            raise TooMuchContention()
        finally:
            event.remove(db, 'after_commit', note)
            db.info.pop(HINT, None)
    return run

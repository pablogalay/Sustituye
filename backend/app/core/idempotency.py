"""Idempotent requests (design v3, section 5; Phase 1C.0a: only ``POST /absences``).

A client that sends the optional ``Idempotency-Key`` header can retry a request safely:
the same key with the same request returns the ORIGINAL response (``Idempotent-Replayed:
true``) without running the operation again (no new absence, no emails); the same key
with a different request is refused with 409 ``IDEMPOTENCY_KEY_REUSED``. Without the
header nothing changes. The sync service does not send the header: its key is always the
``external_ref`` of the answer it imports (Phase 1C.3, section 5.6).

Protocol, inside the business transaction (section 5.4):

1. ``claim()`` is the FIRST statement, before any lock: ``INSERT ... ON CONFLICT ON
   CONSTRAINT uq_idempotency_keys DO NOTHING RETURNING id``. ON CONFLICT DO NOTHING
   never raises 23505, so the transaction stays usable (no 25P02). It deliberately does
   NOT use "provoke 23505 and query in the same transaction".
2. A row came back: this request owns the key. The caller runs the operation and calls
   ``complete()`` before COMMIT; the deferred trigger of migration 012 refuses a COMMIT
   with a claimed key and no response.
3. No row: a NEW statement reads the committed row (READ COMMITTED takes a new snapshot
   per statement) and compares the request fingerprint: replay, or 409. The transaction
   is rolled back: nothing was written.

Concurrency: a second request with the same key, while the first is still running,
waits in the INSERT for the first transaction to end (PostgreSQL waits on the first
one's transaction id). First COMMITs -> the second replays (or 409 if the request
differs). First ROLLS BACK -> its row disappears, the second's INSERT succeeds and it
becomes the owner, running the operation as a new attempt. The wait is bounded by a
transaction-local ``lock_timeout`` (5 s) that is restored right after the claim, so the
business locks taken later keep their usual behaviour; on timeout -> 409
``IDEMPOTENCY_IN_PROGRESS`` with ``Retry-After``. The claim is the first statement, so
the waiting request holds no other lock and cannot take part in a deadlock.

Errors are never stored: a 4xx/5xx rolls back the transaction and the claimed key with
it, so resending the key is a new attempt.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

from fastapi.responses import JSONResponse
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from .clock import now_utc
from ..models import IdempotencyKey

HEADER = 'Idempotency-Key'
REPLAY_HEADER = 'Idempotent-Replayed'
ROUTE_CREATE_ABSENCE = 'POST /absences'
ROUTE_LOAD_ADJUSTMENT = 'POST /load-adjustments'
KEY_PATTERN = re.compile(r'^[A-Za-z0-9_-]{16,64}$')
# Bounded wait for a concurrent request holding the same key (section 5.4).
LOCK_TIMEOUT_MS = 5000
RETRY_AFTER_SECONDS = 2
LOCK_NOT_AVAILABLE = '55P03'


class IdempotencyError(Exception):
    """Answered by the handler in app.main as ``{"detail", "code"}`` (+ headers)."""

    def __init__(self, status: int, code: str, detail: str, headers: dict[str, str] | None = None):
        super().__init__(detail)
        self.status, self.code, self.detail, self.headers = status, code, detail, headers or {}


KEY_INVALID = ('La cabecera Idempotency-Key debe tener entre 16 y 64 caracteres: letras, números, «-» o «_».')
KEY_REUSED = ('Esta clave de idempotencia ya se utilizó con una petición diferente. '
              'No se ha guardado ningún cambio. Genere una clave nueva para una petición nueva.')
IN_PROGRESS = ('Otra petición con la misma clave de idempotencia todavía se está procesando. '
               'No se ha guardado ningún cambio. Vuelva a intentarlo en unos segundos con la misma clave.')


@dataclass(frozen=True)
class Claim:
    """This request owns the key: run the operation, then ``complete()`` before COMMIT."""
    key_id: int


@dataclass(frozen=True)
class Replay:
    """The key was already completed with the same request: answer this, do nothing."""
    status: int
    body: Any


def parse_key(raw: str | None) -> str | None:
    """None when the header is absent (non-idempotent request, previous behaviour)."""
    if raw is None: return None
    if not KEY_PATTERN.fullmatch(raw): raise IdempotencyError(422, 'IDEMPOTENCY_KEY_INVALID', KEY_INVALID)
    return raw


def actor_scope(user: dict) -> str:
    """Keys are per actor: the same key sent by two users never collides.
    The administrator account is identified by a hash of its login (no e-mail stored);
    a teacher by their internal id."""
    role = user.get('role')
    if role == 'teacher' and user.get('teacher_id') is not None: return f"TEACHER:{int(user['teacher_id'])}"
    if role == 'admin': return 'ADMIN:' + hashlib.sha256(str(user.get('sub', '')).encode('utf-8')).hexdigest()[:32]
    if role == 'sync': return 'SYNC'  # its key is the external reference, not the header (5.6)
    raise IdempotencyError(403, 'IDEMPOTENCY_ACTOR_UNKNOWN', 'No se puede identificar al autor de la petición.')


def _canonical_default(value):
    if isinstance(value, (date, datetime, time)): return value.isoformat()
    raise TypeError(f'not serialisable in a request fingerprint: {type(value).__name__}')


def fingerprint(method: str, route: str, path_params: dict, body: Any, scope: str) -> str:
    """SHA-256 of the canonical request (section 5.3): sorted keys, no spaces, ISO dates.
    ``body`` is the request as validated by Pydantic (``model_dump(mode='json')``), so two
    requests that differ only in JSON formatting or key order have the same fingerprint."""
    canonical = json.dumps({'method': method.upper(), 'route': route, 'path': path_params, 'body': body, 'actor': scope},
                           sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=_canonical_default)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _sqlstate(error: Exception) -> str | None:
    orig = getattr(error, 'orig', None)
    return getattr(orig, 'sqlstate', None) or getattr(orig, 'pgcode', None)


def _insert_claim(db: Session, values: dict) -> int | None:
    table = IdempotencyKey.__table__
    if db.get_bind().dialect.name == 'postgresql':
        statement = pg_insert(table).values(**values).on_conflict_do_nothing(constraint='uq_idempotency_keys')
    else:  # SQLite unit tests: same semantics, no concurrency
        statement = sqlite_insert(table).values(**values).on_conflict_do_nothing(index_elements=['actor_scope', 'route', 'key'])
    return db.execute(statement.returning(table.c.id)).scalar_one_or_none()


def claim(db: Session, *, scope: str, route: str, key: str, request_hash: str, _attempt: int = 0) -> Claim | Replay:
    """Claims ``key`` for this request (must be the first statement of the transaction).
    Returns Claim (run the operation) or Replay (answer it; the transaction was rolled
    back). Raises IdempotencyError for a reused key or a request still in progress."""
    postgres = db.get_bind().dialect.name == 'postgresql'
    values = {'actor_scope': scope, 'route': route, 'key': key, 'request_hash': request_hash}
    previous_timeout = None
    if postgres:
        previous_timeout = db.execute(text("SELECT current_setting('lock_timeout')")).scalar_one()
        db.execute(text("SELECT set_config('lock_timeout', :value, true)"), {'value': f'{LOCK_TIMEOUT_MS}ms'})
    try:
        key_id = _insert_claim(db, values)
    except OperationalError as error:
        if _sqlstate(error) != LOCK_NOT_AVAILABLE: raise
        db.rollback()
        raise IdempotencyError(409, 'IDEMPOTENCY_IN_PROGRESS', IN_PROGRESS, {'Retry-After': str(RETRY_AFTER_SECONDS)})
    if postgres:
        db.execute(text("SELECT set_config('lock_timeout', :value, true)"), {'value': previous_timeout})
    if key_id is not None: return Claim(key_id)

    # Someone else holds (committed) this key. New statement: READ COMMITTED sees it.
    table = IdempotencyKey.__table__
    row = db.execute(select(table.c.request_hash, table.c.response_status, table.c.response_body).where(
        table.c.actor_scope == scope, table.c.route == route, table.c.key == key)).one_or_none()
    db.rollback()  # nothing was written by this request
    if row is None:
        # Deleted between the two statements (cleanup): start again, once.
        if _attempt == 0: return claim(db, scope=scope, route=route, key=key, request_hash=request_hash, _attempt=1)
        raise IdempotencyError(409, 'IDEMPOTENCY_IN_PROGRESS', IN_PROGRESS, {'Retry-After': str(RETRY_AFTER_SECONDS)})
    if row.request_hash != request_hash: raise IdempotencyError(409, 'IDEMPOTENCY_KEY_REUSED', KEY_REUSED)
    if row.response_status is None:
        # Not reachable in PostgreSQL (the deferred trigger forbids committing it); SQLite only.
        raise IdempotencyError(409, 'IDEMPOTENCY_IN_PROGRESS', IN_PROGRESS, {'Retry-After': str(RETRY_AFTER_SECONDS)})
    return Replay(row.response_status, row.response_body)


def complete(db: Session, owned: Claim, status: int, body: Any, operation_id: int | None = None) -> None:
    """Stores the response of the owned key; call it right before COMMIT."""
    table = IdempotencyKey.__table__
    db.execute(update(table).where(table.c.id == owned.key_id).values(
        response_status=status, response_body=body, completed_at=now_utc(), operation_id=operation_id))


def replay_response(replay: Replay) -> JSONResponse:
    return JSONResponse(status_code=replay.status, content=replay.body, headers={REPLAY_HEADER: 'true'})

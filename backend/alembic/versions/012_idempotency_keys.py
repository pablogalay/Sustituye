"""idempotency keys for POST /absences (Phase 1C.0a, design v3 section 5)

Creates the table the API uses to make a repeated ``POST /absences`` carrying the same
``Idempotency-Key`` header return the original response instead of creating a second
absence. It does NOT read nor change any existing row.

Protocol (app/core/idempotency.py), all inside the business transaction:

1. First statement: ``INSERT ... ON CONFLICT ON CONSTRAINT uq_idempotency_keys DO NOTHING
   RETURNING id``. ON CONFLICT DO NOTHING never raises 23505, so the transaction stays
   usable. A concurrent request with the same key waits on the first one's transaction.
2. Row returned: this request owns the key, runs the operation and, before COMMIT, stores
   ``response_status``, ``response_body`` and ``completed_at``.
3. No row: a NEW statement reads the committed row and compares the request fingerprint
   (replay, or 409 if it differs).

Errors are never stored: a 4xx/5xx rolls the transaction back and the key with it.

``trg_idempotency_completed`` (deferred constraint trigger, checked at COMMIT) makes it
impossible to commit a claimed key without its response, and to clear the response of a
completed key afterwards. It reads the row's state at COMMIT (not the NEW of the event),
so the claim INSERT followed by the completing UPDATE in the same transaction passes.

The function pins ``search_path`` (design AUD-07) and is not SECURITY DEFINER: it only
reads the row being checked, which the application role can already read.

Privileges are NOT granted here (role names do not exist in every database): see
ops/roles/grants_1c0.sql, applied after every migration.

Downgrade drops the table only while it is empty: stored responses are what prevents a
retried request from creating a duplicate absence.

Revision ID: 012_idempotency_keys
Revises: 011_temporal_guards
Create Date: 2026-12-08
"""
from alembic import op
from sqlalchemy import text

revision = '012_idempotency_keys'
down_revision = '011_temporal_guards'
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
CREATE TABLE idempotency_keys (
    id serial PRIMARY KEY,
    actor_scope varchar(40) NOT NULL,
    route varchar(80) NOT NULL,
    key varchar(255) NOT NULL,
    request_hash char(64) NOT NULL,
    operation_id integer REFERENCES operations(id) ON DELETE RESTRICT,
    response_status smallint,
    response_body jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    -- Not deferrable: it is the arbiter of ON CONFLICT.
    CONSTRAINT uq_idempotency_keys UNIQUE (actor_scope, route, key),
    CONSTRAINT ck_idempotency_keys_hash CHECK (request_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_idempotency_keys_key CHECK (length(key) BETWEEN 1 AND 255),
    CONSTRAINT ck_idempotency_keys_status CHECK (response_status IS NULL OR response_status BETWEEN 100 AND 599),
    CONSTRAINT ck_idempotency_keys_completion CHECK ((response_status IS NULL) = (completed_at IS NULL))
);

COMMENT ON TABLE idempotency_keys IS
    'Responses of idempotent requests (Idempotency-Key). Contain absence data: retention 30 days (D-10b), cleanup task in a later phase.';

CREATE FUNCTION public.idempotency_check_completed() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE
    v_status smallint;
    v_completed timestamptz;
BEGIN
    SELECT k.response_status, k.completed_at INTO v_status, v_completed
    FROM public.idempotency_keys k WHERE k.id = NEW.id;
    -- Row deleted later in the same transaction: nothing left to check.
    IF NOT FOUND THEN RETURN NULL; END IF;
    IF v_status IS NULL OR v_completed IS NULL THEN
        RAISE EXCEPTION 'idempotency key % was claimed but has no stored response at COMMIT', NEW.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'trg_idempotency_completed';
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER trg_idempotency_completed AFTER INSERT OR UPDATE ON idempotency_keys
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.idempotency_check_completed();
"""

DOWNGRADE_SQL = """
DROP TRIGGER trg_idempotency_completed ON idempotency_keys;
DROP FUNCTION public.idempotency_check_completed();
DROP TABLE idempotency_keys;
"""


class IdempotencyDowngradeRefused(RuntimeError):
    pass


def upgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute(UPGRADE_SQL)


def downgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    if op.get_bind().execute(text('SELECT EXISTS (SELECT 1 FROM idempotency_keys)')).scalar():
        raise IdempotencyDowngradeRefused(
            '012_idempotency_keys downgrade refused: idempotency_keys is not empty. Dropping it would let a retried '
            'POST /absences create a duplicate absence. Review and empty it explicitly before downgrading.')
    op.execute(DOWNGRADE_SQL)

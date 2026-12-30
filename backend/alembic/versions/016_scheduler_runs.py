"""scheduler_runs and two closing rules (Phase 1C.5)

Design v3.1, sections 1.9, 2.2, 9.4 and 11. It does not edit migrations 009 to 015: the guard of
duty_assignments is replaced from here, and the downgrade puts 014's text back.

1. scheduler_runs: one row per execution of a scheduled job. An operational record, not
   protected history. At most one successful DAILY_GENERATION per day.
2. H-07 (design 2.2): an assignment is COMPLETED only once its session has ended, by the same
   clock as D-14 (now(), the start of the transaction).
3. H-04 (design 1.4 and 7.3): absences.cancelled_operation_id is written when the absence is
   cancelled, by an operation of that same transaction, and never again.
4. H-06 (design 1.7): the weight of a corridor post is projected too, and 015 only compared the
   teacher. The migration refuses a database where a staffed post does not have the weight of
   its live assignment. The trigger of 015 keeps it from then on.

Privileges: none here (ops/roles/grants.sql): INSERT and UPDATE on scheduler_runs (6.3).

Downgrade (9.4): refused when there is any operation other than LEGACY_MIGRATION, or any row in
scheduler_runs (a skipped execution writes no operation).

Revision ID: 016_scheduler_runs
Revises: 015_projection_and_ledgers
Create Date: 2026-12-29
"""
import importlib.util
from pathlib import Path

from alembic import op

revision = '016_scheduler_runs'
down_revision = '015_projection_and_ledgers'
branch_labels = None
depends_on = None

PIN = 'SET search_path = pg_catalog, public'
# As in 015: ALTER TABLE is refused on a table with pending trigger events.
SETTLE_SQL = 'SET CONSTRAINTS ALL IMMEDIATE; SET CONSTRAINTS ALL DEFERRED;'


class SchedulerMigrationError(RuntimeError):
    pass


def _migration(file_name: str):
    """The module of an earlier migration file, loaded by path (its name starts with a digit)."""
    path = Path(__file__).with_name(file_name)
    spec = importlib.util.spec_from_file_location(f'_sustituye_{path.stem}', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------ the transition guard
GUARD_014 = _migration('014_assignment_intervals.py').GUARD_014  # the downgrade target, verbatim

_CLOSING_014 = """        IF NEW.status IN ('RELEASED','CANCELLED') THEN
            session_ends_at :="""
_COMPLETING = """        -- 016 (design 2.2): COMPLETED means "still assigned when the session ended": not before it ends.
        IF NEW.status = 'COMPLETED' AND now() < (OLD.session_date + OLD.session_end) AT TIME ZONE 'Europe/Madrid' THEN
            RAISE EXCEPTION 'duty assignment %: cannot be COMPLETED before its session ends', OLD.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_duty_assignments_completion_time';
        END IF;
"""
if GUARD_014.count(_CLOSING_014) != 1:
    raise RuntimeError('016_scheduler_runs: the closing rule of 014 was not found exactly once')
GUARD_016 = GUARD_014.replace(_CLOSING_014, _COMPLETING + _CLOSING_014)

# ------------------------------------------------------------------ scheduler_runs
RUNS_SQL = """
CREATE TABLE scheduler_runs (
    id serial PRIMARY KEY,
    job varchar(40) NOT NULL,
    run_date date NOT NULL,
    trigger varchar(20) NOT NULL,
    status varchar(10) NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    operation_id integer CONSTRAINT fk_scheduler_runs_operation REFERENCES operations(id) ON DELETE RESTRICT,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT ck_scheduler_runs_job CHECK (job IN ('DAILY_GENERATION','SESSION_CLOSE','DAILY_FINALIZE','IDEMPOTENCY_CLEANUP')),
    CONSTRAINT ck_scheduler_runs_trigger CHECK (trigger IN ('SCHEDULED','CATCH_UP','MANUAL')),
    CONSTRAINT ck_scheduler_runs_status CHECK (status IN ('RUNNING','SUCCEEDED','FAILED','SKIPPED')),
    CONSTRAINT ck_scheduler_runs_finished CHECK ((status = 'RUNNING') = (finished_at IS NULL))
);
CREATE UNIQUE INDEX uq_scheduler_runs_success ON scheduler_runs (job, run_date) WHERE status = 'SUCCEEDED' AND job = 'DAILY_GENERATION';
CREATE INDEX ix_scheduler_runs_started ON scheduler_runs (started_at);
"""

# ------------------------------------------------------------------ who cancelled an absence
CANCELLED_BY_SQL = f"""
CREATE FUNCTION public.need_cancelled_by() RETURNS trigger LANGUAGE plpgsql {PIN} AS $$
BEGIN
    IF OLD.status IS DISTINCT FROM 'CANCELLED' AND NEW.status = 'CANCELLED'
       AND EXISTS (SELECT 1 FROM public.operations o WHERE o.id = NEW.cancelled_operation_id AND o.txid = txid_current()) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'absences %: the operation that cancels it is written when it is cancelled, in the same transaction, and never changes', OLD.id
        USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ck_need_cancelled_by';
END $$;

CREATE TRIGGER trg_absences_cancelled_by BEFORE UPDATE ON absences FOR EACH ROW
    WHEN (NEW.cancelled_operation_id IS DISTINCT FROM OLD.cancelled_operation_id)
    EXECUTE FUNCTION public.need_cancelled_by();
"""

DROP_SQL = """
DROP TRIGGER trg_absences_cancelled_by ON absences;
DROP FUNCTION public.need_cancelled_by();
DROP TABLE scheduler_runs;
"""

DIVERGENT_WEIGHTS_SQL = """
SELECT h.id FROM hallway_posts h JOIN duty_assignments d ON d.hallway_post_id = h.id AND d.status IN ('ASSIGNED', 'COMPLETED')
 WHERE h.weight IS DISTINCT FROM d.weight ORDER BY h.id
"""


def refuse_if_weights_diverge(bind) -> None:
    rows = [str(row[0]) for row in bind.exec_driver_sql(DIVERGENT_WEIGHTS_SQL)]
    if rows:
        raise SchedulerMigrationError(f'016_scheduler_runs refused: {len(rows)} corridor post(s) without the weight of their live '
                                      f'assignment (hallway_posts {", ".join(rows[:20])}). Nothing was changed.')


def refuse_if_written(bind) -> None:
    operations = bind.exec_driver_sql("SELECT count(*) FROM operations WHERE kind <> 'LEGACY_MIGRATION'").scalar()
    runs = bind.exec_driver_sql('SELECT count(*) FROM scheduler_runs').scalar()
    if operations or runs:
        raise SchedulerMigrationError(f'Refusing to downgrade 016_scheduler_runs: {operations} operation(s) written after the history '
                                      f'migration and {runs} execution(s) of scheduled jobs. Nothing was changed. '
                                      'Restore a dump instead (docs/rollback.md).')


def apply_downgrade() -> None:
    op.execute(SETTLE_SQL)
    op.execute(DROP_SQL)
    op.execute(GUARD_014)
    op.execute(f'ALTER FUNCTION public.history_guard_assignment() {PIN}')


def upgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute(SETTLE_SQL)
    refuse_if_weights_diverge(op.get_bind())
    op.execute(RUNS_SQL)
    op.execute(GUARD_016)
    op.execute(f'ALTER FUNCTION public.history_guard_assignment() {PIN}')  # CREATE OR REPLACE drops the setting
    op.execute(CANCELLED_BY_SQL)


def downgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    refuse_if_written(op.get_bind())
    apply_downgrade()

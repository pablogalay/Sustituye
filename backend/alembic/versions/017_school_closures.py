"""school_closures: the days without class (Phase 1C.6)

Decision of the user of 2026-12-29: a calendar of holidays, so that no corridor duty is generated,
and no load counted, on a day without class. It does not edit migrations 009 to 016.

One row per day. A closure is withdrawn, never deleted: both ends keep their operation (design
7.4), and a day has at most one in force. What the application checks (services/closures.py),
under the lock of the date, is not repeated here: that a closed day has no activity.

Privileges: none here (ops/roles/grants.sql): INSERT, and UPDATE of cancelled_operation_id.

Downgrade (9.4): refused when there is any operation other than LEGACY_MIGRATION, or any row.

Revision ID: 017_school_closures
Revises: 016_scheduler_runs
Create Date: 2026-12-29
"""
from alembic import op

revision = '017_school_closures'
down_revision = '016_scheduler_runs'
branch_labels = None
depends_on = None

PIN = 'SET search_path = pg_catalog, public'

UPGRADE_SQL = f"""
CREATE TABLE school_closures (
    id serial PRIMARY KEY,
    date date NOT NULL,
    reason varchar(200) NOT NULL,
    created_operation_id integer NOT NULL CONSTRAINT fk_school_closures_created REFERENCES operations(id) ON DELETE RESTRICT,
    cancelled_operation_id integer CONSTRAINT fk_school_closures_cancelled REFERENCES operations(id) ON DELETE RESTRICT,
    CONSTRAINT ck_school_closures_weekday CHECK (extract(isodow FROM date) <= 5),
    CONSTRAINT ck_school_closures_reason CHECK (btrim(reason) <> '')
);
CREATE UNIQUE INDEX uq_school_closures_date ON school_closures (date) WHERE cancelled_operation_id IS NULL;

CREATE FUNCTION public.school_closure_guard() RETURNS trigger LANGUAGE plpgsql {PIN} AS $$
BEGIN
    IF (NEW.id, NEW.date, NEW.reason, NEW.created_operation_id) IS NOT DISTINCT FROM (OLD.id, OLD.date, OLD.reason, OLD.created_operation_id)
       AND OLD.cancelled_operation_id IS NULL
       AND EXISTS (SELECT 1 FROM public.operations o WHERE o.id = NEW.cancelled_operation_id AND o.txid = txid_current()) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'school_closures %: a closure is only withdrawn, once, by an operation of the same transaction', OLD.id
        USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ck_school_closures_withdrawal';
END $$;

CREATE TRIGGER trg_school_closures_guard BEFORE UPDATE ON school_closures FOR EACH ROW EXECUTE FUNCTION public.school_closure_guard();
CREATE TRIGGER trg_school_closures_no_delete BEFORE DELETE ON school_closures FOR EACH ROW EXECUTE FUNCTION public.history_reject_modification();
CREATE TRIGGER trg_school_closures_no_truncate BEFORE TRUNCATE ON school_closures FOR EACH STATEMENT EXECUTE FUNCTION public.history_reject_truncate();
"""

DOWNGRADE_SQL = """
DROP TABLE school_closures;
DROP FUNCTION public.school_closure_guard();
"""


class ClosureMigrationError(RuntimeError):
    pass


def refuse_if_written(bind) -> None:
    operations = bind.exec_driver_sql("SELECT count(*) FROM operations WHERE kind <> 'LEGACY_MIGRATION'").scalar()
    closures = bind.exec_driver_sql('SELECT count(*) FROM school_closures').scalar()
    if operations or closures:
        raise ClosureMigrationError(f'Refusing to downgrade 017_school_closures: {operations} operation(s) written after the history '
                                    f'migration and {closures} day(s) without class. Nothing was changed. '
                                    'Restore a dump instead (docs/rollback.md).')


def apply_downgrade() -> None:
    op.execute(DOWNGRADE_SQL)


def upgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute(UPGRADE_SQL)


def downgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    refuse_if_written(op.get_bind())
    apply_downgrade()

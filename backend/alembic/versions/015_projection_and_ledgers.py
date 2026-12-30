"""projection and ledgers (Phase 1C.2)

Design v3.1, sections 1.4 to 1.8, 3.5, 7.3 and 7.5. It does not edit migrations 009 to 014.

1. operations.txid: the transaction that wrote the operation (7.3). A BEFORE INSERT trigger
   sets it, whatever the client sends; operations is append-only, so it never changes. The
   rows already there get the id of the transaction of this migration.
2. absences.replaces_absence_id (D-03): UNIQUE, and written once.
3. A cancelled need keeps no ASSIGNED assignment (3.5), checked at COMMIT, under the date
   lock of 011, from both sides: when a need changes its status and when an assignment is
   inserted. Checking only the need would let a direct SQL cancellation and a simultaneous
   assignment both commit.
4. A cancelled need is never active again (D-04).
5. load_adjustments: MANUAL requires an ADMIN operation with a reason (7.5), and
   LEGACY_OPENING_BALANCE the LEGACY operation (only 010 creates them).
6. Projection (1.7, D-28): absences.substitute_teacher_id, hallway_posts.teacher_id and
   weight are written by a trigger of duty_assignments, SECURITY DEFINER, so the application
   needs no privilege on them. The trigger function is itself the definer function: a
   separate one would need EXECUTE for the application, which could then call it at will. The
   migration refuses a database whose columns are not already the live assignments. A BEFORE
   trigger refuses any direct write of them, whoever does it: the application has no
   privilege on them, and this also stops a script run as the owner by mistake.
7. View v_teacher_load (1.8): the load derived from the adjustments and from the weights of
   the occupying assignments. app/models.py carries the same query for the SQLite tests.
8. Every new or changed need belongs to an operation of its own transaction (7.3), checked at
   COMMIT: an absence also needs its record_changes row; a corridor post, its generation.
9. source is NOT NULL on absences and hallway_posts (010 classified every row and the
   application always sets it). The migration refuses a database with NULLs.

Privileges: none here (role names do not exist in every database). See ops/roles.

Downgrade (9.4): refused when there is any operation other than LEGACY_MIGRATION: what was
written with these rules would lose the links and the transaction of its operations.

Revision ID: 015_projection_and_ledgers
Revises: 014_assignment_intervals
Create Date: 2026-12-29
"""
from alembic import op

revision = '015_projection_and_ledgers'
down_revision = '014_assignment_intervals'
branch_labels = None
depends_on = None

PIN = 'SET search_path = pg_catalog, public'

# PostgreSQL refuses ALTER TABLE on a table with pending trigger events, and Alembic runs
# every migration in one transaction: whatever is deferred is checked now.
SETTLE_SQL = 'SET CONSTRAINTS ALL IMMEDIATE; SET CONSTRAINTS ALL DEFERRED;'


class ProjectionMigrationError(RuntimeError):
    pass


# ------------------------------------------------------------------ operations.txid
OPERATIONS_SQL = f"""
ALTER TABLE operations ADD COLUMN txid bigint NOT NULL DEFAULT txid_current();

CREATE FUNCTION public.operation_transaction() RETURNS trigger LANGUAGE plpgsql {PIN} AS $$
BEGIN
    NEW.txid := txid_current();
    RETURN NEW;
END $$;

CREATE TRIGGER trg_operations_transaction BEFORE INSERT ON operations
    FOR EACH ROW EXECUTE FUNCTION public.operation_transaction();
"""

DROP_OPERATIONS_SQL = """
DROP TRIGGER trg_operations_transaction ON operations;
DROP FUNCTION public.operation_transaction();
ALTER TABLE operations DROP COLUMN txid;
"""

# ------------------------------------------------------------------ needs
NEEDS_SQL = f"""
ALTER TABLE absences ADD COLUMN replaces_absence_id integer,
    ADD CONSTRAINT fk_absences_replaces FOREIGN KEY (replaces_absence_id) REFERENCES absences(id) ON DELETE RESTRICT,
    ADD CONSTRAINT uq_absences_replaces UNIQUE (replaces_absence_id),
    ADD CONSTRAINT ck_absences_not_self_replacing CHECK (replaces_absence_id <> id);

-- 009's function: provenance is written once.
CREATE TRIGGER trg_absences_replaces_once BEFORE UPDATE ON absences FOR EACH ROW
    WHEN (OLD.replaces_absence_id IS NOT NULL AND NEW.replaces_absence_id IS DISTINCT FROM OLD.replaces_absence_id)
    EXECUTE FUNCTION public.history_reject_provenance_change();

CREATE FUNCTION public.need_reject_reactivation() RETURNS trigger LANGUAGE plpgsql {PIN} AS $$
BEGIN
    RAISE EXCEPTION '% %: a cancelled need is never active again; create a new one', TG_TABLE_NAME, OLD.id
        USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ck_need_reactivation';
END $$;

CREATE TRIGGER trg_absences_no_reactivation BEFORE UPDATE ON absences FOR EACH ROW
    WHEN (OLD.status = 'CANCELLED' AND NEW.status IS DISTINCT FROM 'CANCELLED')
    EXECUTE FUNCTION public.need_reject_reactivation();
CREATE TRIGGER trg_hallway_posts_no_reactivation BEFORE UPDATE ON hallway_posts FOR EACH ROW
    WHEN (OLD.status = 'CANCELLED' AND NEW.status IS DISTINCT FROM 'CANCELLED')
    EXECUTE FUNCTION public.need_reject_reactivation();

-- Deferred: nothing is decided with NEW but the identity of the need and its date, which an
-- assignment never changes. The date lock comes first, so what is read afterwards includes
-- whatever another transaction committed meanwhile.
CREATE FUNCTION public.need_cancelled_check() RETURNS trigger LANGUAGE plpgsql {PIN} AS $$
DECLARE need_absence integer; need_post integer; live integer;
BEGIN
    IF TG_TABLE_NAME = 'duty_assignments' THEN
        need_absence := NEW.absence_id; need_post := NEW.hallway_post_id;
        PERFORM public.temporal_lock_date(NEW.session_date);
    ELSE
        IF TG_TABLE_NAME = 'absences' THEN need_absence := NEW.id; ELSE need_post := NEW.id; END IF;
        PERFORM public.temporal_lock_date(NEW.date);
    END IF;
    SELECT d.id INTO live FROM public.duty_assignments d
     WHERE d.status = 'ASSIGNED'
       AND (EXISTS (SELECT 1 FROM public.absences a WHERE a.id = need_absence AND a.id = d.absence_id AND a.status = 'CANCELLED')
         OR EXISTS (SELECT 1 FROM public.hallway_posts h WHERE h.id = need_post AND h.id = d.hallway_post_id AND h.status = 'CANCELLED'))
       AND (d.absence_id = need_absence OR d.hallway_post_id = need_post)
     LIMIT 1;
    IF live IS NOT NULL THEN
        RAISE EXCEPTION 'assignment % is still ASSIGNED to a cancelled need', live
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_need_cancelled_without_assignment';
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER trg_absences_cancelled AFTER UPDATE OF status ON absences
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status = 'CANCELLED') EXECUTE FUNCTION public.need_cancelled_check();
CREATE CONSTRAINT TRIGGER trg_hallway_posts_cancelled AFTER UPDATE OF status ON hallway_posts
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status = 'CANCELLED') EXECUTE FUNCTION public.need_cancelled_check();
CREATE CONSTRAINT TRIGGER trg_duty_assignments_need_active AFTER INSERT ON duty_assignments
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.need_cancelled_check();
"""

DROP_NEEDS_SQL = """
DROP TRIGGER trg_duty_assignments_need_active ON duty_assignments;
DROP TRIGGER trg_hallway_posts_cancelled ON hallway_posts;
DROP TRIGGER trg_absences_cancelled ON absences;
DROP FUNCTION public.need_cancelled_check();
DROP TRIGGER trg_hallway_posts_no_reactivation ON hallway_posts;
DROP TRIGGER trg_absences_no_reactivation ON absences;
DROP FUNCTION public.need_reject_reactivation();
DROP TRIGGER trg_absences_replaces_once ON absences;
ALTER TABLE absences DROP COLUMN replaces_absence_id;
"""

# ------------------------------------------------------------------ projection
PROJECTION_SQL = f"""
CREATE FUNCTION public.project_assignment() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER {PIN} AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'ASSIGNED' THEN RETURN NULL; END IF;
        IF NEW.activity_type = 'SUBSTITUTION' THEN
            UPDATE public.absences SET substitute_teacher_id = NEW.teacher_id WHERE id = NEW.absence_id;
        ELSE
            UPDATE public.hallway_posts SET teacher_id = NEW.teacher_id, weight = NEW.weight WHERE id = NEW.hallway_post_id;
        END IF;
    ELSIF OLD.status IN ('ASSIGNED', 'COMPLETED') AND NEW.status IN ('RELEASED', 'CANCELLED', 'ANNULLED') THEN
        IF NEW.activity_type = 'SUBSTITUTION' THEN
            UPDATE public.absences SET substitute_teacher_id = NULL WHERE id = NEW.absence_id AND substitute_teacher_id = NEW.teacher_id;
        ELSE
            UPDATE public.hallway_posts SET teacher_id = NULL WHERE id = NEW.hallway_post_id AND teacher_id = NEW.teacher_id;
        END IF;
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION public.project_assignment() FROM PUBLIC;

CREATE TRIGGER trg_duty_assignments_project AFTER INSERT OR UPDATE OF status ON duty_assignments
    FOR EACH ROW EXECUTE FUNCTION public.project_assignment();
"""

DROP_PROJECTION_SQL = """
DROP TRIGGER trg_duty_assignments_project ON duty_assignments;
DROP FUNCTION public.project_assignment();
"""

DIVERGENT_SQL = """
SELECT 'absences ' || a.id FROM absences a WHERE a.substitute_teacher_id IS DISTINCT FROM
    (SELECT d.teacher_id FROM duty_assignments d WHERE d.absence_id = a.id AND d.status IN ('ASSIGNED', 'COMPLETED'))
UNION ALL
SELECT 'hallway_posts ' || h.id FROM hallway_posts h WHERE h.teacher_id IS DISTINCT FROM
    (SELECT d.teacher_id FROM duty_assignments d WHERE d.hallway_post_id = h.id AND d.status IN ('ASSIGNED', 'COMPLETED'))
"""

# ------------------------------------------------------------------ projected columns, provenance and ledger
LEDGER_SQL = f"""
CREATE FUNCTION public.need_reject_projected_write() RETURNS trigger LANGUAGE plpgsql {PIN} AS $$
DECLARE written boolean;
BEGIN
    -- project_assignment() runs inside a trigger, so its UPDATE arrives here one level deeper.
    IF pg_trigger_depth() <> 1 THEN RETURN NEW; END IF;
    IF TG_TABLE_NAME = 'absences' THEN
        IF TG_OP = 'INSERT' THEN written := NEW.substitute_teacher_id IS NOT NULL;
        ELSE written := NEW.substitute_teacher_id IS DISTINCT FROM OLD.substitute_teacher_id; END IF;
    ELSIF TG_OP = 'INSERT' THEN written := NEW.teacher_id IS NOT NULL OR NEW.weight IS DISTINCT FROM 1;
    ELSE written := (NEW.teacher_id, NEW.weight) IS DISTINCT FROM (OLD.teacher_id, OLD.weight);
    END IF;
    IF written THEN
        RAISE EXCEPTION '% %: its teacher is a projection of duty_assignments and is never written directly', TG_TABLE_NAME, NEW.id
            USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ck_need_projected_columns';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER trg_absences_projected BEFORE INSERT OR UPDATE ON absences
    FOR EACH ROW EXECUTE FUNCTION public.need_reject_projected_write();
CREATE TRIGGER trg_hallway_posts_projected BEFORE INSERT OR UPDATE ON hallway_posts
    FOR EACH ROW EXECUTE FUNCTION public.need_reject_projected_write();

ALTER TABLE absences ADD CONSTRAINT ck_absences_source_present CHECK (source IS NOT NULL);
ALTER TABLE hallway_posts ADD CONSTRAINT ck_hallway_posts_source_present CHECK (source IS NOT NULL);

CREATE FUNCTION public.need_recorded_check() RETURNS trigger LANGUAGE plpgsql {PIN} AS $$
DECLARE entity text := CASE TG_TABLE_NAME WHEN 'absences' THEN 'ABSENCE' ELSE 'HALLWAY_POST' END; recorded boolean;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        recorded := EXISTS (SELECT 1 FROM public.record_changes c JOIN public.operations o ON o.id = c.operation_id
                             WHERE c.entity_type = entity AND c.entity_id = NEW.id AND o.txid = txid_current());
    ELSIF TG_TABLE_NAME = 'absences' THEN
        recorded := EXISTS (SELECT 1 FROM public.record_changes c JOIN public.operations o ON o.id = c.operation_id
                             WHERE o.id = NEW.created_operation_id AND o.txid = txid_current()
                               AND c.entity_type = entity AND c.entity_id = NEW.id AND c.action IN ('CREATE', 'CORRECT'));
    ELSE
        recorded := EXISTS (SELECT 1 FROM public.operations o WHERE o.id = NEW.generated_operation_id AND o.txid = txid_current());
    END IF;
    IF NOT recorded THEN
        RAISE EXCEPTION '% %: % without its operation in the same transaction', TG_TABLE_NAME, NEW.id, TG_OP
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_need_recorded';
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER trg_absences_created AFTER INSERT ON absences
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.need_recorded_check();
CREATE CONSTRAINT TRIGGER trg_hallway_posts_created AFTER INSERT ON hallway_posts
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.need_recorded_check();
CREATE CONSTRAINT TRIGGER trg_absences_recorded
    AFTER UPDATE OF date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, observations, status ON absences
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN ((OLD.date, OLD.timeslot_id, OLD.absent_teacher_id, OLD.class_group_id, OLD.classroom_id, OLD.task_left, OLD.observations, OLD.status)
          IS DISTINCT FROM
          (NEW.date, NEW.timeslot_id, NEW.absent_teacher_id, NEW.class_group_id, NEW.classroom_id, NEW.task_left, NEW.observations, NEW.status))
    EXECUTE FUNCTION public.need_recorded_check();
CREATE CONSTRAINT TRIGGER trg_hallway_posts_recorded AFTER UPDATE OF date, timeslot_id, post, status ON hallway_posts
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN ((OLD.date, OLD.timeslot_id, OLD.post, OLD.status) IS DISTINCT FROM (NEW.date, NEW.timeslot_id, NEW.post, NEW.status))
    EXECUTE FUNCTION public.need_recorded_check();
"""

DROP_LEDGER_SQL = """
DROP TRIGGER trg_hallway_posts_recorded ON hallway_posts;
DROP TRIGGER trg_absences_recorded ON absences;
DROP TRIGGER trg_hallway_posts_created ON hallway_posts;
DROP TRIGGER trg_absences_created ON absences;
DROP FUNCTION public.need_recorded_check();
ALTER TABLE hallway_posts DROP CONSTRAINT ck_hallway_posts_source_present;
ALTER TABLE absences DROP CONSTRAINT ck_absences_source_present;
DROP TRIGGER trg_hallway_posts_projected ON hallway_posts;
DROP TRIGGER trg_absences_projected ON absences;
DROP FUNCTION public.need_reject_projected_write();
"""

UNCLASSIFIED_SQL = """
SELECT 'absences ' || id FROM absences WHERE source IS NULL
UNION ALL
SELECT 'hallway_posts ' || id FROM hallway_posts WHERE source IS NULL
"""

# ------------------------------------------------------------------ load
LOAD_SQL = f"""
CREATE FUNCTION public.load_adjustment_operation() RETURNS trigger LANGUAGE plpgsql {PIN} AS $$
DECLARE o public.operations%ROWTYPE;
BEGIN
    SELECT * INTO o FROM public.operations WHERE id = NEW.operation_id;
    IF NEW.kind = 'MANUAL' AND (o.actor_type IS DISTINCT FROM 'ADMIN' OR o.reason IS NULL OR btrim(o.reason) = '') THEN
        RAISE EXCEPTION 'a MANUAL load adjustment requires an ADMIN operation with a reason'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_load_adjustments_operation';
    ELSIF NEW.kind = 'LEGACY_OPENING_BALANCE' AND o.actor_type IS DISTINCT FROM 'LEGACY' THEN
        RAISE EXCEPTION 'opening balances are only written by the history migration'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_load_adjustments_operation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER trg_load_adjustments_operation BEFORE INSERT ON load_adjustments
    FOR EACH ROW EXECUTE FUNCTION public.load_adjustment_operation();

CREATE VIEW v_teacher_load AS
SELECT x.teacher_id, x.activity_type, x.timeslot_id, sum(x.amount) AS load FROM (
    SELECT l.teacher_id, l.activity_type, CASE WHEN l.activity_type = 'SUBSTITUTION' THEN l.timeslot_id END AS timeslot_id, l.amount
      FROM load_adjustments l
    UNION ALL
    SELECT d.teacher_id, d.activity_type, CASE WHEN d.activity_type = 'SUBSTITUTION' THEN d.timeslot_id END, COALESCE(d.weight, 0)
      FROM duty_assignments d WHERE d.status IN ('ASSIGNED', 'COMPLETED')) x
GROUP BY x.teacher_id, x.activity_type, x.timeslot_id;
"""

DROP_LOAD_SQL = """
DROP VIEW v_teacher_load;
DROP TRIGGER trg_load_adjustments_operation ON load_adjustments;
DROP FUNCTION public.load_adjustment_operation();
"""


def refuse_if_projection_diverges(bind) -> None:
    rows = [row[0] for row in bind.exec_driver_sql(DIVERGENT_SQL)]
    if rows:
        raise ProjectionMigrationError(f'015_projection_and_ledgers refused: {len(rows)} need(s) whose old column is not the live assignment '
                                       f'({", ".join(rows[:20])}). Nothing was changed.')


def refuse_if_unclassified(bind) -> None:
    rows = [row[0] for row in bind.exec_driver_sql(UNCLASSIFIED_SQL)]
    if rows:
        raise ProjectionMigrationError(f'015_projection_and_ledgers refused: {len(rows)} need(s) without source '
                                       f'({", ".join(rows[:20])}). Nothing was changed.')


def refuse_if_written_after_the_backfill(bind) -> None:
    written = bind.exec_driver_sql("SELECT count(*) FROM operations WHERE kind <> 'LEGACY_MIGRATION'").scalar()
    if written:
        raise ProjectionMigrationError(f'Refusing to downgrade 015_projection_and_ledgers: {written} operation(s) were written after the '
                                       'history migration and would lose data. Nothing was changed. Restore a dump instead (docs/rollback.md).')


def apply_downgrade() -> None:
    op.execute(SETTLE_SQL)
    op.execute(DROP_LOAD_SQL)
    op.execute(DROP_LEDGER_SQL)
    op.execute(DROP_PROJECTION_SQL)
    op.execute(DROP_NEEDS_SQL)
    op.execute(DROP_OPERATIONS_SQL)


def upgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    op.execute(SETTLE_SQL)
    op.execute(OPERATIONS_SQL)
    op.execute(NEEDS_SQL)
    refuse_if_unclassified(op.get_bind())
    refuse_if_projection_diverges(op.get_bind())
    op.execute(PROJECTION_SQL)
    op.execute(LEDGER_SQL)
    op.execute(LOAD_SQL)


def downgrade():
    if op.get_bind().dialect.name != 'postgresql': return
    refuse_if_written_after_the_backfill(op.get_bind())
    apply_downgrade()

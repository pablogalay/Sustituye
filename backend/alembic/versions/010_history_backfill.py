"""classify the pre-existing data as LEGACY history (backfill) and enable the guards

What it does, in one transaction (any failed check aborts and rolls everything back):

1. Pre-flight checks. Aborts (nothing is changed) when the data cannot be classified
   without inventing or losing information: records dated after the active year
   (2027-08-31), a substitute equal to the absent teacher, a non-positive corridor weight,
   a teacher holding two activities in the same date and session, or a legacy history
   that would start on 2026-08-31 (a one-day year is not representable).
2. Academic years: a CLOSED, is_legacy year 'LEGACY' from the earliest real record before
   2026-09-01 up to 2026-08-31 (only if such records exist), and the ACTIVE year
   '2026-2027' (2026-09-01 .. 2027-08-31).
3. One operation LEGACY_MIGRATION (actor LEGACY) that every backfilled row points to.
4. absences: status ACTIVE, source LEGACY, academic year from the date. created_at, ids
   and every original column are untouched; no author is invented (created_operation_id
   stays NULL).
5. hallway_posts: status ACTIVE, source LEGACY (= partially reconstructible: before
   Phase 0 the roster could be recomputed when viewed), academic year from the date.
   generated_at/generated_operation_id stay NULL (unknown).
6. availability: academic year = the active one; valid_from stays NULL (start unknown),
   valid_to NULL (still in force).
7. duty_assignments, mode LEGACY, one per known current holder:
   - absences with substitute_teacher_id -> SUBSTITUTION, availability_type NULL,
     weight NULL (the per-assignment weight was never stored; the load lives in the
     opening balances), assigned_at NULL (unknown).
   - hallway posts with teacher_id -> HALLWAY, weight copied from hallway_posts.weight:
     since 006 it is written with the teacher's duty_weight at assignment time, and rows
     older than 006 got 1, the only weight that existed then (duty_weight was introduced
     by the same migration with default 1). It is the value the current corridor counter
     sums, so it is preserved, not inferred.
   - sessions already ended (date + end_time in Europe/Madrid <= now) -> COMPLETED with
     completion_evidence LEGACY_RECORD and end_reason LEGACY_SESSION_ENDED, closed by the
     migration operation, closed_at NULL (the real moment is unknown). Others stay
     ASSIGNED. Nothing says the activity was performed.
   Deleted absences, earlier reassignments and email_logs are NOT used: that history does
   not exist before this migration.
8. load_adjustments: one LEGACY_OPENING_BALANCE per assignment_statistics row (same
   teacher, session and amount) in the active year. assignment_statistics is untouched.
9. Invariants (abort on any difference): ids/rows of absences, posts and availability
   unchanged; one assignment per current holder with the same teacher; counters per
   teacher and session == opening balances + weights of live assignments (legacy weights
   are NULL); corridor weight sums per teacher unchanged; every record has a year that
   contains its date; no simultaneous activities (exclusion constraint checked now).
10. Enables the duty_assignments transition guard.

Revision ID: 010_history_backfill
Revises: 009_history_schema
Create Date: 2026-12-06
"""
from alembic import op

revision = '010_history_backfill'
down_revision = '009_history_schema'
branch_labels = None
depends_on = None

ACTIVE_CODE, ACTIVE_NAME, ACTIVE_START, ACTIVE_END = '2026-2027', 'Curso 2026/27', '2026-09-01', '2027-08-31'
LEGACY_CODE, LEGACY_NAME = 'LEGACY', 'Histórico anterior al curso 2026/27'

SESSION_ENDED = "((d.need_date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= now()"


class HistoryMigrationError(RuntimeError):
    pass


def _rows(sql: str):
    return op.get_bind().exec_driver_sql(sql).all()


def _scalar(sql: str):
    return op.get_bind().exec_driver_sql(sql).scalar()


def _abort_if(rows, message: str) -> None:
    if rows:
        sample = '; '.join(str(tuple(r)) for r in rows[:20])
        raise HistoryMigrationError(f'010_history_backfill aborted: {message}. {len(rows)} case(s), e.g. {sample}')


def _preflight() -> None:
    if _scalar('SELECT EXISTS (SELECT 1 FROM academic_years) OR EXISTS (SELECT 1 FROM operations)'):
        raise HistoryMigrationError('010_history_backfill aborted: the history tables already contain data')
    _abort_if(_rows(f"SELECT 'absence', id, date FROM absences WHERE date > DATE '{ACTIVE_END}' "
                    f"UNION ALL SELECT 'hallway_post', id, date FROM hallway_posts WHERE date > DATE '{ACTIVE_END}' ORDER BY 3, 2"),
              f'records dated after the active academic year ({ACTIVE_END}) cannot be assigned to any year; '
              'they were not deleted nor moved. Review them (test data?) and decide before migrating')
    _abort_if(_rows('SELECT id, date, timeslot_id, absent_teacher_id FROM absences WHERE substitute_teacher_id = absent_teacher_id ORDER BY id'),
              'absences whose substitute is the absent teacher')
    _abort_if(_rows('SELECT id, date, timeslot_id, teacher_id, weight FROM hallway_posts WHERE teacher_id IS NOT NULL AND NOT (weight > 0) ORDER BY id'),
              'staffed corridor posts with a non-positive weight (no justified weight to preserve)')
    _abort_if(_rows("""
        WITH live AS (
            SELECT substitute_teacher_id AS teacher_id, date, timeslot_id, 'absence ' || id AS what FROM absences WHERE substitute_teacher_id IS NOT NULL
            UNION ALL
            SELECT teacher_id, date, timeslot_id, 'hallway_post ' || id FROM hallway_posts WHERE teacher_id IS NOT NULL)
        SELECT teacher_id, date, timeslot_id, string_agg(what, ', ' ORDER BY what) FROM live
        GROUP BY teacher_id, date, timeslot_id HAVING count(*) > 1 ORDER BY date, timeslot_id, teacher_id"""),
              'a teacher holds more than one activity in the same date and session; '
              'the history cannot record both as valid. Resolve the conflict explicitly before migrating')
    legacy_start = _scalar(f"SELECT min(date) FROM (SELECT date FROM absences UNION ALL SELECT date FROM hallway_posts) d WHERE date < DATE '{ACTIVE_START}'")
    if legacy_start is not None and str(legacy_start) == '2026-08-31':
        raise HistoryMigrationError('010_history_backfill aborted: the only legacy records are dated 2026-08-31; '
                                    'a one-day legacy year violates ends_on > starts_on. Decide how to represent it')


def _snapshot() -> None:
    op.execute("""
        CREATE TEMP TABLE pre_absences ON COMMIT DROP AS SELECT id, date, timeslot_id, absent_teacher_id, class_group_id, classroom_id,
            task_left, observations, substitute_teacher_id, created_at FROM absences;
        CREATE TEMP TABLE pre_hallway ON COMMIT DROP AS SELECT id, date, timeslot_id, post, teacher_id, weight FROM hallway_posts;
        CREATE TEMP TABLE pre_availability ON COMMIT DROP AS SELECT id, teacher_id, timeslot_id, duty_type FROM availability;
        CREATE TEMP TABLE pre_statistics ON COMMIT DROP AS SELECT teacher_id, timeslot_id, assignment_count FROM assignment_statistics;
    """)


def _backfill() -> None:
    op.execute(f"""
        INSERT INTO academic_years (code, name, starts_on, ends_on, status, is_legacy, activated_at, closed_at)
        SELECT '{LEGACY_CODE}', '{LEGACY_NAME}', min(date), DATE '{ACTIVE_START}' - 1, 'CLOSED', true, NULL, now()
        FROM (SELECT date FROM absences UNION ALL SELECT date FROM hallway_posts) d
        WHERE date < DATE '{ACTIVE_START}'
        HAVING count(*) > 0;

        INSERT INTO academic_years (code, name, starts_on, ends_on, status, is_legacy, activated_at, closed_at)
        VALUES ('{ACTIVE_CODE}', '{ACTIVE_NAME}', DATE '{ACTIVE_START}', DATE '{ACTIVE_END}', 'ACTIVE', false, now(), NULL);

        INSERT INTO operations (occurred_at, kind, actor_type, actor_label, reason)
        VALUES (now(), 'LEGACY_MIGRATION', 'LEGACY', 'alembic 010_history_backfill',
                'Clasificación del estado existente como historial LEGACY (Fase 1B). No existe historial anterior a esta migración: '
                'las ausencias borradas, las reasignaciones previas y los autores no se reconstruyen.');

        CREATE TEMP TABLE legacy_ctx ON COMMIT DROP AS
        SELECT (SELECT id FROM operations WHERE kind = 'LEGACY_MIGRATION') AS op_id,
               (SELECT id FROM academic_years WHERE code = '{ACTIVE_CODE}') AS active_year_id;

        UPDATE absences a SET academic_year_id = y.id, status = 'ACTIVE', source = 'LEGACY'
        FROM academic_years y WHERE a.date BETWEEN y.starts_on AND y.ends_on;

        UPDATE hallway_posts h SET academic_year_id = y.id, status = 'ACTIVE', source = 'LEGACY'
        FROM academic_years y WHERE h.date BETWEEN y.starts_on AND y.ends_on;

        UPDATE availability SET academic_year_id = (SELECT active_year_id FROM legacy_ctx);

        INSERT INTO duty_assignments (academic_year_id, activity_type, absence_id, session_date, timeslot_id, teacher_id, mode,
            availability_type, weight, status, end_reason, completion_evidence, opened_operation_id, closed_operation_id,
            assigned_at, closed_at)
        SELECT d.academic_year_id, 'SUBSTITUTION', d.id, d.need_date, d.timeslot_id, d.substitute_teacher_id, 'LEGACY',
            NULL, NULL,
            CASE WHEN {SESSION_ENDED} THEN 'COMPLETED' ELSE 'ASSIGNED' END,
            CASE WHEN {SESSION_ENDED} THEN 'LEGACY_SESSION_ENDED' END,
            CASE WHEN {SESSION_ENDED} THEN 'LEGACY_RECORD' END,
            ctx.op_id,
            CASE WHEN {SESSION_ENDED} THEN ctx.op_id END,
            NULL, NULL
        FROM (SELECT id, date AS need_date, timeslot_id, academic_year_id, substitute_teacher_id FROM absences
              WHERE substitute_teacher_id IS NOT NULL) d
        JOIN timeslots ts ON ts.id = d.timeslot_id CROSS JOIN legacy_ctx ctx
        ORDER BY d.id;

        INSERT INTO duty_assignments (academic_year_id, activity_type, hallway_post_id, session_date, timeslot_id, teacher_id, mode,
            availability_type, weight, status, end_reason, completion_evidence, opened_operation_id, closed_operation_id,
            assigned_at, closed_at)
        SELECT d.academic_year_id, 'HALLWAY', d.id, d.need_date, d.timeslot_id, d.teacher_id, 'LEGACY',
            NULL, d.weight,
            CASE WHEN {SESSION_ENDED} THEN 'COMPLETED' ELSE 'ASSIGNED' END,
            CASE WHEN {SESSION_ENDED} THEN 'LEGACY_SESSION_ENDED' END,
            CASE WHEN {SESSION_ENDED} THEN 'LEGACY_RECORD' END,
            ctx.op_id,
            CASE WHEN {SESSION_ENDED} THEN ctx.op_id END,
            NULL, NULL
        FROM (SELECT id, date AS need_date, timeslot_id, academic_year_id, teacher_id, weight FROM hallway_posts
              WHERE teacher_id IS NOT NULL) d
        JOIN timeslots ts ON ts.id = d.timeslot_id CROSS JOIN legacy_ctx ctx
        ORDER BY d.id;

        INSERT INTO load_adjustments (academic_year_id, teacher_id, activity_type, timeslot_id, amount, kind, operation_id)
        SELECT ctx.active_year_id, s.teacher_id, 'SUBSTITUTION', s.timeslot_id, s.assignment_count, 'LEGACY_OPENING_BALANCE', ctx.op_id
        FROM assignment_statistics s CROSS JOIN legacy_ctx ctx
        ORDER BY s.teacher_id, s.timeslot_id;
    """)


INVARIANTS = (
    ('absences changed (ids, rows or original columns)', """
        (SELECT id, date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, observations, substitute_teacher_id, created_at FROM absences
         EXCEPT SELECT * FROM pre_absences)
        UNION ALL
        (SELECT * FROM pre_absences EXCEPT
         SELECT id, date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, observations, substitute_teacher_id, created_at FROM absences)"""),
    ('hallway posts changed (ids, rows, holders or weights)', """
        (SELECT id, date, timeslot_id, post, teacher_id, weight FROM hallway_posts EXCEPT SELECT * FROM pre_hallway)
        UNION ALL (SELECT * FROM pre_hallway EXCEPT SELECT id, date, timeslot_id, post, teacher_id, weight FROM hallway_posts)"""),
    ('availability changed', """
        (SELECT id, teacher_id, timeslot_id, duty_type FROM availability EXCEPT SELECT * FROM pre_availability)
        UNION ALL (SELECT * FROM pre_availability EXCEPT SELECT id, teacher_id, timeslot_id, duty_type FROM availability)"""),
    ('assignment_statistics changed', """
        (SELECT teacher_id, timeslot_id, assignment_count FROM assignment_statistics EXCEPT SELECT * FROM pre_statistics)
        UNION ALL (SELECT * FROM pre_statistics EXCEPT SELECT teacher_id, timeslot_id, assignment_count FROM assignment_statistics)"""),
    ('records without a valid academic year, or outside it', """
        SELECT 'absence', a.id FROM absences a LEFT JOIN academic_years y ON y.id = a.academic_year_id
        WHERE y.id IS NULL OR a.date NOT BETWEEN y.starts_on AND y.ends_on OR a.status IS DISTINCT FROM 'ACTIVE' OR a.source IS DISTINCT FROM 'LEGACY'
        UNION ALL
        SELECT 'hallway_post', h.id FROM hallway_posts h LEFT JOIN academic_years y ON y.id = h.academic_year_id
        WHERE y.id IS NULL OR h.date NOT BETWEEN y.starts_on AND y.ends_on OR h.status IS DISTINCT FROM 'ACTIVE' OR h.source IS DISTINCT FROM 'LEGACY'
        UNION ALL
        SELECT 'availability', v.id FROM availability v LEFT JOIN academic_years y ON y.id = v.academic_year_id
        WHERE y.status IS DISTINCT FROM 'ACTIVE' OR v.valid_from IS NOT NULL OR v.valid_to IS NOT NULL"""),
    ('legacy records dated on/after the active year start, or active records before it', f"""
        SELECT 'absence', a.id FROM absences a JOIN academic_years y ON y.id = a.academic_year_id
        WHERE (y.is_legacy AND a.date >= DATE '{ACTIVE_START}') OR (NOT y.is_legacy AND a.date < DATE '{ACTIVE_START}')
        UNION ALL
        SELECT 'hallway_post', h.id FROM hallway_posts h JOIN academic_years y ON y.id = h.academic_year_id
        WHERE (y.is_legacy AND h.date >= DATE '{ACTIVE_START}') OR (NOT y.is_legacy AND h.date < DATE '{ACTIVE_START}')"""),
    ('substitutes not mirrored by exactly one live LEGACY assignment', """
        SELECT a.id FROM absences a
        LEFT JOIN duty_assignments d ON d.absence_id = a.id
        GROUP BY a.id, a.substitute_teacher_id
        HAVING count(d.id) <> (a.substitute_teacher_id IS NOT NULL)::int
            OR coalesce(bool_or(d.teacher_id IS DISTINCT FROM a.substitute_teacher_id OR d.status NOT IN ('ASSIGNED','COMPLETED')
                       OR d.mode <> 'LEGACY' OR d.weight IS NOT NULL OR d.availability_type IS NOT NULL OR d.assigned_at IS NOT NULL)
                       FILTER (WHERE d.id IS NOT NULL), false)"""),
    ('corridor holders not mirrored by exactly one live LEGACY assignment', """
        SELECT h.id FROM hallway_posts h
        LEFT JOIN duty_assignments d ON d.hallway_post_id = h.id
        GROUP BY h.id, h.teacher_id, h.weight
        HAVING count(d.id) <> (h.teacher_id IS NOT NULL)::int
            OR coalesce(bool_or(d.teacher_id IS DISTINCT FROM h.teacher_id OR d.weight IS DISTINCT FROM h.weight
                       OR d.status NOT IN ('ASSIGNED','COMPLETED') OR d.mode <> 'LEGACY' OR d.assigned_at IS NOT NULL)
                       FILTER (WHERE d.id IS NOT NULL), false)"""),
    ('completed/assigned classification does not match the session end', """
        SELECT d.id FROM duty_assignments d JOIN timeslots ts ON ts.id = d.timeslot_id
        WHERE (d.status = 'COMPLETED') <> (((d.session_date + ts.end_time) AT TIME ZONE 'Europe/Madrid') <= now())
           OR (d.status = 'COMPLETED' AND (d.completion_evidence <> 'LEGACY_RECORD' OR d.closed_at IS NOT NULL))"""),
    ('substitution counters differ from opening balances + assignment weights', """
        WITH expected AS (
            SELECT teacher_id, timeslot_id, sum(amount) AS total FROM (
                SELECT teacher_id, timeslot_id, amount FROM load_adjustments WHERE activity_type = 'SUBSTITUTION'
                UNION ALL
                SELECT teacher_id, timeslot_id, weight FROM duty_assignments
                WHERE activity_type = 'SUBSTITUTION' AND status IN ('ASSIGNED','COMPLETED') AND weight IS NOT NULL) x
            GROUP BY teacher_id, timeslot_id)
        SELECT coalesce(s.teacher_id, e.teacher_id), coalesce(s.timeslot_id, e.timeslot_id), s.assignment_count, e.total
        FROM pre_statistics s FULL JOIN expected e ON e.teacher_id = s.teacher_id AND e.timeslot_id = s.timeslot_id
        WHERE s.assignment_count IS DISTINCT FROM e.total"""),
    ('opening balances are not one-to-one with assignment_statistics', """
        SELECT s.teacher_id, s.timeslot_id FROM pre_statistics s
        LEFT JOIN load_adjustments l ON l.teacher_id = s.teacher_id AND l.timeslot_id = s.timeslot_id AND l.kind = 'LEGACY_OPENING_BALANCE'
        GROUP BY s.teacher_id, s.timeslot_id, s.assignment_count
        HAVING count(l.id) <> 1 OR max(l.amount) IS DISTINCT FROM s.assignment_count
        UNION ALL
        SELECT teacher_id, timeslot_id FROM load_adjustments
        GROUP BY teacher_id, timeslot_id HAVING count(*) > 1"""),
    ('corridor load per teacher differs from the legacy weights', """
        WITH before AS (SELECT teacher_id, sum(weight) AS total FROM pre_hallway WHERE teacher_id IS NOT NULL GROUP BY teacher_id),
             after AS (SELECT teacher_id, sum(weight) AS total FROM duty_assignments
                       WHERE activity_type = 'HALLWAY' AND status IN ('ASSIGNED','COMPLETED') GROUP BY teacher_id)
        SELECT coalesce(b.teacher_id, a.teacher_id), b.total, a.total FROM before b FULL JOIN after a ON a.teacher_id = b.teacher_id
        WHERE b.total IS DISTINCT FROM a.total"""),
)


def _verify() -> None:
    for message, sql in INVARIANTS:
        _abort_if(_rows(sql), f'invariant failed: {message}')
    # The deferred exclusion constraint is checked now, inside the migration, instead of at COMMIT.
    op.execute('SET CONSTRAINTS ex_duty_assignments_teacher_session IMMEDIATE')
    op.execute('SET CONSTRAINTS ex_duty_assignments_teacher_session DEFERRED')


def upgrade():
    _preflight()
    _snapshot()
    _backfill()
    _verify()
    op.execute('ALTER TABLE duty_assignments ENABLE TRIGGER trg_duty_assignments_guard')


def downgrade():
    """Removes only what the backfill created. Refuses if history written after it exists
    (it would be lost) - downgrading is for a database where only the migration ran."""
    blockers = _rows("""
        SELECT 'operations', count(*) FROM operations WHERE kind <> 'LEGACY_MIGRATION' HAVING count(*) > 0
        UNION ALL SELECT 'record_changes', count(*) FROM record_changes HAVING count(*) > 0
        UNION ALL SELECT 'duty_assignments (non-legacy)', count(*) FROM duty_assignments WHERE mode <> 'LEGACY' HAVING count(*) > 0
        UNION ALL SELECT 'load_adjustments (manual)', count(*) FROM load_adjustments WHERE kind <> 'LEGACY_OPENING_BALANCE' HAVING count(*) > 0
        UNION ALL SELECT 'academic_years (other)', count(*) FROM academic_years WHERE code NOT IN ('LEGACY', '2026-2027') HAVING count(*) > 0
        UNION ALL SELECT 'absences (non-legacy source)', count(*) FROM absences WHERE source IS NOT NULL AND source <> 'LEGACY' HAVING count(*) > 0""")
    if blockers:
        raise HistoryMigrationError(f'Refusing to downgrade 010_history_backfill: history written after the backfill exists {blockers}')
    op.execute("""
        ALTER TABLE duty_assignments DISABLE TRIGGER trg_duty_assignments_guard;
        ALTER TABLE duty_assignments DISABLE TRIGGER trg_duty_assignments_no_delete;
        ALTER TABLE load_adjustments DISABLE TRIGGER trg_load_adjustments_append_only;
        ALTER TABLE operations DISABLE TRIGGER trg_operations_append_only;
        ALTER TABLE academic_years DISABLE TRIGGER trg_academic_years_guard;
        ALTER TABLE absences DISABLE TRIGGER trg_absences_academic_year;
        ALTER TABLE absences DISABLE TRIGGER trg_absences_touch;
        ALTER TABLE hallway_posts DISABLE TRIGGER trg_hallway_posts_academic_year;
        ALTER TABLE absences DISABLE TRIGGER trg_absences_provenance;
        ALTER TABLE hallway_posts DISABLE TRIGGER trg_hallway_posts_provenance;

        DELETE FROM duty_assignments;
        DELETE FROM load_adjustments;
        UPDATE absences SET academic_year_id = NULL, status = 'ACTIVE', source = NULL, updated_at = NULL;
        UPDATE hallway_posts SET academic_year_id = NULL, status = 'ACTIVE', source = NULL;
        UPDATE availability SET academic_year_id = NULL, valid_from = NULL, valid_to = NULL;
        DELETE FROM academic_years;
        DELETE FROM operations;

        ALTER TABLE duty_assignments ENABLE TRIGGER trg_duty_assignments_no_delete;
        ALTER TABLE load_adjustments ENABLE TRIGGER trg_load_adjustments_append_only;
        ALTER TABLE operations ENABLE TRIGGER trg_operations_append_only;
        ALTER TABLE academic_years ENABLE TRIGGER trg_academic_years_guard;
        ALTER TABLE absences ENABLE TRIGGER trg_absences_academic_year;
        ALTER TABLE absences ENABLE TRIGGER trg_absences_touch;
        ALTER TABLE hallway_posts ENABLE TRIGGER trg_hallway_posts_academic_year;
        ALTER TABLE absences ENABLE TRIGGER trg_absences_provenance;
        ALTER TABLE hallway_posts ENABLE TRIGGER trg_hallway_posts_provenance;
    """)

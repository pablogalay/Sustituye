"""Read-only verifier of the history invariants (Phase 1B).

    DATABASE_URL=... python -m app.history_check

Runs only SELECTs inside a transaction that is rolled back. Exit code 0 when every check
passes, 1 otherwise. Two kinds of checks:

* integrity: must always hold (years containing their records, no simultaneous live
  activities, one live assignment per need, a single active year; since migration 014 the
  hours copied into every assignment and its real-time exclusivity).
* legacy anomalies (Phase 1B.1, informative): impossible dates/sessions and real-time
  conflicts among records the backfill marked LEGACY. Kept unchanged; never fail.
  The same checks on non-LEGACY records are integrity checks.
* drift: the counters of assignment_statistics, frozen since Phase 1C.2, against what the
  backfill took from them. A difference means that something wrote the frozen table.

Since 1C.2 (migration 015) the old columns are a projection of the live assignment, every need
has a source and every operation an effect: all of that is integrity. The command also checks
the privileges of the application role (design 6.7), whatever role runs it.
"""
import sys
from sqlalchemy import text
from .database import engine

from .core.startup_checks import privilege_differences
from .core.temporal import assignment_queries, temporal_queries

_T = temporal_queries()
_A = assignment_queries()

INTEGRITY = {
    'records inside the academic year they belong to': """
        SELECT 'absence' AS kind, a.id FROM absences a JOIN academic_years y ON y.id = a.academic_year_id WHERE a.date NOT BETWEEN y.starts_on AND y.ends_on
        UNION ALL SELECT 'hallway_post', h.id FROM hallway_posts h JOIN academic_years y ON y.id = h.academic_year_id WHERE h.date NOT BETWEEN y.starts_on AND y.ends_on""",
    'no teacher with two live activities in one session': """
        SELECT teacher_id, session_date, timeslot_id, count(*) FROM duty_assignments WHERE status IN ('ASSIGNED','COMPLETED')
        GROUP BY 1, 2, 3 HAVING count(*) > 1""",
    'at most one live assignment per need': """
        SELECT activity_type, coalesce(absence_id, hallway_post_id) AS need, count(*) FROM duty_assignments WHERE status IN ('ASSIGNED','COMPLETED')
        GROUP BY 1, 2 HAVING count(*) > 1""",
    'exactly one active academic year': "SELECT count(*) FROM academic_years WHERE status = 'ACTIVE' HAVING count(*) <> 1",
    # Phase 1B.1: migration 011 rejects these for every new or changed record, so any
    # non-LEGACY row here means a write bypassed the guards.
    'no non-LEGACY record on an impossible date/session (weekend or wrong weekday)': f"SELECT * FROM ({_T['sessions']}) s WHERE NOT legacy ORDER BY date, kind, id",
    'no teacher with overlapping activities (or working while absent) involving a non-LEGACY record':
        f"SELECT * FROM ({_T['overlaps']}) o WHERE NOT legacy ORDER BY date, teacher_id, first",
    # Phase 1C.1 (migration 014): the same exclusivity on duty_assignments, by the real interval
    # each assignment carries (the GiST, the trigger 3.6 and the ABSENT branch refuse it).
    'every assignment keeps the hours of its session': f"SELECT * FROM ({_A['session_times']}) s ORDER BY date, id",
    'no occupying assignment overlapping in real time (another one or an absence of its teacher) involving a non-LEGACY record':
        f"SELECT * FROM ({_A['assignment_overlaps']}) o WHERE NOT legacy ORDER BY date, teacher_id, first",
    # Phase 1C.2 (migration 015).
    'the old column of every need is its live assignment (projection)': """
        SELECT 'absence' AS kind, a.id, a.substitute_teacher_id AS projected, d.teacher_id AS live
        FROM absences a LEFT JOIN duty_assignments d ON d.absence_id = a.id AND d.status IN ('ASSIGNED','COMPLETED')
        WHERE a.substitute_teacher_id IS DISTINCT FROM d.teacher_id
        UNION ALL SELECT 'hallway_post', h.id, h.teacher_id, d.teacher_id
        FROM hallway_posts h LEFT JOIN duty_assignments d ON d.hallway_post_id = h.id AND d.status IN ('ASSIGNED','COMPLETED')
        WHERE h.teacher_id IS DISTINCT FROM d.teacher_id""",
    # H-06. The weight of a record of the old history may be unknown (NULL): the column keeps its own.
    'the weight of every corridor post is the one of its live assignment (projection)': """
        SELECT h.id, h.weight AS projected, d.weight AS live FROM hallway_posts h
        JOIN duty_assignments d ON d.hallway_post_id = h.id AND d.status IN ('ASSIGNED','COMPLETED')
        WHERE d.weight IS NOT NULL AND h.weight IS DISTINCT FROM d.weight""",
    'every need has a source': """
        SELECT 'absence' AS kind, id, date FROM absences WHERE source IS NULL
        UNION ALL SELECT 'hallway_post', id, date FROM hallway_posts WHERE source IS NULL""",
    'nothing is in force on a day without class (017)': """
        SELECT 'absence' AS kind, a.id, a.date FROM absences a JOIN school_closures c ON c.date = a.date AND c.cancelled_operation_id IS NULL
        WHERE a.status IS DISTINCT FROM 'CANCELLED'
        UNION ALL SELECT 'hallway_post', h.id, h.date FROM hallway_posts h JOIN school_closures c ON c.date = h.date AND c.cancelled_operation_id IS NULL
        WHERE h.status IS DISTINCT FROM 'CANCELLED'""",
    'every operation has an effect (design 7.4; BACKUP_EXPORT has none, 8.6)': """
        SELECT o.id, o.kind FROM operations o WHERE o.kind <> 'BACKUP_EXPORT'
        AND NOT EXISTS (SELECT 1 FROM record_changes r WHERE r.operation_id = o.id)
        AND NOT EXISTS (SELECT 1 FROM load_adjustments l WHERE l.operation_id = o.id)
        AND NOT EXISTS (SELECT 1 FROM idempotency_keys k WHERE k.operation_id = o.id)
        AND NOT EXISTS (SELECT 1 FROM hallway_posts h WHERE h.generated_operation_id = o.id)
        AND NOT EXISTS (SELECT 1 FROM scheduler_runs s WHERE s.operation_id = o.id)
        AND NOT EXISTS (SELECT 1 FROM school_closures c WHERE o.id IN (c.created_operation_id, c.cancelled_operation_id))
        AND NOT EXISTS (SELECT 1 FROM duty_assignments d WHERE o.id IN (d.opened_operation_id, d.closed_operation_id, d.confirmed_operation_id, d.annulled_operation_id))
        ORDER BY o.id""",
}

APPLICATION = 'sustituye_app'

# Reported, never failing: anomalies kept unchanged as history (records the backfill
# marked LEGACY). Grouped as the Phase 1B anomaly report does: data errors (impossible
# date/session) and real-time conflicts between LEGACY records. Internal ids only.
LEGACY_ANOMALIES = {
    'LEGACY data errors: date at a weekend or not on the session\'s weekday': f"SELECT * FROM ({_T['sessions']}) s WHERE legacy ORDER BY date, kind, id",
    'LEGACY conflicts: same teacher with two activities overlapping in real time': f"SELECT * FROM ({_T['overlaps']}) o WHERE legacy AND conflict = 'DOUBLE_ACTIVITY' ORDER BY date, teacher_id, first",
    'LEGACY conflicts: teacher working while absent (overlapping in real time)': f"SELECT * FROM ({_T['overlaps']}) o WHERE legacy AND conflict = 'ABSENT_AND_WORKING' ORDER BY date, teacher_id, first",
}

DRIFT = {
    'frozen counters (assignment_statistics) different from the opening balances + the weights of the assignments of the backfill': """
        WITH expected AS (
            SELECT teacher_id, timeslot_id, sum(amount) AS total FROM (
                SELECT l.teacher_id, l.timeslot_id, l.amount FROM load_adjustments l JOIN operations o ON o.id = l.operation_id
                WHERE l.activity_type = 'SUBSTITUTION' AND o.kind = 'LEGACY_MIGRATION'
                UNION ALL SELECT d.teacher_id, d.timeslot_id, d.weight FROM duty_assignments d JOIN operations o ON o.id = d.opened_operation_id
                WHERE d.activity_type = 'SUBSTITUTION' AND o.kind = 'LEGACY_MIGRATION' AND d.weight IS NOT NULL) x
            GROUP BY teacher_id, timeslot_id)
        SELECT coalesce(s.teacher_id, e.teacher_id) AS teacher_id, coalesce(s.timeslot_id, e.timeslot_id) AS timeslot_id,
               s.assignment_count AS frozen_counter, e.total AS backfill_total
        FROM assignment_statistics s FULL JOIN expected e ON e.teacher_id = s.teacher_id AND e.timeslot_id = s.timeslot_id
        WHERE s.assignment_count IS DISTINCT FROM e.total""",
}


def run(connection) -> tuple[dict, dict]:
    failures = {name: rows for name, sql in INTEGRITY.items() if (rows := connection.execute(text(sql)).all())}
    drift = {name: rows for name, sql in DRIFT.items() if (rows := connection.execute(text(sql)).all())}
    return failures, drift


def legacy_anomalies(connection) -> dict:
    """LEGACY anomalies kept as history (Phase 1B.1). Informative: they never fail."""
    return {name: rows for name, sql in LEGACY_ANOMALIES.items() if (rows := connection.execute(text(sql)).all())}


def application_role(connection) -> list[tuple]:
    """Differences between the privileges of the application role and design 6.3 (check 5 of
    6.7). None when the role does not exist here or has not been granted anything yet: a copy
    restored for reading, where the API cannot run."""
    known = connection.execute(text("""
        SELECT EXISTS (SELECT 1 FROM pg_roles r, pg_class c WHERE r.rolname = :r AND c.relnamespace = 'public'::regnamespace
                       AND c.relkind = 'r' AND CASE WHEN r.oid IS NOT NULL THEN has_table_privilege(r.oid, c.oid, 'SELECT') END)"""), {'r': APPLICATION}).scalar()
    if not known: return []
    extra, missing = privilege_differences(connection, APPLICATION)
    return [('not in the design', item) for item in extra] + [('missing', item) for item in missing]


def main() -> int:
    with engine.connect() as connection:
        with connection.begin() as transaction:
            connection.execute(text('SET TRANSACTION READ ONLY'))
            failures, drift = run(connection)
            legacy = legacy_anomalies(connection)
            if wrong := application_role(connection): failures[f'privileges of {APPLICATION} (ops/roles/grants.sql)'] = wrong
            transaction.rollback()
    for title, result in (('INTEGRITY FAILURES', failures), ('DRIFT (frozen counters)', drift),
                          ('LEGACY ANOMALIES (kept as history, informative)', legacy)):
        print(f'== {title}: {len(result)}')
        for name, rows in result.items():
            print(f'  - {name}: {len(rows)} row(s)')
            for row in rows[:20]: print(f'      {tuple(row)}')
    if not failures: print('All integrity invariants hold.')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())

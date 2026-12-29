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
* drift: until Phase 1C the services still write only the old columns
  (absences.substitute_teacher_id, hallway_posts.teacher_id, assignment_statistics). Any change they make after
  the migration is not mirrored in duty_assignments yet; these checks list those rows so
  1C can reconcile them before switching the reads to the history.
"""
import sys
from sqlalchemy import text
from .database import engine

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
}

# Reported, never failing: anomalies kept unchanged as history (records the backfill
# marked LEGACY). Grouped as the Phase 1B anomaly report does: data errors (impossible
# date/session) and real-time conflicts between LEGACY records. Internal ids only.
LEGACY_ANOMALIES = {
    'LEGACY data errors: date at a weekend or not on the session\'s weekday': f"SELECT * FROM ({_T['sessions']}) s WHERE legacy ORDER BY date, kind, id",
    'LEGACY conflicts: same teacher with two activities overlapping in real time': f"SELECT * FROM ({_T['overlaps']}) o WHERE legacy AND conflict = 'DOUBLE_ACTIVITY' ORDER BY date, teacher_id, first",
    'LEGACY conflicts: teacher working while absent (overlapping in real time)': f"SELECT * FROM ({_T['overlaps']}) o WHERE legacy AND conflict = 'ABSENT_AND_WORKING' ORDER BY date, teacher_id, first",
}

DRIFT = {
    'substitution counters differ from opening balances + live assignment weights (holds right after the migration; the pre-1C code updates only assignment_statistics)': """
        WITH expected AS (
            SELECT teacher_id, timeslot_id, sum(amount) AS total FROM (
                SELECT teacher_id, timeslot_id, amount FROM load_adjustments WHERE activity_type = 'SUBSTITUTION'
                UNION ALL SELECT teacher_id, timeslot_id, weight FROM duty_assignments
                WHERE activity_type = 'SUBSTITUTION' AND status IN ('ASSIGNED','COMPLETED') AND weight IS NOT NULL) x
            GROUP BY teacher_id, timeslot_id)
        SELECT coalesce(s.teacher_id, e.teacher_id) AS teacher_id, coalesce(s.timeslot_id, e.timeslot_id) AS timeslot_id,
               s.assignment_count AS legacy_counter, e.total AS history_counter
        FROM assignment_statistics s FULL JOIN expected e ON e.teacher_id = s.teacher_id AND e.timeslot_id = s.timeslot_id
        WHERE s.assignment_count IS DISTINCT FROM e.total""",
    'absences whose current substitute is not the live assignment (changed after the migration)': """
        SELECT a.id, a.date, a.timeslot_id, a.substitute_teacher_id AS current_substitute, d.teacher_id AS history_teacher
        FROM absences a LEFT JOIN duty_assignments d ON d.absence_id = a.id AND d.status IN ('ASSIGNED','COMPLETED')
        WHERE a.substitute_teacher_id IS DISTINCT FROM d.teacher_id""",
    'corridor posts whose current holder is not the live assignment (changed after the migration)': """
        SELECT h.id, h.date, h.timeslot_id, h.post, h.teacher_id AS current_holder, d.teacher_id AS history_teacher
        FROM hallway_posts h LEFT JOIN duty_assignments d ON d.hallway_post_id = h.id AND d.status IN ('ASSIGNED','COMPLETED')
        WHERE h.teacher_id IS DISTINCT FROM d.teacher_id""",
    'records written by the pre-1C code (no history source yet)': """
        SELECT 'absence' AS kind, id, date FROM absences WHERE source IS NULL
        UNION ALL SELECT 'hallway_post', id, date FROM hallway_posts WHERE source IS NULL""",
}


def run(connection) -> tuple[dict, dict]:
    failures = {name: rows for name, sql in INTEGRITY.items() if (rows := connection.execute(text(sql)).all())}
    drift = {name: rows for name, sql in DRIFT.items() if (rows := connection.execute(text(sql)).all())}
    return failures, drift


def legacy_anomalies(connection) -> dict:
    """LEGACY anomalies kept as history (Phase 1B.1). Informative: they never fail."""
    return {name: rows for name, sql in LEGACY_ANOMALIES.items() if (rows := connection.execute(text(sql)).all())}


def main() -> int:
    with engine.connect() as connection:
        with connection.begin() as transaction:
            connection.execute(text('SET TRANSACTION READ ONLY'))
            failures, drift = run(connection)
            legacy = legacy_anomalies(connection)
            transaction.rollback()
    for title, result in (('INTEGRITY FAILURES', failures), ('DRIFT (to reconcile in Phase 1C)', drift),
                          ('LEGACY ANOMALIES (kept as history, informative)', legacy)):
        print(f'== {title}: {len(result)}')
        for name, rows in result.items():
            print(f'  - {name}: {len(rows)} row(s)')
            for row in rows[:20]: print(f'      {tuple(row)}')
    if not failures: print('All integrity invariants hold.')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())

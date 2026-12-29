"""Read-only SQL for the Phase 1B.1 temporal anomalies, shared by app.history_check and
app.history_rehearsal (and the JSON rehearsal script). No database access at import."""

# --- Phase 1B.1: dates and real-time exclusivity -------------------------------------
# Built per schema: before migration 009 (rehearsal diagnosis) there is no status/source
# column and every record will become LEGACY; afterwards a record is LEGACY when the
# backfill marked it so (source = 'LEGACY'), and CANCELLED needs are ignored.
# The weekday comes from extract(isodow), a plain number. to_char(d, 'Day') would not depend
# on lc_time either (only its TM prefix does), but it pads the name with blanks.
_WEEKDAY = "(ARRAY['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'])[extract(isodow FROM {d})::int]"


def temporal_queries(hallway: str = 'hallway_posts', history: bool = True) -> dict[str, str]:
    """SELECTs for the temporal anomalies, each with a boolean ``legacy`` column:
    'sessions' (date not on the session's weekday, or at a weekend) and 'overlaps'
    (one teacher with two activities, or an activity and an absence, whose sessions
    overlap in real time on the same date). Read only."""
    legacy_a, legacy_h = ("a.source IS NOT DISTINCT FROM 'LEGACY'", "h.source IS NOT DISTINCT FROM 'LEGACY'") if history else ('true', 'true')
    active_a, active_h = ("a.status IS DISTINCT FROM 'CANCELLED'", "h.status IS DISTINCT FROM 'CANCELLED'") if history else ('true', 'true')
    weekday = _WEEKDAY.format(d='x.date')
    sessions = f"""
        SELECT kind, id, date, real_day, timeslot_id, session_day,
               CASE WHEN real_day IN ('Saturday', 'Sunday') THEN 'WEEKEND' ELSE 'WEEKDAY_MISMATCH' END AS problem, legacy
        FROM (SELECT 'absence' AS kind, a.id, a.date, {weekday.replace('x.', 'a.')} AS real_day, a.timeslot_id, ts.weekday AS session_day, {legacy_a} AS legacy
              FROM absences a JOIN timeslots ts ON ts.id = a.timeslot_id
              UNION ALL
              SELECT 'hallway_post', h.id, h.date, {weekday.replace('x.', 'h.')}, h.timeslot_id, ts.weekday, {legacy_h}
              FROM {hallway} h JOIN timeslots ts ON ts.id = h.timeslot_id) r
        WHERE real_day IS DISTINCT FROM session_day"""
    overlaps = f"""
        WITH act AS (
            SELECT a.substitute_teacher_id AS teacher_id, a.date, a.timeslot_id, 'SUBSTITUTION' AS role, 'absence' AS kind, a.id, {legacy_a} AS legacy
              FROM absences a WHERE a.substitute_teacher_id IS NOT NULL AND {active_a}
            UNION ALL SELECT h.teacher_id, h.date, h.timeslot_id, 'HALLWAY', 'hallway_post', h.id, {legacy_h}
              FROM {hallway} h WHERE h.teacher_id IS NOT NULL AND {active_h}
            UNION ALL SELECT a.absent_teacher_id, a.date, a.timeslot_id, 'ABSENT', 'absence', a.id, {legacy_a}
              FROM absences a WHERE {active_a})
        SELECT x.teacher_id, x.date,
               CASE WHEN 'ABSENT' IN (x.role, y.role) THEN 'ABSENT_AND_WORKING' ELSE 'DOUBLE_ACTIVITY' END AS conflict,
               x.role || ' ' || x.kind || ' ' || x.id AS first, x.timeslot_id AS first_session,
               y.role || ' ' || y.kind || ' ' || y.id AS second, y.timeslot_id AS second_session,
               x.timeslot_id = y.timeslot_id AS same_session, x.legacy AND y.legacy AS legacy
        FROM act x JOIN act y ON y.teacher_id = x.teacher_id AND y.date = x.date AND (x.role, x.kind, x.id) < (y.role, y.kind, y.id)
        JOIN timeslots sx ON sx.id = x.timeslot_id JOIN timeslots sy ON sy.id = y.timeslot_id
        WHERE sx.start_time < sy.end_time AND sy.start_time < sx.end_time AND NOT (x.role = 'ABSENT' AND y.role = 'ABSENT')"""
    return {'sessions': sessions, 'overlaps': overlaps}


# --- Phase 1C.1 (migration 014): the real intervals of duty_assignments ----------------
_OCCUPYING = "IN ('ASSIGNED','COMPLETED')"


def assignment_queries() -> dict[str, str]:
    """SELECTs over duty_assignments, only for a schema at 014 or later. 'session_times':
    assignments whose session_start/session_end are not their session's hours (014 copies
    them and the guard keeps them). 'assignment_overlaps': one teacher with two occupying
    assignments, or an occupying assignment and an absence that is not cancelled, overlapping
    in real time on the same date (design 3.1), same columns as 'overlaps'; ``legacy`` is true
    when every record involved is LEGACY, the only case the guards of 014 still allow. Read only."""
    session_times = """
        SELECT d.id, d.session_date AS date, d.timeslot_id, d.mode = 'LEGACY' AS legacy
        FROM duty_assignments d JOIN timeslots t ON t.id = d.timeslot_id
        WHERE (d.session_start, d.session_end) IS DISTINCT FROM (t.start_time, t.end_time)"""
    assignment_overlaps = f"""
        SELECT x.teacher_id, x.session_date AS date, 'DOUBLE_ACTIVITY' AS conflict,
               'ASSIGNMENT ' || x.id AS first, x.timeslot_id AS first_session,
               'ASSIGNMENT ' || y.id AS second, y.timeslot_id AS second_session,
               x.timeslot_id = y.timeslot_id AS same_session, x.mode = 'LEGACY' AND y.mode = 'LEGACY' AS legacy
        FROM duty_assignments x JOIN duty_assignments y ON y.teacher_id = x.teacher_id AND y.session_date = x.session_date AND x.id < y.id
        WHERE x.status {_OCCUPYING} AND y.status {_OCCUPYING}
          AND x.session_start < y.session_end AND y.session_start < x.session_end
        UNION ALL
        SELECT x.teacher_id, x.session_date, 'ABSENT_AND_WORKING', 'ASSIGNMENT ' || x.id, x.timeslot_id,
               'ABSENT absence ' || a.id, a.timeslot_id, x.timeslot_id = a.timeslot_id,
               x.mode = 'LEGACY' AND a.source IS NOT DISTINCT FROM 'LEGACY'
        FROM duty_assignments x
        JOIN absences a ON a.absent_teacher_id = x.teacher_id AND a.date = x.session_date AND a.status IS DISTINCT FROM 'CANCELLED'
        JOIN timeslots t ON t.id = a.timeslot_id
        WHERE x.status {_OCCUPYING} AND x.session_start < t.end_time AND t.start_time < x.session_end"""
    return {'session_times': session_times, 'assignment_overlaps': assignment_overlaps}

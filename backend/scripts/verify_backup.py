"""Offline verifier of a backup in format 2 (design v3.1, 8.4; step b11). No database.

    cd backend
    python -m scripts.verify_backup sustituye-backup-v2-<UTC>-<rev>.json.age --identity custodio.key
    python -m scripts.verify_backup copia.json            # an already decrypted file

``--identity`` is an age identity file (``age-keygen`` format: ``#`` comment lines and the
secret key line). It is read only to decrypt in memory; nothing is written or printed.

Checks, in order (each finding has a stable code):

1. format and manifest (V-FORMAT, V-MANIFEST); a format 1 file is reported as
   ``complete: false`` (V-FORMAT-V1): it is never a valid backup;
2. tables, columns and counts (V-TABLES, V-COLUMNS, V-NULL, V-COUNT, V-PK);
3. per-table and global hashes (V-TABLE-HASH, V-GLOBAL-HASH), with the canonical form of
   app/backup_format.py, the very module the export uses;
4. referential closure (V-FK): every foreign key of the file points at a row of the file,
   including the composite keys of migration 009 (duty assignment -> absence / corridor post
   with the same date, session and academic year) and the polymorphic reference of
   record_changes (entity_type + entity_id);
5. the CHECK constraints of the schema at revision 017 (V-CHECK, with the constraint name);
6. history invariants: at most one live assignment per need (V-LIVE), one live activity per
   teacher and session (V-TEACHER-SESSION), no two occupying non-LEGACY assignments of one
   teacher overlapping in real time, [session_start, session_end) on the same date
   (V-REAL-TIME, the offline equivalent of ex_duty_assignments_real_time, migration 014),
   at most one ACTIVE academic year (V-ACTIVE-YEAR),
   absences and corridor posts inside their academic year (V-YEAR-RANGE), and the projection
   (absences.substitute_teacher_id, hallway_posts.teacher_id) equal to the live assignment
   (V-PROJECTION), and nothing in force on a day without class, marked once (V-CLOSURE). In a file exported before revision 015 the last one is only a WARNING
   (W-PROJECTION): the code of then wrote the projection alone;
7. sequences (V-SEQUENCE): one per table with a serial id; if ``is_called``,
   ``last_value >= MAX(id)``; if not called, the table is empty or ``MAX(id) < start_value``.

Foreign keys and CHECKs are DECLARED in this script, not read from the SQLAlchemy models:
the models do not map the composite keys of 009, the polymorphic reference, nor most of the
CHECKs (they live in the migrations), and the verifier must not depend on the application
code it is checking. tests/integration/test_verify_backup_pg.py compares both declarations
with pg_constraint of a database at head, so a constraint added by a migration and not
declared here makes that test fail.

Output: codes, table and constraint names and internal ids only; never a value of a row.
Exit codes: 0 valid (warnings allowed), 2 invalid, 4 execution error (unreadable file,
missing or wrong identity, not JSON).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path: sys.path.insert(0, str(BACKEND_DIR))

from app.backup_format import EXPORT_TABLES, FORMAT, FORMAT_VERSION, global_sha256, sha256_of, tables_at  # noqa: E402  (stdlib only)

VALID, INVALID, ERROR = 0, 2, 4
AGE_HEADERS = (b'age-encryption.org/v1', b'-----BEGIN AGE ENCRYPTED FILE-----')
LIVE = ('ASSIGNED', 'COMPLETED')

# ------------------------------------------------------------------ declared foreign keys
# (table, columns, referenced table, referenced columns). MATCH SIMPLE, as in PostgreSQL: a key
# with any NULL column is not checked.
FOREIGN_KEYS = (
    ('availability', ('teacher_id',), 'teachers', ('id',)),
    ('availability', ('timeslot_id',), 'timeslots', ('id',)),
    ('availability', ('academic_year_id',), 'academic_years', ('id',)),
    ('assignment_statistics', ('teacher_id',), 'teachers', ('id',)),
    ('assignment_statistics', ('timeslot_id',), 'timeslots', ('id',)),
    ('operations', ('actor_teacher_id',), 'teachers', ('id',)),
    ('absences', ('timeslot_id',), 'timeslots', ('id',)),
    ('absences', ('absent_teacher_id',), 'teachers', ('id',)),
    ('absences', ('class_group_id',), 'class_groups', ('id',)),
    ('absences', ('classroom_id',), 'classrooms', ('id',)),
    ('absences', ('substitute_teacher_id',), 'teachers', ('id',)),
    ('absences', ('academic_year_id',), 'academic_years', ('id',)),
    ('absences', ('created_operation_id',), 'operations', ('id',)),
    ('absences', ('cancelled_operation_id',), 'operations', ('id',)),
    ('absences', ('replaces_absence_id',), 'absences', ('id',)),  # 015
    ('hallway_posts', ('timeslot_id',), 'timeslots', ('id',)),
    ('hallway_posts', ('teacher_id',), 'teachers', ('id',)),
    ('hallway_posts', ('academic_year_id',), 'academic_years', ('id',)),
    ('hallway_posts', ('generated_operation_id',), 'operations', ('id',)),
    ('record_changes', ('operation_id',), 'operations', ('id',)),
    ('duty_assignments', ('academic_year_id',), 'academic_years', ('id',)),
    ('duty_assignments', ('timeslot_id',), 'timeslots', ('id',)),
    ('duty_assignments', ('teacher_id',), 'teachers', ('id',)),
    ('duty_assignments', ('opened_operation_id',), 'operations', ('id',)),
    ('duty_assignments', ('closed_operation_id',), 'operations', ('id',)),
    ('duty_assignments', ('confirmed_operation_id',), 'operations', ('id',)),
    ('duty_assignments', ('annulled_operation_id',), 'operations', ('id',)),
    ('duty_assignments', ('replaces_assignment_id',), 'duty_assignments', ('id',)),
    # 009:196-199, composite: the assignment's date, session and year are those of its need
    ('duty_assignments', ('absence_id', 'session_date', 'timeslot_id', 'academic_year_id'), 'absences', ('id', 'date', 'timeslot_id', 'academic_year_id')),
    ('duty_assignments', ('hallway_post_id', 'session_date', 'timeslot_id', 'academic_year_id'), 'hallway_posts', ('id', 'date', 'timeslot_id', 'academic_year_id')),
    ('load_adjustments', ('academic_year_id',), 'academic_years', ('id',)),
    ('load_adjustments', ('teacher_id',), 'teachers', ('id',)),
    ('load_adjustments', ('timeslot_id',), 'timeslots', ('id',)),
    ('load_adjustments', ('operation_id',), 'operations', ('id',)),
    ('idempotency_keys', ('operation_id',), 'operations', ('id',)),
    ('scheduler_runs', ('operation_id',), 'operations', ('id',)),  # 016
    ('school_closures', ('created_operation_id',), 'operations', ('id',)),  # 017
    ('school_closures', ('cancelled_operation_id',), 'operations', ('id',)),
)
# record_changes (entity_type, entity_id): constraint trigger of 009, not a foreign key
POLYMORPHIC_ENTITIES = {'ABSENCE': 'absences', 'HALLWAY_POST': 'hallway_posts', 'ACADEMIC_YEAR': 'academic_years', 'AVAILABILITY': 'availability'}

# Tables whose primary key is a serial id with its own sequence.
SEQUENCE_TABLES = tuple(t for t in EXPORT_TABLES if t != 'assignment_statistics')


# ------------------------------------------------------------------ declared CHECK constraints
# Each predicate returns False only when the CHECK is VIOLATED. SQL three-valued logic: a CHECK
# whose expression is NULL (unknown) passes, so every predicate handles NULL explicitly.
# Values are in canonical form: dates and times are ISO strings (comparable as text), floats
# may be {"$float": ...}.
def _num(value):
    if isinstance(value, dict) and '$float' in value: return float(value['$float'].replace('Infinity', 'inf'))
    if isinstance(value, dict) and '$decimal' in value: return float(value['$decimal'])
    return value


def _in(value, *options):
    return value is None or value in options


def _match(pattern, value):
    return value is None or re.fullmatch(pattern, value) is not None


def _finite(value):
    return value is None or math.isfinite(_num(value))


CHECKS = {
    'timeslots': {
        'ck_timeslots_interval': lambda r: r['start_time'] < r['end_time'],
        'ck_timeslots_weekday': lambda r: _in(r['weekday'], 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'),
    },
    'academic_years': {
        'ck_academic_years_dates': lambda r: r['ends_on'] > r['starts_on'],
        'ck_academic_years_status': lambda r: _in(r['status'], 'PLANNED', 'ACTIVE', 'CLOSED'),
        'ck_academic_years_lifecycle': lambda r: (r['status'] == 'PLANNED' and r['activated_at'] is None and r['closed_at'] is None)
                                                 or (r['status'] == 'ACTIVE' and r['activated_at'] is not None and r['closed_at'] is None)
                                                 or (r['status'] == 'CLOSED' and r['closed_at'] is not None),
        'ck_academic_years_legacy_not_active': lambda r: not (r['is_legacy'] and r['status'] != 'CLOSED'),
    },
    'operations': {
        'ck_operations_kind_format': lambda r: _match(r'[A-Z][A-Z0-9_]{1,39}', r['kind']),
        'ck_operations_actor_type': lambda r: _in(r['actor_type'], 'ADMIN', 'TEACHER', 'SYNC', 'SCHEDULER', 'SYSTEM', 'LEGACY'),
        'ck_operations_teacher_actor': lambda r: r['actor_type'] != 'TEACHER' or r['actor_teacher_id'] is not None,
        'ck_operations_legacy_actor': lambda r: (r['kind'] == 'LEGACY_MIGRATION') == (r['actor_type'] == 'LEGACY'),
        'ck_operations_correction_reason': lambda r: r['kind'] != 'CORRECTION' or (r['reason'] is not None and r['reason'].strip(' ') != ''),
    },
    'record_changes': {
        'ck_record_changes_entity_type': lambda r: _in(r['entity_type'], *POLYMORPHIC_ENTITIES),
        'ck_record_changes_action': lambda r: _in(r['action'], 'CREATE', 'UPDATE', 'CANCEL', 'CORRECT', 'CLOSE'),
        'ck_record_changes_snapshots': lambda r: (r['action'] == 'CREATE' and r['before'] is None and r['after'] is not None)
                                                 or (r['action'] != 'CREATE' and r['before'] is not None and r['after'] is not None),
    },
    'hallway_posts': {
        'ck_hallway_posts_status': lambda r: _in(r['status'], 'ACTIVE', 'CANCELLED'),
        'ck_hallway_posts_source_present': lambda r: r['source'] is not None,  # 015
        'ck_hallway_posts_source': lambda r: _in(r['source'], 'GENERATED', 'LEGACY'),
    },
    'absences': {
        'ck_absences_status': lambda r: _in(r['status'], 'ACTIVE', 'CANCELLED'),
        'ck_absences_source': lambda r: _in(r['source'], 'MANUAL', 'SYNC', 'LEGACY'),
        'ck_absences_source_present': lambda r: r['source'] is not None,  # 015
        'ck_absences_cancellation': lambda r: r['status'] != 'CANCELLED' or r['cancelled_operation_id'] is not None,
        'ck_absences_not_self_replacing': lambda r: r.get('replaces_absence_id') is None or r['replaces_absence_id'] != r['id'],  # 015: absent before it
    },
    'availability': {
        'ck_availability_validity': lambda r: r['valid_from'] is None or r['valid_to'] is None or r['valid_to'] > r['valid_from'],
    },
    'duty_assignments': {
        'ck_duty_assignments_activity_type': lambda r: _in(r['activity_type'], 'SUBSTITUTION', 'HALLWAY'),
        'ck_duty_assignments_need': lambda r: (r['activity_type'] == 'SUBSTITUTION' and r['absence_id'] is not None and r['hallway_post_id'] is None)
                                              or (r['activity_type'] == 'HALLWAY' and r['hallway_post_id'] is not None and r['absence_id'] is None),
        'ck_duty_assignments_mode': lambda r: _in(r['mode'], 'AUTO', 'MANUAL', 'CASCADE', 'CORRECTION', 'LEGACY'),
        'ck_duty_assignments_availability_type': lambda r: _in(r['availability_type'], 'GUARD', 'SUPPORT', 'NONE'),
        'ck_duty_assignments_status': lambda r: _in(r['status'], 'ASSIGNED', 'RELEASED', 'CANCELLED', 'COMPLETED', 'ANNULLED'),
        'ck_duty_assignments_weight': lambda r: r['weight'] is None or (_num(r['weight']) > 0 and _num(r['weight']) < math.inf),
        'ck_duty_assignments_evidence': lambda r: _in(r['completion_evidence'], 'SESSION_ENDED', 'LEGACY_RECORD', 'ADMIN_CONFIRMED', 'UNKNOWN'),
        'ck_duty_assignments_codes': lambda r: _match(r'[A-Z][A-Z0-9_]*', r['end_reason']) and _match(r'[A-Z][A-Z0-9_]*', r['annulled_reason']),
        'ck_duty_assignments_known_data': lambda r: r['mode'] == 'LEGACY' or (r['assigned_at'] is not None and r['availability_type'] is not None and r['weight'] is not None),
        'ck_duty_assignments_open': lambda r: r['status'] != 'ASSIGNED' or all(r[c] is None for c in (
            'closed_operation_id', 'closed_at', 'end_reason', 'completion_evidence', 'confirmed_operation_id', 'annulled_operation_id', 'annulled_reason')),
        'ck_duty_assignments_closed': lambda r: r['status'] == 'ASSIGNED' or (r['closed_operation_id'] is not None and r['end_reason'] is not None
                                                                             and (r['mode'] == 'LEGACY' or r['closed_at'] is not None)),
        'ck_duty_assignments_completed': lambda r: r['status'] != 'COMPLETED' or r['completion_evidence'] is not None,
        'ck_duty_assignments_evidence_scope': lambda r: r['completion_evidence'] is None or r['status'] in ('COMPLETED', 'ANNULLED'),
        'ck_duty_assignments_legacy_evidence': lambda r: r['completion_evidence'] != 'LEGACY_RECORD' or r['mode'] == 'LEGACY',
        'ck_duty_assignments_confirmed': lambda r: (r['completion_evidence'] == 'ADMIN_CONFIRMED') == (r['confirmed_operation_id'] is not None),
        'ck_duty_assignments_annulled': lambda r: (r['status'] == 'ANNULLED') == (r['annulled_operation_id'] is not None)
                                                  and (r['status'] == 'ANNULLED') == (r['annulled_reason'] is not None),
        'ck_duty_assignments_times': lambda r: r['closed_at'] is None or r['assigned_at'] is None or r['closed_at'] >= r['assigned_at'],
        'ck_duty_assignments_not_self': lambda r: r['replaces_assignment_id'] is None or r['replaces_assignment_id'] != r['id'],
    },
    'load_adjustments': {
        'ck_load_adjustments_activity_type': lambda r: _in(r['activity_type'], 'SUBSTITUTION', 'HALLWAY'),
        'ck_load_adjustments_kind': lambda r: _in(r['kind'], 'LEGACY_OPENING_BALANCE', 'MANUAL'),
        'ck_load_adjustments_timeslot': lambda r: r['activity_type'] != 'SUBSTITUTION' or r['timeslot_id'] is not None,
        'ck_load_adjustments_amount': lambda r: _finite(r['amount']),
    },
    'idempotency_keys': {
        'ck_idempotency_keys_hash': lambda r: _match(r'[0-9a-f]{64}', r['request_hash']),
        'ck_idempotency_keys_key': lambda r: r['key'] is None or 1 <= len(r['key']) <= 255,
        'ck_idempotency_keys_status': lambda r: r['response_status'] is None or 100 <= r['response_status'] <= 599,
        'ck_idempotency_keys_completion': lambda r: (r['response_status'] is None) == (r['completed_at'] is None),
    },
    'scheduler_runs': {  # 016
        'ck_scheduler_runs_job': lambda r: _in(r['job'], 'DAILY_GENERATION', 'SESSION_CLOSE', 'DAILY_FINALIZE', 'IDEMPOTENCY_CLEANUP'),
        'ck_scheduler_runs_trigger': lambda r: _in(r['trigger'], 'SCHEDULED', 'CATCH_UP', 'MANUAL'),
        'ck_scheduler_runs_status': lambda r: _in(r['status'], 'RUNNING', 'SUCCEEDED', 'FAILED', 'SKIPPED'),
        'ck_scheduler_runs_finished': lambda r: (r['status'] == 'RUNNING') == (r['finished_at'] is None),
    },
    'school_closures': {  # 017
        'ck_school_closures_weekday': lambda r: date.fromisoformat(r['date']).weekday() < 5,
        'ck_school_closures_reason': lambda r: bool(r['reason'].strip(' ')),
    },
}


# ------------------------------------------------------------------ report
@dataclass
class Report:
    errors: list = field(default_factory=list)    # (code, detail) -> exit 2
    warnings: list = field(default_factory=list)  # (code, detail) -> still 0
    complete: bool | None = None

    def error(self, code, detail=''): self.errors.append((code, detail))
    def warn(self, code, detail=''): self.warnings.append((code, detail))

    @property
    def codes(self): return {code for code, _ in self.errors}

    @property
    def exit_code(self): return INVALID if self.errors else VALID


class VerifyError(Exception):
    """The file could not be evaluated (exit 4). ``code`` is printed; nothing else."""
    def __init__(self, code): super().__init__(code); self.code = code


# ------------------------------------------------------------------ checks
def _pk(row, primary_key):
    return tuple(row.get(column) for column in primary_key)


def _label(table, row, primary_key):
    return f"{table}[{','.join(f'{c}={row.get(c)}' for c in primary_key)}]"


def _check_manifest(document, report) -> bool:
    if not isinstance(document, dict):
        report.error('V-FORMAT', 'the file is not a JSON object'); return False
    if 'manifest' not in document and document.get('version') == 1:
        report.complete = False
        report.error('V-FORMAT-V1', 'format 1 file: complete=false, never a valid backup (partial, no history)')
        return False
    manifest = document.get('manifest')
    if not isinstance(manifest, dict) or manifest.get('format') != FORMAT or manifest.get('format_version') != FORMAT_VERSION:
        report.error('V-FORMAT', 'not a sustituye-backup format 2 file'); return False
    report.complete = manifest.get('complete') is True
    for key in ('alembic_revision', 'app_version', 'exported_at', 'timezone', 'isolation', 'complete', 'contains_credentials', 'table_order', 'tables', 'sha256'):
        if key not in manifest: report.error('V-MANIFEST', f'field {key} missing')
    if manifest.get('complete') is not True: report.error('V-MANIFEST', 'complete is not true')
    if manifest.get('timezone') != 'Europe/Madrid': report.error('V-MANIFEST', 'timezone is not Europe/Madrid')
    if not isinstance(document.get('tables'), dict) or not isinstance(document.get('sequences'), list) or not isinstance(manifest.get('tables'), dict):
        report.error('V-FORMAT', 'tables or sequences missing'); return False
    return not report.errors


def _check_tables(document, report) -> dict:
    """Structure, counts, nullability, primary keys and hashes. Returns {table: primary key}."""
    manifest, tables = document['manifest'], document['tables']
    expected = tables_at(manifest.get('alembic_revision'))
    if list(manifest.get('table_order') or []) != list(expected) or set(manifest['tables']) != set(expected) or set(tables) != set(expected):
        report.error('V-TABLES', f'the set of tables differs from the {len(expected)} of its revision')
    keys = {}
    for name in expected:
        entry, rows = manifest['tables'].get(name), tables.get(name)
        if not isinstance(entry, dict) or not isinstance(rows, list):
            continue  # already reported as V-TABLES
        columns = entry.get('columns') or []
        names = [c.get('name') for c in columns]
        primary_key = entry.get('primary_key') or []
        keys[name] = primary_key
        if not primary_key or not set(primary_key) <= set(names):
            report.error('V-COLUMNS', f'{name}: primary key not among its columns')
        if entry.get('row_count') != len(rows):
            report.error('V-COUNT', f"{name}: manifest says {entry.get('row_count')}, file has {len(rows)}")
        not_null = [c['name'] for c in columns if c.get('nullable') is False]
        seen = Counter()
        for row in rows:
            if not isinstance(row, dict) or set(row) != set(names):
                report.error('V-COLUMNS', f'{name}: a row does not have exactly the declared columns'); break
            for column in not_null:
                if row[column] is None: report.error('V-NULL', f'{_label(name, row, primary_key)}.{column}')
            seen[_pk(row, primary_key)] += 1
        for key, count in seen.items():
            if count > 1 or any(part is None for part in key): report.error('V-PK', f'{name}: primary key {key} repeated or NULL')
        if entry.get('sha256') != sha256_of(rows):
            report.error('V-TABLE-HASH', f'{name}: the rows do not match the manifest hash')
    table_hashes = {name: entry.get('sha256') for name, entry in manifest['tables'].items() if isinstance(entry, dict)}
    if manifest.get('sha256') != global_sha256(manifest.get('alembic_revision'), document['sequences'], table_hashes):
        report.error('V-GLOBAL-HASH', 'the manifest, sequences or table hashes do not match the global hash')
    return keys


def _check_references(tables, keys, report) -> None:
    index = {}
    for table, columns, target, target_columns in FOREIGN_KEYS:
        if table not in tables or target not in tables: continue
        if (target, target_columns) not in index:
            index[target, target_columns] = {tuple(row.get(c) for c in target_columns) for row in tables[target]}
        present = index[target, target_columns]
        for row in tables[table]:
            value = tuple(row.get(c) for c in columns)
            if any(part is None for part in value): continue  # MATCH SIMPLE
            if value not in present:
                report.error('V-FK', f"{_label(table, row, keys.get(table, ['id']))}: ({','.join(columns)}) -> {target} not in the file")
    ids = {name: {row.get('id') for row in tables.get(name, [])} for name in set(POLYMORPHIC_ENTITIES.values())}
    for row in tables.get('record_changes', []):
        target = POLYMORPHIC_ENTITIES.get(row.get('entity_type'))
        if target and row.get('entity_id') not in ids[target]:
            report.error('V-FK', f"record_changes[id={row.get('id')}]: ({row.get('entity_type')}, entity_id) -> {target} not in the file")


def _check_constraints(tables, keys, report) -> None:
    for table, checks in CHECKS.items():
        for row in tables.get(table, []):
            for name, predicate in checks.items():
                try:
                    ok = predicate(row)
                except (KeyError, TypeError, ValueError, AttributeError):
                    ok = False  # a column missing or of the wrong type cannot satisfy the CHECK
                if not ok:
                    report.error('V-CHECK', f'{name} {_label(table, row, keys.get(table, ["id"]))}')


def _projected(revision) -> bool:
    """Revisions whose triggers keep the projection (015 onwards); the ids start with their number."""
    return isinstance(revision, str) and revision[:3].isdigit() and int(revision[:3]) >= 15


def _check_history(tables, report, projected: bool) -> None:
    assignments = tables.get('duty_assignments', [])
    live = [a for a in assignments if a.get('status') in LIVE]
    for (kind, need), count in Counter((a['activity_type'], a.get('absence_id') or a.get('hallway_post_id')) for a in live).items():
        if count > 1: report.error('V-LIVE', f'{kind} need {need}: {count} live assignments')
    for (teacher, day, slot), count in Counter((a['teacher_id'], a['session_date'], a['timeslot_id']) for a in live).items():
        if count > 1: report.error('V-TEACHER-SESSION', f'teacher {teacher} has {count} live activities on {day} session {slot}')
    by_teacher_day = defaultdict(list)
    for a in live:
        if a.get('mode') == 'LEGACY': continue
        if a.get('session_start') is None or a.get('session_end') is None:  # damaged, or exported before 014
            report.error('V-REAL-TIME', f"duty_assignments[id={a['id']}] has no session hours")
        else: by_teacher_day[a['teacher_id'], a['session_date']].append(a)
    for (teacher, day), rows in by_teacher_day.items():
        for i, x in enumerate(rows):
            for y in rows[i + 1:]:
                if x['session_start'] < y['session_end'] and y['session_start'] < x['session_end']:  # ISO times compare as text
                    report.error('V-REAL-TIME', f"teacher {teacher} on {day}: assignments {x['id']} and {y['id']} overlap in real time")
    active = [y['id'] for y in tables.get('academic_years', []) if y.get('status') == 'ACTIVE']
    if len(active) > 1: report.error('V-ACTIVE-YEAR', f'{len(active)} ACTIVE academic years (ids {sorted(active)}); at most one')
    years = {y['id']: y for y in tables.get('academic_years', [])}
    for table in ('absences', 'hallway_posts'):
        for row in tables.get(table, []):
            y = years.get(row.get('academic_year_id'))
            if y and not (y['starts_on'] <= row['date'] <= y['ends_on']):
                report.error('V-YEAR-RANGE', f"{table}[id={row['id']}] outside academic year {y['id']}")
    holder = defaultdict(lambda: None)
    for a in live:
        holder['absences' if a['activity_type'] == 'SUBSTITUTION' else 'hallway_posts', a.get('absence_id') or a.get('hallway_post_id')] = a['teacher_id']
    for table, column in (('absences', 'substitute_teacher_id'), ('hallway_posts', 'teacher_id')):
        for row in tables.get(table, []):
            if row.get(column) != holder[table, row['id']]:
                detail = f"{table}[id={row['id']}]: {column} is not the live assignment"
                if projected: report.error('V-PROJECTION', detail)
                else: report.warn('W-PROJECTION', detail + ' (exported before revision 015)')
    closed = Counter(row.get('date') for row in tables.get('school_closures', []) if row.get('cancelled_operation_id') is None)  # 017
    for day, count in closed.items():
        needs = [f"{table}[id={row['id']}]" for table in ('absences', 'hallway_posts') for row in tables.get(table, []) if row['date'] == day and row.get('status') != 'CANCELLED']
        if count > 1: report.error('V-CLOSURE', f'{day} is marked {count} times as a day without class')
        if needs: report.error('V-CLOSURE', f'{day} is a day without class and has {", ".join(needs[:10])} in force')
    corridor = {row['id']: row for row in tables.get('hallway_posts', [])}
    for a in live:  # H-06; the weight of a record of the old history may be unknown (null)
        row = corridor.get(a.get('hallway_post_id'))
        if projected and row is not None and a.get('weight') is not None and row.get('weight') != a['weight']:
            report.error('V-PROJECTION', f"hallway_posts[id={row['id']}]: weight is not the one of the live assignment")


def _check_sequences(document, report) -> None:
    tables, by_table = document['tables'], {}
    for entry in document['sequences']:
        if not isinstance(entry, dict) or not {'name', 'table', 'column', 'start_value', 'is_called', 'last_value'} <= set(entry):
            report.error('V-SEQUENCE', 'a sequence entry lacks fields'); continue
        by_table[entry['table']] = entry
    for table in SEQUENCE_TABLES:
        if table not in tables_at(document['manifest'].get('alembic_revision')): continue
        entry = by_table.get(table)
        if entry is None:
            report.error('V-SEQUENCE', f'{table}: no sequence in the file'); continue
        ids = [row['id'] for row in tables.get(table, []) if isinstance(row.get('id'), int)]
        greatest = max(ids) if ids else None
        if entry['is_called']:
            if greatest is not None and entry['last_value'] < greatest:
                report.error('V-SEQUENCE', f"{entry['name']}: last_value {entry['last_value']} below MAX(id) {greatest}")
        elif greatest is not None and greatest >= entry['start_value']:
            report.error('V-SEQUENCE', f"{entry['name']}: never called but MAX(id) {greatest} >= start_value {entry['start_value']}")


def verify_document(document) -> Report:
    report = Report()
    if not _check_manifest(document, report):
        return report
    keys = _check_tables(document, report)
    tables = {name: rows for name, rows in document['tables'].items() if isinstance(rows, list) and all(isinstance(r, dict) for r in rows)}
    _check_references(tables, keys, report)
    _check_constraints(tables, keys, report)
    _check_history(tables, report, _projected(document['manifest'].get('alembic_revision')))
    _check_sequences(document, report)
    return report


# ------------------------------------------------------------------ reading the file
def read_identity(path: Path):
    import pyrage
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        raise VerifyError('X-IDENTITY-UNREADABLE') from None
    keys = [line.strip() for line in lines if line.strip() and not line.strip().startswith('#')]
    if not keys: raise VerifyError('X-IDENTITY-INVALID')
    try:
        return [pyrage.x25519.Identity.from_str(key) for key in keys]  # pyrage validates the secret key format
    except Exception:
        raise VerifyError('X-IDENTITY-INVALID') from None


def load_document(path: Path, identity: Path | None):
    try:
        data = path.read_bytes()
    except OSError:
        raise VerifyError('X-FILE-UNREADABLE') from None
    if data.startswith(AGE_HEADERS):
        if identity is None: raise VerifyError('X-IDENTITY-REQUIRED')
        import pyrage
        try:
            data = pyrage.decrypt(data, read_identity(identity))
        except VerifyError:
            raise
        except Exception:
            raise VerifyError('X-DECRYPT-FAILED') from None
    try:
        return json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise VerifyError('X-NOT-JSON') from None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Verifies a sustituye backup (format 2) without a database.')
    parser.add_argument('file', type=Path, help='.json.age (with --identity) or decrypted .json')
    parser.add_argument('--identity', type=Path, help='age identity file (age-keygen format)')
    args = parser.parse_args(argv)
    try:
        report = verify_document(load_document(args.file, args.identity))
    except VerifyError as error:
        print(f'ERROR {error.code}')
        print(f'RESULT error exit={ERROR}')
        return ERROR
    except Exception as error:  # never a traceback with data: only the exception type
        print(f'ERROR X-INTERNAL {type(error).__name__}')
        print(f'RESULT error exit={ERROR}')
        return ERROR
    for code, detail in report.errors: print(f'INVALID {code} {detail}'.rstrip())
    for code, detail in report.warnings: print(f'WARNING {code} {detail}'.rstrip())
    print(f"complete={'true' if report.complete else 'false'}")
    print(f"RESULT {'valid' if report.exit_code == VALID else 'invalid'} exit={report.exit_code} errors={len(report.errors)} warnings={len(report.warnings)}")
    return report.exit_code


if __name__ == '__main__':
    sys.exit(main())

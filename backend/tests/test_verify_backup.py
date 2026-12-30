"""Offline verifier of format 2 backups (scripts/verify_backup.py; design 8.4 and 8.8; step b11),
on SQLite: a real export of a small synthetic school with history, then

* B-03: the five alterations of 8.8 (altered row, deleted row, broken foreign key, modified
  manifest, sequence below the greatest id), each exit 2 with its own code;
* B-06: a format 1 file is reported complete=false, exit 2;
* the intact file (decrypted, and encrypted with --identity) is valid, exit 0;
* projection different from the live assignment is a WARNING (exit 0); two ACTIVE years and
  a broken composite or polymorphic reference are errors;
* unreadable input is exit 4, and the console shows codes and ids, never row values.

SQLite has no sequences: the helper adds the entries PostgreSQL would export (the PostgreSQL
version of this round trip is tests/integration/test_verify_backup_pg.py). Age keys are
generated here and written only to pytest's tmp_path."""
import os
os.environ.setdefault('JWT_SECRET', 'test-secret')

import copy
from datetime import date, datetime, time, timezone

import pyrage
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import backup_v2
from app.auth import hash_password
from app.backup_format import canonical_dumps, global_sha256, sha256_of
from app.database import Base
from app.models import (Absence, AcademicYear, ClassGroup, Classroom, DutyAssignment, HallwayDuty, Operation, RecordChange, Teacher,
                        TimeSlot)
from scripts import verify_backup
from scripts.verify_backup import SEQUENCE_TABLES, main, verify_document

engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base.metadata.create_all(engine)
AT = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
with Session() as _db:
    _db.add_all([TimeSlot(weekday='Monday', period_number=1, start_time=time(8, 25), end_time=time(9, 20)),
                 Teacher(first_name='Ana', last_name='Uno', email='ana.uno@x.test', active=True, password_hash=hash_password('password123')),
                 Teacher(first_name='Luis', last_name='Dos', email='luis.dos@x.test', active=True, password_hash=hash_password('password123')),
                 ClassGroup(name='1A'), Classroom(name='A-1'),
                 AcademicYear(code='2026-2027', name='2026-2027', starts_on=date(2026, 9, 1), ends_on=date(2027, 8, 31), status='ACTIVE',
                              is_legacy=False, activated_at=AT),
                 Operation(kind='AUTO_ASSIGN', actor_type='SYSTEM', occurred_at=AT)])
    _db.commit()
    _db.add_all([Absence(date=date(2026, 10, 5), timeslot_id=1, absent_teacher_id=1, class_group_id=1, classroom_id=1, task_left='Tarea privada',
                         substitute_teacher_id=2, academic_year_id=1, status='ACTIVE', source='MANUAL', created_operation_id=1),
                 HallwayDuty(date=date(2026, 10, 5), timeslot_id=1, post='GROUND', teacher_id=None, weight=1.0, academic_year_id=1, status='ACTIVE',
                             source='GENERATED', generated_operation_id=1)])
    _db.commit()
    _db.add_all([DutyAssignment(academic_year_id=1, activity_type='SUBSTITUTION', absence_id=1, session_date=date(2026, 10, 5), timeslot_id=1,
                                session_start=time(8, 25), session_end=time(9, 20),
                                teacher_id=2, mode='AUTO', availability_type='GUARD', weight=1.0, status='ASSIGNED', opened_operation_id=1, assigned_at=AT),
                 RecordChange(operation_id=1, entity_type='ABSENCE', entity_id=1, action='CREATE', before=None, after={'synthetic': True})])
    _db.commit()


def with_sequences(document):
    """Adds what PostgreSQL would export for each serial id and recomputes the global hash."""
    sequences = []
    for table in SEQUENCE_TABLES:
        ids = [row['id'] for row in document['tables'][table]]
        sequences.append({'name': f'{table}_id_seq', 'table': table, 'column': 'id', 'start_value': 1,
                          'is_called': bool(ids), 'last_value': max(ids) if ids else 1})
    document['sequences'] = sequences
    return rehash(document, tables=False)


def rehash(document, tables=True):
    """Recomputes counts and hashes, so a test reaches the check it targets (and not the hash)."""
    manifest = document['manifest']
    if tables:
        for name, rows in document['tables'].items():
            manifest['tables'][name]['row_count'], manifest['tables'][name]['sha256'] = len(rows), sha256_of(rows)
    manifest['sha256'] = global_sha256(manifest['alembic_revision'], document['sequences'], {n: e['sha256'] for n, e in manifest['tables'].items()})
    return document


@pytest.fixture(scope='module')
def valid():
    with Session() as db:
        document = backup_v2.build_export(db).document
    return with_sequences(document)


@pytest.fixture()
def document(valid):
    return copy.deepcopy(valid)


def run(tmp_path, document, capsys, *extra):
    path = tmp_path / 'copia.json'
    path.write_bytes(canonical_dumps(document) if isinstance(document, dict) else document)
    code = main([str(path), *extra])
    return code, capsys.readouterr().out


# ------------------------------------------------------------------ valid
def test_the_intact_export_is_valid(valid, tmp_path, capsys):
    report = verify_document(valid)
    assert report.errors == [] and report.warnings == [] and report.complete is True
    code, out = run(tmp_path, valid, capsys)
    assert code == 0 and 'RESULT valid exit=0' in out and 'complete=true' in out


def test_the_encrypted_export_is_verified_with_the_identity_file(valid, tmp_path, capsys):
    key = pyrage.x25519.Identity.generate()
    identity = tmp_path / 'custodio.key'
    identity.write_text(f'# created: synthetic test key\n# public key: {key.to_public()}\n{key}\n', encoding='utf-8')
    encrypted = backup_v2.encrypt(canonical_dumps(valid), key.to_public())
    code, out = run(tmp_path, encrypted, capsys, '--identity', str(identity))
    assert code == 0 and 'RESULT valid' in out
    assert run(tmp_path, encrypted, capsys)[0] == 4  # without --identity
    other = tmp_path / 'otra.key'
    other.write_text(f'{pyrage.x25519.Identity.generate()}\n', encoding='utf-8')
    code, out = run(tmp_path, encrypted, capsys, '--identity', str(other))
    assert code == 4 and 'X-DECRYPT-FAILED' in out and 'AGE-SECRET-KEY' not in out


# ------------------------------------------------------------------ B-03: the five alterations of 8.8
def _alter_row(d):
    d['tables']['absences'][0]['task_left'] = 'cambiada'


def _delete_row(d):
    d['tables']['record_changes'].pop()


def _break_foreign_key(d):
    d['tables']['duty_assignments'][0]['teacher_id'] = 999
    rehash(d)


def _modify_manifest(d):
    d['manifest']['alembic_revision'] = '099_other'


def _sequence_below_max_id(d):
    next(s for s in d['sequences'] if s['table'] == 'absences')['last_value'] = 0
    rehash(d)


@pytest.mark.parametrize('alteration, code', [
    (_alter_row, 'V-TABLE-HASH'), (_delete_row, 'V-COUNT'), (_break_foreign_key, 'V-FK'),
    (_modify_manifest, 'V-GLOBAL-HASH'), (_sequence_below_max_id, 'V-SEQUENCE'),
])
def test_b03_each_alteration_is_invalid_with_its_code(document, alteration, code, tmp_path, capsys):
    alteration(document)
    assert code in verify_document(document).codes
    exit_code, out = run(tmp_path, document, capsys)
    assert exit_code == 2 and f'INVALID {code}' in out and 'RESULT invalid exit=2' in out
    assert 'cambiada' not in out and 'Tarea privada' not in out and 'x.test' not in out  # ids and codes only


def test_b03_a_deleted_row_is_also_caught_by_the_hash_when_the_count_is_forged(document):
    document['tables']['record_changes'].pop()
    document['manifest']['tables']['record_changes']['row_count'] = len(document['tables']['record_changes'])  # forged count
    assert verify_document(document).codes == {'V-TABLE-HASH'}


# ------------------------------------------------------------------ B-06: format 1
def test_b06_a_format_1_file_is_incomplete_and_invalid(tmp_path, capsys):
    v1 = {'version': 1, 'exported_at': '2026-01-01T00:00:00+00:00', 'tables': {'teachers': [], 'absences': []}}
    report = verify_document(v1)
    assert report.complete is False and report.codes == {'V-FORMAT-V1'}
    code, out = run(tmp_path, v1, capsys)
    assert code == 2 and 'complete=false' in out and 'V-FORMAT-V1' in out


# ------------------------------------------------------------------ history invariants
def test_projection_different_from_the_live_assignment_is_invalid_since_015(document):
    as_of(document, '015_projection_and_ledgers', ['scheduler_runs', 'school_closures'])
    document['tables']['absences'][0]['substitute_teacher_id'] = 1
    rehash(document)
    assert verify_document(document).codes == {'V-PROJECTION'}


def test_h06_a_weight_that_is_not_the_one_of_the_live_assignment_is_invalid(document):
    as_of(document, '015_projection_and_ledgers', ['scheduler_runs', 'school_closures'])
    live = document['tables']['duty_assignments'][0]
    post = {'id': 9, 'date': live['session_date'], 'timeslot_id': 1, 'post': 'GROUND', 'teacher_id': 1, 'weight': 1.5,
            'academic_year_id': document['tables']['absences'][0]['academic_year_id'], 'status': 'ACTIVE', 'source': 'GENERATED'}
    held = {**live, 'id': 99, 'activity_type': 'HALLWAY', 'absence_id': None, 'hallway_post_id': 9, 'teacher_id': 1, 'weight': 1.5}
    document['tables']['hallway_posts'].append(post); document['tables']['duty_assignments'].append(held)
    rehash(document)
    assert 'V-PROJECTION' not in verify_document(document).codes
    post['weight'] = 2.0; rehash(document)
    assert 'V-PROJECTION' in verify_document(document).codes
    held['weight'] = None; rehash(document)  # unknown, as in the old history
    assert 'V-PROJECTION' not in verify_document(document).codes


def as_of(document, revision, missing):
    """The document an older version exported: without the tables that did not exist yet."""
    document['manifest']['alembic_revision'] = revision
    document['manifest']['table_order'] = [t for t in document['manifest']['table_order'] if t not in missing]
    document['sequences'] = [s for s in document['sequences'] if s['table'] not in missing]
    for name in missing: del document['tables'][name], document['manifest']['tables'][name]
    return rehash(document)


@pytest.mark.parametrize('revision, missing', [
    ('016_scheduler_runs', ['school_closures']), ('015_projection_and_ledgers', ['scheduler_runs', 'school_closures']),
    ('011_operational_integrity', ['idempotency_keys', 'scheduler_runs', 'school_closures'])])
def test_a_copy_of_an_older_revision_is_held_to_its_own_tables(document, revision, missing):
    as_of(document, revision, missing)
    assert verify_document(document).errors == []
    document['manifest']['alembic_revision'] = '017_school_closures'  # now they are missing
    assert 'V-TABLES' in verify_document(rehash(document)).codes


@pytest.mark.parametrize('revision, missing', [('014_assignment_intervals', ['scheduler_runs', 'school_closures']), (None, [])])
def test_before_015_it_is_only_a_warning(document, tmp_path, capsys, revision, missing):
    as_of(document, revision, missing)
    document['tables']['absences'][0]['substitute_teacher_id'] = 1
    rehash(document)
    report = verify_document(document)
    assert report.errors == [] and [code for code, _ in report.warnings] == ['W-PROJECTION']
    code, out = run(tmp_path, document, capsys)
    assert code == 0 and 'WARNING W-PROJECTION absences[id=1]' in out


@pytest.mark.parametrize('day, times, expected', [('2026-10-06', 1, []), ('2026-10-06', 2, ['V-CLOSURE']), ('2026-10-05', 1, ['V-CLOSURE']), ('2026-10-04', 1, ['V-CHECK'])])
def test_days_without_class(document, day, times, expected):
    """017: marked once, on a weekday, and with nothing in force."""
    document['tables']['school_closures'] = [{'id': i + 1, 'date': day, 'reason': 'Festivo', 'created_operation_id': 1, 'cancelled_operation_id': None} for i in range(times)]
    assert [code for code, _ in verify_document(with_sequences(rehash(document))).errors] == expected


def test_two_active_academic_years_are_invalid_but_none_is_valid(document):
    second = dict(document['tables']['academic_years'][0], id=2, code='2027-2028', starts_on='2027-09-01', ends_on='2028-08-31')
    document['tables']['academic_years'].append(second)
    with_sequences(rehash(document))
    assert 'V-ACTIVE-YEAR' in verify_document(document).codes
    for year in document['tables']['academic_years']:
        year.update(status='CLOSED', closed_at='2028-09-01T00:00:00.000000Z')
    with_sequences(rehash(document))
    assert 'V-ACTIVE-YEAR' not in verify_document(document).codes


def test_composite_and_polymorphic_references_are_checked(document):
    document['tables']['duty_assignments'][0]['session_date'] = '2026-10-12'  # not the date of its absence
    document['tables']['record_changes'][0]['entity_id'] = 77
    rehash(document)
    details = [detail for code, detail in verify_document(document).errors if code == 'V-FK']
    assert any('absence_id,session_date,timeslot_id,academic_year_id' in d for d in details)
    assert any(d.startswith('record_changes[id=1]: (ABSENCE, entity_id)') for d in details)


def test_check_constraints_and_live_assignments(document):
    duplicate = dict(document['tables']['duty_assignments'][0], id=2, teacher_id=1)
    document['tables']['duty_assignments'].append(duplicate)
    document['tables']['operations'][0]['kind'] = 'lowercase'
    with_sequences(rehash(document))
    report = verify_document(document)
    assert {'V-LIVE', 'V-CHECK'} <= report.codes
    assert any(detail.startswith('ck_operations_kind_format operations[id=1]') for code, detail in report.errors if code == 'V-CHECK')


@pytest.mark.parametrize('mode, start, end, reported', [
    ('AUTO', '09:00:00.000000', '09:55:00.000000', True),     # overlaps 08:25-09:20 from 09:00
    ('LEGACY', '09:00:00.000000', '09:55:00.000000', False),  # LEGACY rows are left out, as in the GiST
    ('AUTO', '09:20:00.000000', '10:15:00.000000', False),    # consecutive sessions
])
def test_v_real_time_two_occupying_assignments_overlapping_in_real_time(document, mode, start, end, reported):
    """Migration 014: the offline equivalent of ex_duty_assignments_real_time."""
    other = dict(document['tables']['duty_assignments'][0], id=2, timeslot_id=2, session_start=start, session_end=end)
    if mode == 'LEGACY':
        document['tables']['duty_assignments'][0]['mode'] = 'LEGACY'
        other['mode'] = 'LEGACY'
    document['tables']['duty_assignments'].append(other)
    with_sequences(rehash(document))
    details = [detail for code, detail in verify_document(document).errors if code == 'V-REAL-TIME']
    assert details == (['teacher 2 on 2026-10-05: assignments 1 and 2 overlap in real time'] if reported else [])


@pytest.mark.parametrize('damage', ['null', 'missing'])
def test_v_real_time_reports_assignments_without_hours_instead_of_failing(document, damage):
    """A damaged file, or one exported before 014 (no such columns), is invalid; it never stops the verifier."""
    rows = document['tables']['duty_assignments']
    rows.append(dict(rows[0], id=2, timeslot_id=2))
    if damage == 'null':
        rows[1]['session_end'] = None
    else:
        for row in rows: del row['session_start'], row['session_end']
        entry = document['manifest']['tables']['duty_assignments']
        entry['columns'] = [c for c in entry['columns'] if c['name'] not in ('session_start', 'session_end')]
    with_sequences(rehash(document))
    report = verify_document(document)
    assert [detail for code, detail in report.errors if code == 'V-REAL-TIME'] == \
        [f'duty_assignments[id={i}] has no session hours' for i in ((2,) if damage == 'null' else (1, 2))]
    assert ('V-NULL' in report.codes) == (damage == 'null')


def test_a_sequence_never_called_with_rows_is_invalid(document):
    entry = next(s for s in document['sequences'] if s['table'] == 'teachers')
    entry.update(is_called=False, last_value=1)
    rehash(document, tables=False)
    assert 'V-SEQUENCE' in verify_document(document).codes


def test_every_declared_check_names_its_table_and_every_foreign_key_a_known_table():
    from app.backup_format import EXPORT_TABLES
    assert set(verify_backup.CHECKS) <= set(EXPORT_TABLES)
    assert all(name.startswith(f'ck_{table}_') for table, checks in verify_backup.CHECKS.items() for name in checks)
    assert all({t, r} <= set(EXPORT_TABLES) and len(c) == len(rc) for t, c, r, rc in verify_backup.FOREIGN_KEYS)


# ------------------------------------------------------------------ execution errors
@pytest.mark.parametrize('content, code', [(b'not json at all', 'X-NOT-JSON'), (b'age-encryption.org/v1\n-> X25519 x\n', 'X-IDENTITY-REQUIRED')])
def test_unreadable_input_is_exit_4(content, code, tmp_path, capsys):
    exit_code, out = run(tmp_path, content, capsys)
    assert exit_code == 4 and f'ERROR {code}' in out


def test_a_missing_file_is_exit_4(tmp_path, capsys):
    assert main([str(tmp_path / 'no-existe.json')]) == 4
    assert 'X-FILE-UNREADABLE' in capsys.readouterr().out

"""Delta of rollback case D (scripts/extract_delta.py; design 10.4; step b13) against PostgreSQL 16,
synthetic data only. Records written BEFORE and AFTER the deployment instant (``--since``):

* the delta, extracted as sustituye_backup, holds only what happened after ``--since`` (new
  operations, their record_changes, a new SYNC absence with its external_ref, a cancelled
  absence, the new assignment and the OLD assignment closed afterwards, the MANUAL load
  adjustment and the e-mail sent afterwards), decrypts with the test identity and its counts
  and hashes match;
* without a recipient: exit 4 and no file; with sustituye_diag (no access to the e-mail
  columns): exit 2 (P-6), the missing columns named, no file;
* nothing is written: history_state and the e-mail log are the same before and after.
Age keys are generated here; files live in pytest's tmp_path."""
import json
import time
from datetime import timedelta

import pyrage
import pytest
from sqlalchemy import text

from app.backup_format import sha256_of
from scripts import extract_delta

from .conftest import role_url
from .history_helpers import absence, assign, close, one, operation, seed_people, year
from .test_history_backfill import FUTURE
from .test_history_compat import history_state


@pytest.fixture()
def timeline(clean_db):
    engine = clean_db
    with engine.begin() as conn:  # before the deployment
        slots, people = seed_people(conn, teachers=6)
        year_id = year(conn)
        old_op = operation(conn)
        old_need = absence(conn, FUTURE, slots[0], people[0], source='MANUAL')
        old_assignment = assign(conn, old_op, people[1], absence_id=old_need)
        quiet_need = absence(conn, FUTURE + timedelta(days=7), slots[0], people[2], source='MANUAL')
        quiet_assignment = assign(conn, old_op, people[3], absence_id=quiet_need)
        to_cancel = absence(conn, FUTURE + timedelta(days=14), slots[1], people[4], source='MANUAL')
        old_change = one(conn, "INSERT INTO record_changes (operation_id, entity_type, entity_id, action, \"after\") "
                               "VALUES (:o, 'ABSENCE', :i, 'CREATE', '{\"synthetic\": true}') RETURNING id", o=old_op, i=old_need)
        old_admin_op = operation(conn, 'LOAD_ADJUSTMENT', 'ADMIN', 'synthetic')
        old_adjustment = one(conn, "INSERT INTO load_adjustments (academic_year_id, teacher_id, activity_type, amount, kind, operation_id) "
                                   "VALUES (:y, :t, 'HALLWAY', 1.0, 'MANUAL', :o) RETURNING id", y=year_id, t=people[5], o=old_admin_op)
        old_mail = one(conn, "INSERT INTO email_logs (recipient_email, subject, status) VALUES ('antes@x.test', 'Aviso anterior', 'SUCCESS') RETURNING id")
    with engine.connect() as conn:
        since = conn.execute(text('SELECT clock_timestamp()')).scalar()
    time.sleep(0.05)
    with engine.begin() as conn:  # after the deployment (service reopened)
        new_op = operation(conn)
        new_need = one(conn, "INSERT INTO absences (date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, source, external_ref, created_operation_id) "
                             "VALUES (:d, :s, :t, (SELECT min(id) FROM class_groups), (SELECT min(id) FROM classrooms), 'tarea nueva', 'SYNC', 'resp-0042', :o) RETURNING id",
                       d=FUTURE, s=slots[1], t=people[2], o=new_op)
        new_assignment = assign(conn, new_op, people[3], absence_id=new_need)
        close_op = operation(conn)
        close(conn, old_assignment, 'RELEASED', close_op, end_reason='ABSENCE_CHANGED')
        cancel_op = operation(conn, kind='ABSENCE_CANCEL', actor='ADMIN')
        conn.execute(text("UPDATE absences SET status = 'CANCELLED', cancelled_operation_id = :o WHERE id = :i"), {'o': cancel_op, 'i': to_cancel})
        new_change = one(conn, "INSERT INTO record_changes (operation_id, entity_type, entity_id, action, \"before\", \"after\") "
                               "VALUES (:o, 'ABSENCE', :i, 'CANCEL', '{\"status\": \"ACTIVE\"}', '{\"status\": \"CANCELLED\"}') RETURNING id", o=cancel_op, i=to_cancel)
        admin_op = operation(conn, 'LOAD_ADJUSTMENT', 'ADMIN', 'synthetic')
        new_adjustment = one(conn, "INSERT INTO load_adjustments (academic_year_id, teacher_id, activity_type, amount, kind, operation_id) "
                                   "VALUES (:y, :t, 'HALLWAY', -0.5, 'MANUAL', :o) RETURNING id", y=year_id, t=people[5], o=admin_op)
        new_mail = one(conn, "INSERT INTO email_logs (recipient_email, subject, status) VALUES ('despues@x.test', 'Aviso posterior', 'SUCCESS') RETURNING id")
    expected = {
        'operations': {new_op, close_op, cancel_op, admin_op},
        'record_changes': {new_change},
        'absences': {new_need, to_cancel, old_need},  # old_need: its projected substitute was released
        'duty_assignments': {new_assignment, old_assignment},
        'load_adjustments': {new_adjustment},
        'email_logs': {new_mail},
    }
    before = {'operations': {old_op, old_admin_op}, 'record_changes': {old_change}, 'absences': {quiet_need},
              'duty_assignments': {quiet_assignment}, 'load_adjustments': {old_adjustment}, 'email_logs': {old_mail}}
    return engine, since.isoformat(), expected, before


def mail_state(engine):
    with engine.connect() as conn:
        return conn.execute(text('SELECT * FROM email_logs ORDER BY id')).all()


def run(capsys, monkeypatch, role, since, output, recipient):
    monkeypatch.setenv('DELTA_DATABASE_URL', role_url(role))  # never on the command line
    monkeypatch.delenv('BACKUP_RECIPIENT', raising=False)
    argv = ['--since', since, '--output', str(output)] + (['--recipient', recipient] if recipient else [])
    code = extract_delta.main(argv)
    return code, capsys.readouterr().out


def test_the_delta_holds_only_what_happened_after_since(timeline, capsys, monkeypatch, tmp_path):
    engine, since, expected, before = timeline
    state, mails = history_state(engine), mail_state(engine)
    key = pyrage.x25519.Identity.generate()
    output = tmp_path / 'delta.json.age'
    code, out = run(capsys, monkeypatch, 'sustituye_backup', since, output, str(key.to_public()))
    assert code == 0, out
    assert history_state(engine) == state and mail_state(engine) == mails  # read-only
    body = output.read_bytes()
    assert body.startswith(b'age-encryption.org/v1') and b'despues@x.test' not in body
    document = json.loads(pyrage.decrypt(body, [key]))
    manifest, tables = document['manifest'], document['tables']
    for name, ids in expected.items():
        assert {row['id'] for row in tables[name]} == ids, name
        assert not {row['id'] for row in tables[name]} & before[name], name
        assert manifest['tables'][name] == {'row_count': len(ids), 'sha256': sha256_of(tables[name])}, name
    assert manifest['sha256'] == sha256_of({'alembic_revision': manifest['alembic_revision'], 'since': manifest['since'],
                                            'tables': {n: e['sha256'] for n, e in manifest['tables'].items()}})
    assert (manifest['format'], manifest['isolation'], manifest['role'], manifest['complete']) == \
        ('sustituye-rollback-delta', 'REPEATABLE READ, READ ONLY', 'sustituye_backup', True)
    new_absence = next(row for row in tables['absences'] if row['source'] == 'SYNC')
    assert new_absence['external_ref'] == 'resp-0042'
    assert next(row for row in tables['absences'] if row['status'] == 'CANCELLED')['cancelled_operation_id'] in expected['operations']
    closed = next(row for row in tables['duty_assignments'] if row['status'] == 'RELEASED')
    assert closed['closed_operation_id'] in expected['operations'] and closed['opened_operation_id'] not in expected['operations']
    # migration 014: the hours of each assignment (P1 08:25-09:20, P2 09:20-10:15) are in the delta
    assert {(row['session_start'][:5], row['session_end'][:5]) for row in tables['duty_assignments']} == {('08:25', '09:20'), ('09:20', '10:15')}
    assert tables['email_logs'][0]['recipient_email'] == 'despues@x.test'
    # console: counts and hashes only
    assert 'RESULT extracted exit=0' in out and f"sha256={manifest['sha256']}" in out
    assert 'x.test' not in out and 'resp-0042' not in out and 'tarea nueva' not in out and 'postgresql' not in out


def test_without_recipient_it_exits_4_and_writes_nothing(timeline, capsys, monkeypatch, tmp_path):
    engine, since, _, _ = timeline
    code, out = run(capsys, monkeypatch, 'sustituye_backup', since, tmp_path / 'delta.json.age', None)
    assert code == 4 and 'X-RECIPIENT-MISSING' in out
    assert list(tmp_path.iterdir()) == []


def test_a_role_without_access_to_the_personal_columns_exits_2_and_writes_nothing(timeline, capsys, monkeypatch, tmp_path):
    engine, since, _, _ = timeline
    state = history_state(engine)
    code, out = run(capsys, monkeypatch, 'sustituye_diag', since, tmp_path / 'delta.json.age', str(pyrage.x25519.Identity.generate().to_public()))
    assert code == 2 and 'INCOMPLETE P-6' in out, out
    assert 'email_logs.recipient_email' in out and 'email_logs.error_message' in out
    assert list(tmp_path.iterdir()) == []
    assert history_state(engine) == state

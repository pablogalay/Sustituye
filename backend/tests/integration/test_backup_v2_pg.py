"""Backup export format 2 against PostgreSQL 16 (design v3.1, 8.3 and 8.8; step b10), on
SYNTHETIC data only, exported by the API AS sustituye_app with the grants of
ops/roles/grants.sql (T9 included) and nothing else.

* B-01: completeness against information_schema (every table and column of schema public but
  alembic_version) and against pg_sequences (every sequence, with its real state).
* B-02: two exports without writes in between give the same table and global hashes (the
  ciphertext always differs).
* B-04: a writer that commits DURING the export is not seen half-way: the export is one
  REPEATABLE READ snapshot.
* A sequence the role cannot read, or a sequence of a table with rows that reads NULL, makes
  the export fail (500 BACKUP_SEQUENCE_UNREADABLE) instead of producing a false value.
The age keys are generated here and never written to disk.
"""
import json
from datetime import timedelta

import pyrage
import pytest
from sqlalchemy import text

from app import backup_v2
from app.backup_format import EXPORT_TABLES
from app.core.startup_checks import EXPECTED_ALEMBIC_REVISION

from .conftest import admin_engine, apply_grants
from .history_helpers import absence
from .test_history_backfill import FUTURE
from .test_restore_pg import populated  # noqa: F401  (fixture: schema at head with LEGACY and new history rows)


@pytest.fixture()
def api(app_sessionmaker, monkeypatch):
    """TestClient whose requests use sustituye_app (one session per request), an administrator
    token and a fresh age identity whose public key is BACKUP_RECIPIENT. Unlike pg_client it
    does NOT empty the tables: it serves the data prepared by ``populated``."""
    from fastapi.testclient import TestClient
    from app.database import get_db
    from app.main import app

    def override():
        db = app_sessionmaker()
        try: yield db
        finally: db.close()

    key = pyrage.x25519.Identity.generate()
    monkeypatch.setenv('BACKUP_RECIPIENT', str(key.to_public()))
    app.dependency_overrides[get_db] = override
    try:
        client = TestClient(app)
        token = client.post('/auth/login', json={'email': 'admin@school.local', 'password': 'admin123'}).json()['access_token']
        yield client, {'Authorization': f'Bearer {token}'}, key
    finally:
        app.dependency_overrides.pop(get_db, None)


def export(api):
    client, headers, key = api
    response = client.get('/backup/export/v2', headers=headers)
    assert response.status_code == 200, response.text
    return response.content, json.loads(pyrage.decrypt(response.content, [key]))


def test_b01_export_is_complete_against_information_schema_and_pg_sequences(populated, api):
    _, document = export(api)
    manifest = document['manifest']
    with admin_engine().connect() as conn:
        schema = {}
        for table, column, nullable in conn.execute(text(
                "SELECT table_name, column_name, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name NOT IN ('alembic_version', 'v_teacher_load') ORDER BY table_name, ordinal_position")):
            schema.setdefault(table, []).append((column, nullable == 'YES'))
        counts = {table: conn.execute(text(f'SELECT count(*) FROM {table}')).scalar() for table in schema}
        sequences = {name: tuple(conn.execute(text(f'SELECT last_value, is_called FROM {name}')).one())
                     for (name,) in conn.execute(text("SELECT sequencename FROM pg_sequences WHERE schemaname = 'public'"))}
    # read after the export, which then left its own operation (8.6): it is not in the file
    counts['operations'] -= 1
    sequences['operations_id_seq'] = (sequences['operations_id_seq'][0] - 1, True)
    # every table and every column of the database is in the file: nothing more, nothing less
    # (the view v_teacher_load is derived from two of them)
    assert set(schema) == set(document['tables']) == set(manifest['tables']) == set(EXPORT_TABLES)
    for table, columns in schema.items():
        entry = manifest['tables'][table]
        assert [(c['name'], c['nullable']) for c in entry['columns']] == columns, table
        assert all(set(row) == {name for name, _ in columns} for row in document['tables'][table]), table
        assert entry['row_count'] == counts[table] == len(document['tables'][table]), table
    assert sum(counts.values()) > 0 and counts['duty_assignments'] and counts['operations'] and counts['record_changes']
    # every sequence, with its real state (read by the superuser straight from the sequence)
    assert {s['name'] for s in document['sequences']} == set(sequences)
    for entry in document['sequences']:
        last_value, is_called = sequences[entry['name']]
        assert (entry['last_value'], entry['is_called']) == (last_value, is_called), entry['name']
        assert entry['table'] in EXPORT_TABLES and entry['column'] == 'id'
    assert {s['table'] for s in document['sequences'] if s['is_called']} >= {'operations', 'duty_assignments', 'record_changes', 'academic_years', 'timeslots'}
    assert manifest['alembic_revision'] == EXPECTED_ALEMBIC_REVISION
    assert manifest['isolation'] == 'REPEATABLE READ, READ ONLY'
    assert dict(manifest['tables']['absences']['columns'][0]) == {'name': 'id', 'type': 'integer', 'nullable': False}
    assert {c['name']: c['type'] for c in manifest['tables']['absences']['columns']}['created_at'] == 'timestamp with time zone'
    assert all(value.endswith('Z') for value in (row['created_at'] for row in document['tables']['absences']))
    # migration 014: the hours copied into every assignment travel in the file, never null
    assert {c['name']: c['nullable'] for c in manifest['tables']['duty_assignments']['columns'] if c['name'].startswith('session_')} == \
        {'session_date': False, 'session_start': False, 'session_end': False}
    hours = {slot['id']: (slot['start_time'], slot['end_time']) for slot in document['tables']['timeslots']}
    assert all((row['session_start'], row['session_end']) == hours[row['timeslot_id']] for row in document['tables']['duty_assignments'])


def test_b02_two_exports_without_writes_differ_only_in_the_record_of_the_first(populated, api):
    (first_body, first), (second_body, second) = export(api), export(api)
    assert first_body != second_body
    assert {n for n, e in first['manifest']['tables'].items() if e['sha256'] != second['manifest']['tables'][n]['sha256']} == {'operations'}
    assert second['tables']['operations'][:-1] == first['tables']['operations'] and second['tables']['operations'][-1]['kind'] == 'BACKUP_EXPORT'
    assert first['manifest']['exported_at'] <= second['manifest']['exported_at']


def test_b04_a_concurrent_writer_is_not_seen_half_way(populated, app_sessionmaker, monkeypatch):
    """After the export has read 'teachers' (and so taken its snapshot), another transaction
    commits a new teacher AND an absence of that teacher. Read with READ COMMITTED the absence
    would appear without its teacher; in the snapshot neither appears."""
    with admin_engine().connect() as conn:
        before = {t: conn.execute(text(f'SELECT count(*) FROM {t}')).scalar() for t in ('teachers', 'absences')}
        slot = conn.execute(text("SELECT min(id) FROM timeslots WHERE weekday = 'Monday'")).scalar()
    written = {}
    real_read_table = backup_v2._read_table

    def read_table_then_write(conn, name):
        result = real_read_table(conn, name)
        if name == 'teachers' and not written:
            with populated.begin() as writer:  # sustituye_migrator, its own connection and transaction
                written['teacher'] = writer.execute(text("INSERT INTO teachers (first_name,last_name,email,active) "
                                                         "VALUES ('W','Writer','writer@x.test',true) RETURNING id")).scalar()
                written['absence'] = absence(writer, FUTURE + timedelta(days=14), slot, written['teacher'], source='MANUAL')
        return result

    monkeypatch.setattr(backup_v2, '_read_table', read_table_then_write)
    with app_sessionmaker() as db:
        document = backup_v2.build_export(db).document
    assert written, 'the writer did not run'
    with admin_engine().connect() as conn:
        assert conn.execute(text('SELECT count(*) FROM absences WHERE id = :i'), {'i': written['absence']}).scalar() == 1  # committed
    assert document['manifest']['tables']['teachers']['row_count'] == before['teachers']
    assert document['manifest']['tables']['absences']['row_count'] == before['absences']
    assert written['teacher'] not in {row['id'] for row in document['tables']['teachers']}
    assert written['absence'] not in {row['id'] for row in document['tables']['absences']}
    # sequences are not transactional: the absence id was consumed, so the exported state is
    # at least that id (a restore would never reuse it)
    sequence = next(s for s in document['sequences'] if s['table'] == 'absences')
    assert sequence['is_called'] and sequence['last_value'] >= written['absence']


def test_export_runs_as_the_application_role_in_a_read_only_snapshot(populated, app_sessionmaker):
    with app_sessionmaker() as db:
        assert db.execute(text('SELECT current_user')).scalar() == 'sustituye_app'
        db.rollback()
        export_ = backup_v2.build_export(db)
        assert not db.in_transaction()  # the snapshot transaction is closed (rolled back)
    assert export_.manifest['complete'] is True and export_.manifest['isolation'] == 'REPEATABLE READ, READ ONLY'


@pytest.mark.parametrize('case', ['privilege_missing', 'never_called_with_rows'])
def test_an_unreadable_sequence_fails_the_export_without_a_file(populated, api, case):
    client, headers, _ = api
    try:
        with admin_engine().begin() as conn:
            if case == 'privilege_missing':
                conn.execute(text("REVOKE ALL ON SEQUENCE operations_id_seq FROM sustituye_app"))
            else:  # rows inserted with explicit ids: the sequence reads NULL although the table has rows
                conn.execute(text("ALTER SEQUENCE email_logs_id_seq RESTART"))  # is_called = false: pg_sequences shows NULL
                assert conn.execute(text('SELECT count(*) FROM email_logs')).scalar() > 0
        response = client.get('/backup/export/v2', headers=headers)
        assert response.status_code == 500
        assert response.json()['code'] == 'BACKUP_SEQUENCE_UNREADABLE'
        assert response.headers['content-type'].startswith('application/json') and 'content-disposition' not in response.headers
    finally:
        apply_grants()  # back to exactly the grants of the file


# ------------------------------------------------------------------ Phase 1C.2: the operation BACKUP_EXPORT
def exports_recorded():
    with admin_engine().connect() as conn:
        return conn.execute(text("SELECT id, actor_type, actor_teacher_id, actor_label FROM operations WHERE kind = 'BACKUP_EXPORT' ORDER BY id")).all()


def test_each_export_leaves_one_operation_that_is_not_in_its_own_file(populated, api):
    before = len(exports_recorded())
    _, document = export(api)
    recorded = exports_recorded()
    assert len(recorded) == before + 1
    last = recorded[-1]
    assert last.actor_type == 'ADMIN' and last.actor_teacher_id is None and last.actor_label.startswith('ADMIN:') and '@' not in last.actor_label
    assert last.id not in {row['id'] for row in document['tables']['operations']}  # written after the snapshot


def test_set_transaction_is_the_first_statement_of_the_snapshot(populated, api, app_sessionmaker):
    """O-1: nothing the route depends on (session, identity) may use the transaction before."""
    from sqlalchemy import event
    engine, statements = app_sessionmaker.kw['bind'], []
    def began(conn): statements.append('BEGIN')
    def executed(conn, cursor, statement, *_): statements.append(' '.join(statement.split()))
    event.listen(engine, 'begin', began); event.listen(engine, 'before_cursor_execute', executed)
    try: export(api)
    finally: event.remove(engine, 'begin', began); event.remove(engine, 'before_cursor_execute', executed)
    transactions = ' | '.join(statements).split('BEGIN | ')[1:]
    snapshot, record = transactions[-2:]
    assert snapshot.startswith('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
    assert 'INSERT INTO' not in snapshot and record.startswith('INSERT INTO operations')


def test_an_export_that_cannot_be_recorded_is_not_delivered(populated, api):
    client, headers, _ = api
    before = len(exports_recorded())
    try:
        with admin_engine().begin() as conn: conn.execute(text('REVOKE INSERT ON operations FROM sustituye_app'))
        response = client.get('/backup/export/v2', headers=headers)
    finally: apply_grants()
    assert response.status_code == 500 and response.json()['code'] == 'insufficient_privilege'
    assert b'age-encryption' not in response.content and 'content-disposition' not in response.headers
    assert len(exports_recorded()) == before

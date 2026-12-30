"""scripts/diagnose_seed_traces.py against PostgreSQL 16 (step b08), on SYNTHETIC data only."""
import json

import pytest
from sqlalchemy import text

from app.devtools.seed_demo import CLASSROOM_NAMES, GROUP_NAMES, PERIOD_TIMES, WEEKDAYS, populate
from scripts import diagnose_seed_traces as tool

from .conftest import admin_engine, migrator_url, reset_schema, role_url, run_alembic, truncate_all

PERSONAL = ('teacher1', '@', 'Example01', 'Zutanita', 'Perengánez', 'ficticio.test', '3ESO', 'Lab 2')
INSERT_TEACHER = 'INSERT INTO teachers (first_name, last_name, email, active) VALUES (:f, :l, :m, true) RETURNING id'
INSERT_SLOT = 'INSERT INTO timeslots (weekday, period_number, start_time, end_time) VALUES (:d, :p, :s, :e) RETURNING id'


@pytest.fixture(scope='module')
def copy_008(pg_roles):
    reset_schema(admin_engine())
    run_alembic('upgrade', '008_utc_timestamps')
    yield
    reset_schema(admin_engine())
    run_alembic('upgrade', 'head')


@pytest.fixture()
def empty(copy_008, pg_engine):
    truncate_all()
    return pg_engine


def old_seed(conn):
    """The rows the seed of the old container (app/seed.py) left in an empty database."""
    for i in range(1, 21): conn.execute(text(INSERT_TEACHER), {'f': f'Teacher{i}', 'l': f'Example{i:02}', 'm': f'teacher{i}@school.local'})
    for table, names in (('class_groups', GROUP_NAMES), ('classrooms', CLASSROOM_NAMES)):
        for name in names: conn.execute(text(f'INSERT INTO {table} (name) VALUES (:n)'), {'n': name})
    for day in WEEKDAYS:
        for period, (start, end) in enumerate(PERIOD_TIMES, start=1): conn.execute(text(INSERT_SLOT), {'d': day, 'p': period, 's': start, 'e': end})
    conn.execute(text("INSERT INTO availability (teacher_id, timeslot_id, duty_type) SELECT t.id, s.id, CASE WHEN (t.id + s.id) % 5 <> 0 THEN 'GUARD' ELSE 'SUPPORT' END "
                      'FROM teachers t, timeslots s WHERE (t.id + s.id) % 4 <> 0'))


def real_teacher(conn, n=1):
    return conn.execute(text(INSERT_TEACHER), {'f': f'Zutanita{n}', 'l': f'Perengánez{n}', 'm': f'zutanita.{n}@ficticio.test'}).scalar()


@pytest.fixture()
def run(monkeypatch, tmp_path, capsys):
    def call(code, url=None):
        monkeypatch.setenv(tool.URL_VARIABLE, url or migrator_url())
        folder = tmp_path / f'out{len(list(tmp_path.iterdir()))}'
        exit_code = tool.main(['--output-dir', str(folder)])
        printed = capsys.readouterr()
        assert exit_code == code, printed.err
        outputs = [f.read_text(encoding='utf-8') for f in sorted(folder.iterdir())]  # .json, .md
        assert len(outputs) == 2 and all(tool.NOTICE in output for output in (printed.out, *outputs))
        everything = (printed.out + printed.err + ''.join(outputs)).lower()
        assert not [mark for mark in (*PERSONAL, 'demostrado') if mark.lower() in everything]
        report = json.loads(outputs[0])
        assert report['exit_code'] == code
        result = report['diagnosis']
        result['by_code'] = {i['code']: i for i in result['indicators']}
        result['detected'] = {i['code'] for i in result['indicators'] if i['status'] == 'DETECTADO'}
        return result
    return call


def test_real_looking_data_has_no_indicator(empty, run):
    with empty.begin() as conn:
        teacher = real_teacher(conn)
        slots = [conn.execute(text(INSERT_SLOT), {'d': 'Monday', 'p': p, 's': f'{8 + p:02}:00', 'e': f'{8 + p:02}:50'}).scalar() for p in range(1, 5)]
        conn.execute(text("INSERT INTO class_groups (name) VALUES ('1A'), ('Otro')"))
        conn.execute(text("INSERT INTO classrooms (name) VALUES ('Gym')"))
        conn.execute(text("INSERT INTO availability (teacher_id, timeslot_id, duty_type) VALUES (:t, :s, 'GUARD')"), {'t': teacher, 's': slots[0]})
    result = run(0)
    assert (result['classification'], result['complete'], result['detected']) == ('SIN_INDICIOS', True, set())
    assert result['by_code']['I-7']['status'] == 'CONTEXTO' and result['by_code']['I-2']['data']['names_found'] == 1


def test_the_old_seed_untouched_shows_every_strong_indicator(empty, run):
    with empty.begin() as conn: old_seed(conn)
    result = run(1)
    assert result['classification'] == 'INDICIO_FUERTE'
    assert {c: result['by_code'][c]['count'] for c in result['detected']} == {'I-1': 20, 'I-2': 6, 'I-3': 5, 'I-4': 35, 'I-6': 20}
    six = result['by_code']['I-6']['data']
    assert six['availability_total'] == six['availability_matching'] > 0


def test_seeded_teachers_deleted_afterwards_leave_only_weak_indicators(empty, run):
    """The situation described in 9.3: the timetable stays in use, the example teachers are gone."""
    with empty.begin() as conn:
        old_seed(conn)
        conn.execute(text('DELETE FROM availability')); conn.execute(text('DELETE FROM teachers'))
        teacher, other = real_teacher(conn, 1), real_teacher(conn, 2)
        conn.execute(text('INSERT INTO absences (date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, created_at) '
                          "VALUES (DATE '2026-10-05', (SELECT min(id) FROM timeslots), :t, 1, 1, '-', now())"), {'t': teacher})
        # Not every session of the pattern: no signal, however many rows match.
        conn.execute(text("INSERT INTO availability (teacher_id, timeslot_id, duty_type) SELECT CAST(:t AS integer), id, 'GUARD' FROM timeslots WHERE id % 2 = 0"), {'t': other})
    result = run(1)
    assert result['classification'] == 'INDICIO_DEBIL' and result['detected'] == {'I-4', 'I-5'}
    assert result['by_code']['I-5']['data']['missing_ids'] == {'teachers': '1-20'}
    assert result['by_code']['I-2']['data']['used'] == 1  # one of the groups is in use: no indicator
    six = result['by_code']['I-6']['data']
    assert 0 < six['availability_matching'] < six['availability_total']


def test_an_example_address_with_a_real_name_is_counted_but_is_no_indicator(empty, run):
    with empty.begin() as conn: conn.execute(text(INSERT_TEACHER), {'f': 'Zutanita', 'l': 'Perengánez', 'm': 'teacher1@school.local'})
    one = run(0)['by_code']['I-1']
    assert one['status'] == 'NO_DETECTADO' and one['data']['email_pattern_matches'] == 1


def test_a_role_without_access_to_the_addresses_gets_a_provisional_classification(clean_db, run):
    with clean_db.begin() as conn: real_teacher(conn)
    result = run(1, role_url('sustituye_diag'))
    assert result['by_code']['I-1']['status'] == 'NO_EVALUABLE' and result['not_evaluable'] == ['I-1']
    assert (result['classification'], result['complete']) == ('SIN_INDICIOS', False)


def test_the_current_demo_seed_is_cited_by_its_operation(clean_db, pg_sessionmaker, run):
    with pg_sessionmaker() as db:
        operation = populate(db)['operation_id']
        db.commit()
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        conn.execute(text('UPDATE availability SET valid_from = NULL WHERE id = (SELECT min(id) FROM availability)'))
    result = run(1)
    assert result['demo_seed_operations'] == [operation] and {'I-1', 'I-6'} <= result['detected']
    assert result['by_code']['I-7']['count'] == 1

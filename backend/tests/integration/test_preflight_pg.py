"""scripts/preflight_migration.py against PostgreSQL 16 (step b09), on SYNTHETIC data only.

PRE runs on a copy at revision 007 or 008 built by the real Alembic CLI, with the owner's URL;
POST on the migrated schema with the real roles. Every person is invented and recognisable
(MARKS), so that a name or an address in any output is found.
"""
import json
import subprocess
from datetime import date

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from scripts import diagnose_seed_traces, preflight_migration as preflight
from scripts.diagnose_seed_traces import read_only_transaction

from .conftest import admin_engine, migrator_url, reset_schema, role_url, run_alembic, truncate_all
from .test_history_backfill import FUTURE

DAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')
MARKS = ('Zutanita', 'Perengánez', 'ficticio.test', 'Aula Inventada', 'Grupo Inventado', 'TAREA-PRIVADA')
MONDAY = date(2026, 10, 5)
LAST_LEGACY_DAY = date(2026, 8, 31)  # also a Monday
PRE_CODES = [c.code for c in preflight.CHECKS if 'PRE' in c.phases]
POST_CODES = [c.code for c in preflight.CHECKS if 'POST' in c.phases]
INSERT_SLOT = 'INSERT INTO timeslots (weekday, period_number, start_time, end_time) VALUES (:d, :p, :s, :e) RETURNING id'
INSERT_TEACHER = 'INSERT INTO teachers (first_name, last_name, email, active, duty_weight) VALUES (:f, :l, :m, true, 1) RETURNING id'


# ------------------------------------------------------------------ databases
def current_revision():
    with admin_engine().connect() as conn:
        if not conn.execute(text("SELECT to_regclass('public.alembic_version') IS NOT NULL")).scalar(): return None
        return conn.execute(text('SELECT version_num FROM alembic_version')).scalar()


@pytest.fixture(scope='module', autouse=True)
def head_afterwards(pg_roles):
    yield
    reset_schema(admin_engine())
    run_alembic('upgrade', 'head')


def empty_copy(revision):
    if current_revision() != revision:
        reset_schema(admin_engine())
        run_alembic('upgrade', revision)
    truncate_all()


class School:
    """Sessions P1-P3 (not the timetable of the seed), 14 teachers, one group and one room."""
    def __init__(self, conn, hallway='hallway_duties', days=DAYS):
        self.hallway = hallway
        self.slots = {(day, p): conn.execute(text(INSERT_SLOT), {'d': day, 'p': p, 's': f'{8 + p:02}:00', 'e': f'{8 + p:02}:50'}).scalar()
                      for day in days for p in (1, 2, 3)}
        self.t = [None] + [conn.execute(text(INSERT_TEACHER), {'f': f'Zutanita{i}', 'l': f'Perengánez{i}', 'm': f'zutanita.{i}@ficticio.test'}).scalar()
                           for i in range(1, 15)]
        self.group = conn.execute(text("INSERT INTO class_groups (name) VALUES ('Grupo Inventado') RETURNING id")).scalar()
        self.room = conn.execute(text("INSERT INTO classrooms (name) VALUES ('Aula Inventada') RETURNING id")).scalar()

    def absence(self, conn, day, weekday, period, absent, substitute=None):
        return conn.execute(text('INSERT INTO absences (date, timeslot_id, absent_teacher_id, class_group_id, classroom_id, task_left, substitute_teacher_id, created_at) '
                                 "VALUES (:d, :s, :a, :g, :r, 'TAREA-PRIVADA', :u, now()) RETURNING id"),
                            {'d': day, 's': self.slots[weekday, period], 'a': self.t[absent], 'g': self.group, 'r': self.room,
                             'u': self.t[substitute] if substitute else None}).scalar()

    def post(self, conn, day, weekday, period, post, teacher=None, weight=1.0):
        column, value = (', source', ", 'LEGACY'") if self.hallway == 'hallway_posts' else ('', '')  # NOT NULL since 015
        return conn.execute(text(f'INSERT INTO {self.hallway} (date, timeslot_id, post, teacher_id, weight{column}) VALUES (:d, :s, :p, :t, :w{value}) RETURNING id'),
                            {'d': day, 's': self.slots[weekday, period], 'p': post, 't': self.t[teacher] if teacher else None, 'w': weight}).scalar()

    def counter(self, conn, teacher, weekday, period, count):
        conn.execute(text('INSERT INTO assignment_statistics (teacher_id, timeslot_id, assignment_count) VALUES (:t, :s, :c)'),
                     {'t': self.t[teacher], 's': self.slots[weekday, period], 'c': count})


@pytest.fixture()
def school(pg_engine):
    """A copy at 008 with nothing to report (against the empty baseline)."""
    empty_copy('008_utc_timestamps')
    return fill(pg_engine)


def fill(engine):
    with engine.begin() as conn:
        s = School(conn)
        s.absence(conn, MONDAY, 'Monday', 1, 1, 2)
        s.post(conn, MONDAY, 'Monday', 1, 'GROUND', 3)
        s.counter(conn, 2, 'Monday', 1, 1)
        return s


def add_known_anomalies(conn, s):
    """Exactly the recorded baseline: L-01 52, L-02 5 pairs, L-03 1 pair and 1 duplicate, L-04 13."""
    def posts(day, weekdays, period=1, held=None):
        for weekday in weekdays:
            for post in ('GROUND', 'FIRST', 'SECOND'): s.post(conn, day, weekday, period, post, (held or {}).get((weekday, post)))
    sat, tue, wed, thu, next_thu, next_fri = (date(2026, 9, d) for d in (12, 15, 16, 17, 24, 25))
    s.absence(conn, sat, 'Monday', 1, 5); posts(sat, ['Monday'])
    for teacher in range(5, 10): s.absence(conn, tue, 'Monday', 2, teacher)
    posts(tue, ['Monday', 'Wednesday', 'Thursday', 'Friday'],
          held={(day, post): teacher for day in ('Monday', 'Wednesday') for teacher, post in enumerate(('GROUND', 'FIRST', 'SECOND'), start=1)})
    posts(tue, ['Monday'], period=3)
    s.absence(conn, wed, 'Monday', 2, 5); s.absence(conn, wed, 'Monday', 3, 6); s.absence(conn, wed, 'Monday', 3, 7)
    posts(wed, ['Monday', 'Tuesday', 'Thursday', 'Friday'], held={('Monday', 'GROUND'): 1, ('Tuesday', 'GROUND'): 1})
    s.post(conn, wed, 'Wednesday', 2, 'GROUND', 5)  # working while absent (Monday P2, same hours)
    s.absence(conn, thu, 'Monday', 1, 9); posts(thu, ['Monday'])
    s.absence(conn, thu, 'Thursday', 1, 8); s.absence(conn, thu, 'Thursday', 1, 8)
    posts(next_thu, ['Monday']); posts(next_thu, ['Monday'], period=2)
    posts(next_fri, ['Monday'], held={('Monday', 'GROUND'): 1}); s.post(conn, next_fri, 'Friday', 1, 'GROUND', 1)
    for teacher in range(1, 14): s.counter(conn, teacher, 'Friday', 3, 1)


# ------------------------------------------------------------------ running the tool
@pytest.fixture()
def run(monkeypatch, tmp_path, capsys):
    """Runs the real command line in this process. The URLs travel in the environment, so no
    assertion can print them. Every run checks that no output holds personal data."""
    def call(phase, *args, code, app_url=None):
        monkeypatch.setenv(preflight.URL_VARIABLE, migrator_url())
        monkeypatch.setenv(preflight.APP_URL_VARIABLE, app_url or role_url('sustituye_app'))
        folder = tmp_path / f'out{len(list(tmp_path.iterdir()))}'
        exit_code = preflight.main(['--phase', phase, '--output-dir', str(folder), *args])
        printed = capsys.readouterr()
        files = sorted(folder.iterdir()) if folder.exists() else []
        everything = printed.out + printed.err + ''.join(f.read_text(encoding='utf-8') for f in files)
        assert not [mark for mark in MARKS if mark.lower() in everything.lower()]
        if not files:
            assert exit_code == code, printed.err
            return {'error': printed.err}
        report = json.loads(files[0].read_text(encoding='utf-8'))
        assert exit_code == code, {c['code']: (c['status'], c['data']) for c in report['checks'] if c['status'] not in ('CORRECTO', 'NO_EVALUADO')}
        assert [f.suffix for f in files] == ['.json', '.md'] and report['exit_code'] == code
        report['by_code'] = {c['code']: c for c in report['checks']}
        report['detected'] = {c['code'] for c in report['checks'] if c['status'] == 'DETECTADO'}
        report['markdown'] = files[1].read_text(encoding='utf-8')
        return report
    return call


EMPTY = ('--baseline', 'vacia')


# ------------------------------------------------------------------ PRE: clean, known and new
def test_a_clean_copy_gives_0_and_evaluates_every_pre_code(school, run):
    report = run('PRE', *EMPTY, code=0)
    assert {c: report['by_code'][c]['status'] for c in PRE_CODES} == dict.fromkeys(PRE_CODES, 'CORRECTO')
    others = {c['status'] for c in report['checks'] if c['code'] not in PRE_CODES}
    assert len(report['checks']) == 29 and others == {'NO_EVALUADO'}
    mark = report['database_fingerprint']
    assert mark['revision'] == ['008_utc_timestamps'] and mark['rows']['teachers'] == 14 and len(mark['schema_sha256']) == 64
    assert set(report['observations'].values()) == {0}


def test_a_clean_copy_still_at_007_is_accepted(pg_engine, run):
    empty_copy('007_email_logs')
    fill(pg_engine)
    assert run('PRE', *EMPTY, code=0)['database_fingerprint']['revision'] == ['007_email_logs']


def test_the_exact_baseline_gives_1_and_only_the_l_codes(school, pg_engine, run):
    with pg_engine.begin() as conn: add_known_anomalies(conn, school)
    report = run('PRE', code=1)
    assert report['detected'] == {'L-01', 'L-02', 'L-03', 'L-04'}
    assert {c: report['by_code'][c]['count'] for c in ('L-01', 'L-02', 'L-04')} == {'L-01': 52, 'L-02': 5, 'L-04': 13}
    assert report['baseline'] == 'centro-2026-09-23' and len(report['by_code']['L-01']['ids']) == 50


def test_one_anomaly_more_than_the_baseline_gives_3(school, pg_engine, run):
    with pg_engine.begin() as conn:
        add_known_anomalies(conn, school)
        extra = school.absence(conn, date(2026, 9, 17), 'Monday', 3, 10)
    report = run('PRE', code=3)
    assert report['detected'] == {'L-01', 'L-02', 'L-03', 'L-04', 'M-01'}
    check = report['by_code']['M-01']
    assert check['data']['por_encima [observado, base]'] == {'L-01 absence WEEKDAY_MISMATCH 2026-09-17': [2, 1]}
    assert f'absence {extra}' in check['ids']


LAST_OF_24 = "(SELECT max(id) FROM hallway_duties WHERE date = DATE '2026-09-24')"


def test_one_anomaly_less_than_the_baseline_gives_3_and_asks_for_a_review(school, pg_engine, run):
    with pg_engine.begin() as conn:
        add_known_anomalies(conn, school)
        conn.execute(text(f'DELETE FROM hallway_duties WHERE id = {LAST_OF_24}'))
    report = run('PRE', code=3)
    check = report['by_code']['M-01']
    assert check['status'] == 'DETECTADO' and check['data']['aviso'] == 'posible corrección manual; revisar'
    assert check['data']['por_debajo [observado, base]'] == {'L-01 hallway_post WEEKDAY_MISMATCH 2026-09-24': [5, 6]}
    assert 'posible corrección manual; revisar' in report['markdown']


def test_a_corrected_and_a_new_anomaly_on_another_date_do_not_cancel_out(school, pg_engine, run):
    with pg_engine.begin() as conn:
        add_known_anomalies(conn, school)
        conn.execute(text(f"UPDATE hallway_duties SET date = DATE '2026-10-01' WHERE id = {LAST_OF_24}"))
    data = run('PRE', code=3)['by_code']['M-01']['data']
    assert data['por_encima [observado, base]'] and data['por_debajo [observado, base]']


def test_a_copy_without_the_known_anomalies_is_never_0_with_the_default_baseline(school, run):
    assert run('PRE', code=3)['detected'] == {'M-01', 'M-02'}


# ------------------------------------------------------------------ PRE: one case per code
def slot(conn, *values): conn.execute(text(INSERT_SLOT), dict(zip('dpse', values)))
def e04(conn, s): slot(conn, 'Sunday', 1, '09:00', '09:50')
def e04_hours(conn, s): slot(conn, 'Monday', 6, '15:00', '14:00')
def e05(conn, s): slot(conn, 'Monday', 4, '09:30', '09:45')
def e06(conn, s): s.absence(conn, date(2027, 9, 6), 'Monday', 1, 4)
def e07(conn, s): s.absence(conn, MONDAY, 'Monday', 2, 4, 4); s.counter(conn, 4, 'Monday', 2, 1)
def e08(conn, s): s.post(conn, MONDAY, 'Monday', 2, 'GROUND', 4, 0)
def e09(conn, s): s.post(conn, MONDAY, 'Monday', 1, 'FIRST', 2)
def e17(conn, s): s.absence(conn, LAST_LEGACY_DAY, 'Monday', 1, 4); s.post(conn, LAST_LEGACY_DAY, 'Monday', 1, 'GROUND')
def w02(conn, s): s.counter(conn, 4, 'Monday', 1, 0)
def w03(conn, s): s.post(conn, FUTURE, 'Monday', 1, 'GROUND', 4)
def w04(conn, s): conn.execute(text(INSERT_TEACHER), {'f': 'Teacher7', 'l': 'Example07', 'm': 'teacher7@school.local'})
def l01(conn, s): s.absence(conn, MONDAY, 'Tuesday', 1, 4)
def l02(conn, s): s.post(conn, MONDAY, 'Tuesday', 1, 'GROUND', 3)
def l03(conn, s): s.post(conn, MONDAY, 'Monday', 1, 'FIRST', 1)
def l03_twice(conn, s): s.absence(conn, MONDAY, 'Monday', 1, 1)
def l04(conn, s): s.counter(conn, 4, 'Monday', 1, 1)
def m02_below(conn, s): conn.execute(text('UPDATE assignment_statistics SET assignment_count = 0.5'))
def m02_nan(conn, s): conn.execute(text("UPDATE assignment_statistics SET assignment_count = 'NaN'"))
def m03(conn, s): s.post(conn, FUTURE, 'Monday', 1, 'GROUND', 4); s.absence(conn, FUTURE, 'Monday', 1, 4)


CASES = [(e04, 2, 'E-04'), (e04_hours, 2, 'E-04'), (e05, 2, 'E-05'), (e06, 2, 'E-06'), (e07, 2, 'E-07 L-03 M-01'), (e08, 2, 'E-08'),
         (e09, 2, 'E-09 L-02 M-01'), (e17, 2, 'E-17'), (w02, 1, 'W-02'), (w03, 1, 'W-03'), (w04, 1, 'W-04'), (l01, 3, 'L-01 M-01'), (l02, 3, 'L-01 L-02 M-01'),
         (l03, 3, 'L-03 M-01'), (l03_twice, 3, 'L-03 M-01'), (l04, 3, 'L-04 M-02'), (m02_below, 3, 'M-02'), (m02_nan, 3, 'M-02'),
         (m03, 3, 'W-03 L-03 M-01 M-03')]


@pytest.mark.parametrize('mutate, code, expected', CASES, ids=[case[0].__name__ for case in CASES])
def test_each_anomaly_triggers_its_code_and_no_other(school, pg_engine, run, mutate, code, expected):
    with pg_engine.begin() as conn: mutate(conn, school)
    report = run('PRE', *EMPTY, code=code)
    assert report['detected'] == set(expected.split())
    assert all(report['by_code'][c]['count'] > 0 for c in expected.split())


def test_e08_also_finds_a_null_weight(school, pg_engine, run):
    with pg_engine.begin() as conn:
        conn.execute(text('ALTER TABLE hallway_duties ALTER COLUMN weight DROP NOT NULL'))
        post = school.post(conn, MONDAY, 'Monday', 2, 'GROUND', 4, None)
    try:
        assert run('PRE', *EMPTY, code=2)['by_code']['E-08']['ids'] == [f'hallway_post {post}']
    finally:
        with pg_engine.begin() as conn: conn.execute(text('DELETE FROM hallway_duties'))
        with pg_engine.begin() as conn: conn.execute(text('ALTER TABLE hallway_duties ALTER COLUMN weight SET NOT NULL'))


def test_e10_a_history_table_with_rows_blocks_and_an_empty_one_is_only_noted(school, pg_engine, run):
    with pg_engine.begin() as conn: conn.execute(text('CREATE TABLE academic_years (id integer)'))
    try:
        check = run('PRE', *EMPTY, code=0)['by_code']['E-10']
        assert check['status'] == 'CORRECTO' and 'academic_years' in check['data']['aviso']
        with pg_engine.begin() as conn: conn.execute(text('INSERT INTO academic_years VALUES (1)'))
        assert run('PRE', *EMPTY, code=2)['by_code']['E-10']['data']['filas'] == {'academic_years': 1}
    finally:
        with pg_engine.begin() as conn: conn.execute(text('DROP TABLE academic_years'))


def test_e11_orphans_and_unvalidated_foreign_keys(school, pg_engine, run):
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        conn.execute(text("INSERT INTO availability (teacher_id, timeslot_id, duty_type) VALUES (:t, 99999, 'GUARD')"), {'t': school.t[4]})
    with pg_engine.begin() as conn:
        conn.execute(text('ALTER TABLE hallway_duties ADD CONSTRAINT fk_unchecked FOREIGN KEY (teacher_id) REFERENCES teachers (id) NOT VALID'))
    try:
        report = run('PRE', *EMPTY, code=2)
    finally:
        with pg_engine.begin() as conn: conn.execute(text('ALTER TABLE hallway_duties DROP CONSTRAINT fk_unchecked'))
    ids = report['by_code']['E-11']['ids']
    assert report['detected'] == {'E-11'} and len(ids) == 2 and 'foreign key fk_unchecked' in ids
    assert any(i.startswith('availability ') and i.endswith(' (timeslot_id)') for i in ids)


def test_e17_is_exactly_the_condition_that_makes_010_abort(school, pg_engine, run):
    """Compared with the real migration, on the same copy, on both sides of the condition."""
    with pg_engine.begin() as conn: e17(conn, school)
    report = run('PRE', *EMPTY, code=2)
    assert report['by_code']['E-17']['count'] == 2 and '| E-17 | Bloqueante |' in report['markdown']
    with pytest.raises(subprocess.CalledProcessError) as error: run_alembic('upgrade', '010_history_backfill')
    assert 'the only legacy records are dated 2026-08-31' in error.value.stderr and current_revision() == '008_utc_timestamps'
    # One earlier record makes the year representable: nothing to report, and 010 runs.
    with pg_engine.begin() as conn: school.post(conn, date(2026, 8, 24), 'Monday', 1, 'GROUND')
    assert run('PRE', *EMPTY, code=0)['by_code']['E-17']['status'] == 'CORRECTO'
    run_alembic('upgrade', '010_history_backfill')


def database_create(grant):
    with admin_engine().begin() as conn:
        name = conn.execute(text('SELECT quote_ident(current_database())')).scalar()
        conn.execute(text(f'GRANT CREATE ON DATABASE {name} TO sustituye_migrator' if grant else f'REVOKE CREATE ON DATABASE {name} FROM sustituye_migrator'))


def test_e02_the_migrations_role_must_be_able_to_create_the_extension(school, run):
    database_create(False)
    try:
        report = run('PRE', *EMPTY, code=2)
    finally:
        database_create(True)
    assert report['detected'] == {'E-02'} and 'btree_gist' in report['by_code']['E-02']['data']['problemas'][0]


def test_e01_pre_refuses_another_revision_and_evaluates_nothing_that_depends_on_it(clean_db, run):
    report = run('PRE', *EMPTY, code=2)
    assert report['detected'] == {'E-01'} and report['by_code']['E-04']['status'] == 'NO_EVALUABLE'
    assert report['by_code']['E-01']['data']['admitidas'] == ['007_email_logs', '008_utc_timestamps'] and 'observations' not in report


def test_a_failing_query_is_an_execution_error_not_a_pass(school, pg_engine, run):
    with pg_engine.begin() as conn: conn.execute(text('ALTER TABLE assignment_statistics RENAME COLUMN assignment_count TO renamed'))
    try:
        report = run('PRE', *EMPTY, code=4)
    finally:
        with pg_engine.begin() as conn: conn.execute(text('ALTER TABLE assignment_statistics RENAME COLUMN renamed TO assignment_count'))
    assert report['by_code']['W-02']['status'] == 'ERROR' and '42703' in report['by_code']['W-02']['data']['motivo']
    assert report['by_code']['L-01']['status'] == 'CORRECTO'  # the savepoint protects the other checks


# ------------------------------------------------------------------ POST
@pytest.fixture()
def migrated(clean_db):
    with clean_db.begin() as conn: return School(conn, 'hallway_posts', ('Monday',))


def add_posts(school, source, *posts):
    """Rows the triggers would never accept like this: superuser, in replica mode."""
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        for post in posts:
            row = school.post(conn, MONDAY, 'Monday', 1, post, 1)
            conn.execute(text('UPDATE hallway_posts SET source = :s WHERE id = :i'), {'s': source, 'i': row})


def test_a_clean_migrated_copy_gives_0(migrated, run):
    add_posts(migrated, 'LEGACY', 'GROUND', 'FIRST')  # a LEGACY overlap does not block
    report = run('POST', code=0)
    assert {c: report['by_code'][c]['status'] for c in POST_CODES} == dict.fromkeys(POST_CODES, 'CORRECTO')
    assert report['by_code']['E-14']['data'] == {'problemas': []} and report['by_code']['L-01']['status'] == 'NO_EVALUADO'


def test_e12_a_real_overlap_with_records_that_are_not_legacy(migrated, run):
    add_posts(migrated, 'GENERATED', 'GROUND', 'FIRST')
    assert run('POST', code=2)['detected'] == {'E-12'}


def add_assignments(school, mode):
    """Migration 014: two assignments of one teacher on two corridor posts of one session (overlap
    08:00-08:50 in real time) in duty_assignments only, the old columns empty. Superuser, replica."""
    legacy = mode == 'LEGACY'
    with admin_engine().begin() as conn:
        conn.execute(text('SET LOCAL session_replication_role = replica'))
        year = conn.execute(text("INSERT INTO academic_years (code, name, starts_on, ends_on, status, activated_at) "
                                 "VALUES ('2026-2027', '2026-2027', '2026-09-01', '2027-08-31', 'ACTIVE', now()) RETURNING id")).scalar()
        opened = conn.execute(text('INSERT INTO operations (kind, actor_type) VALUES (:k, :a) RETURNING id'),
                              {'k': 'LEGACY_MIGRATION' if legacy else 'AUTO_ASSIGN', 'a': 'LEGACY' if legacy else 'SYSTEM'}).scalar()
        for post in ('GROUND', 'FIRST'):
            need = school.post(conn, MONDAY, 'Monday', 1, post)
            conn.execute(text('UPDATE hallway_posts SET source = :s, academic_year_id = :y WHERE id = :i'),
                         {'s': 'LEGACY' if legacy else 'GENERATED', 'y': year, 'i': need})
            known = 'NULL, NULL, NULL' if legacy else "'GUARD', 1, now()"
            conn.execute(text(f"INSERT INTO duty_assignments (academic_year_id, activity_type, hallway_post_id, session_date, timeslot_id, session_start, session_end, "
                              f"teacher_id, mode, availability_type, weight, assigned_at, opened_operation_id) "
                              f"VALUES (:y, 'HALLWAY', :n, :d, :s, '09:00', '09:50', :t, :m, {known}, :o)"),
                         {'y': year, 'n': need, 'd': MONDAY, 's': school.slots['Monday', 1], 't': school.t[1], 'm': mode, 'o': opened})


@pytest.mark.parametrize('mode, code, detected', [('AUTO', 2, {'E-12'}), ('LEGACY', 0, set())])
def test_e12_also_looks_at_the_real_intervals_of_duty_assignments(migrated, run, mode, code, detected):
    """Migration 014 (I5): E-12 also reports the occupying assignments overlapping in real time
    with a record that is not LEGACY; two LEGACY ones are history and do not block."""
    add_assignments(migrated, mode)
    report = run('POST', code=code)
    assert report['detected'] == detected
    if detected: assert report['by_code']['E-12']['count'] == 1


def test_e16_a_record_without_source(migrated, run):
    """Since 015 a CHECK refuses it: only a schema altered by hand can hold one."""
    try:
        with admin_engine().begin() as conn: conn.execute(text('ALTER TABLE hallway_posts DROP CONSTRAINT ck_hallway_posts_source_present'))
        add_posts(migrated, None, 'GROUND')
        report = run('POST', code=2)
    finally:
        with admin_engine().begin() as conn:
            conn.execute(text('SET LOCAL session_replication_role = replica'))
            conn.execute(text("UPDATE hallway_posts SET source = 'GENERATED' WHERE source IS NULL"))
            conn.execute(text('ALTER TABLE hallway_posts ADD CONSTRAINT ck_hallway_posts_source_present CHECK (source IS NOT NULL)'))
    assert report['detected'] == {'E-16'} and report['by_code']['E-16']['count'] == 1


def test_e03_objects_and_privileges_of_the_migrations_role(migrated, run):
    with admin_engine().begin() as conn: conn.execute(text('CREATE TABLE public.not_transferred (id integer)'))
    database_create(False)
    try:
        report = run('POST', code=2)
    finally:
        database_create(True)
        with admin_engine().begin() as conn: conn.execute(text('DROP TABLE public.not_transferred'))
    # the application cannot read it either: grants.sql is run after every new object
    assert report['detected'] == {'E-03', 'E-14'} and 'SELECT en not_transferred' in report['by_code']['E-14']['data']['problemas'][0]
    assert report['by_code']['E-03']['ids'] == ['relation not_transferred'] and report['by_code']['E-03']['count'] == 2
    assert report['database_fingerprint']['rows']['not_transferred'] == 'sin permiso de lectura'  # and it does not stop the report


def test_e14_the_application_role_with_too_many_privileges(migrated, run):
    with admin_engine().begin() as conn: conn.execute(text('GRANT TRUNCATE ON teachers TO sustituye_app'))
    try:
        report = run('POST', code=2)
    finally:
        with admin_engine().begin() as conn: conn.execute(text('REVOKE TRUNCATE ON teachers FROM sustituye_app'))
    assert report['detected'] == {'E-14'} and '[4]' in report['by_code']['E-14']['data']['problemas'][0]


def test_e14_needs_the_credentials_of_the_application(migrated, run):
    check = run('POST', code=4, app_url=migrator_url())['by_code']['E-14']
    assert check['status'] == 'ERROR' and 'sustituye_app' in check['data']['motivo']


def test_post_before_upgrading_still_answers_e02_and_e03(school, run):
    report = run('POST', code=2)
    assert 'E-01' in report['detected'] and report['by_code']['E-03']['status'] == report['by_code']['E-02']['status'] == 'CORRECTO'
    assert report['by_code']['E-12']['status'] == report['by_code']['E-16']['status'] == 'NO_EVALUABLE'


# ------------------------------------------------------------------ PROD: only its logic
def test_e13_and_w01_logic(clean_db):
    by_code = {c.code: c for c in preflight.CHECKS}
    other = create_engine(migrator_url(), poolclass=NullPool, hide_parameters=True)
    with other.connect() as operator, read_only_transaction(migrator_url()) as conn:
        mine = f'pid {operator.execute(text("SELECT pg_backend_pid()")).scalar()} (sustituye_migrator)'
        ctx = preflight.Context(phase='PROD', connection=conn)
        assert mine in by_code['E-13'].run(ctx).ids
        ctx.operator_pids = (int(mine.split()[1]),)
        assert mine not in by_code['E-13'].run(ctx).ids
        for zone, found in (('Europe/Madrid', True), ('UTC', False)):
            conn.execute(text(f"SET LOCAL TimeZone = '{zone}'"))
            assert by_code['W-01'].run(ctx).found is found


# ------------------------------------------------------------------ read-only
def test_the_transaction_is_repeatable_read_and_refuses_to_write(school):
    with read_only_transaction(migrator_url()) as conn:
        assert tuple(conn.execute(text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")).one()) == ('repeatable read', 'on')
        for statement in ('DELETE FROM teachers', 'CREATE TABLE forbidden (id integer)', "SELECT setval('teachers_id_seq', 1)"):
            with pytest.raises(SQLAlchemyError) as error, conn.begin_nested(): conn.execute(text(statement))
            assert error.value.orig.sqlstate == '25006'


def test_without_a_read_only_transaction_it_stops_with_4_and_writes_no_report(school, run, monkeypatch):
    monkeypatch.setattr(diagnose_seed_traces, '_set_read_only', lambda connection: None)
    assert 'READ ONLY' in run('PRE', *EMPTY, code=4)['error']


def test_the_copy_is_identical_after_running_it(school, pg_engine, run):
    def contents():
        with pg_engine.connect() as conn:
            return [conn.execute(text(f'SELECT * FROM {t} ORDER BY 1, 2')).all() for t in ('teachers', 'timeslots', 'absences', 'hallway_duties', 'assignment_statistics')]
    before = contents()
    run('PRE', *EMPTY, code=0); run('POST', code=2)
    assert contents() == before and current_revision() == '008_utc_timestamps'

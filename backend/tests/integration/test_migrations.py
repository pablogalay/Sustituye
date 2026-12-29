"""Alembic migrations run on a real PostgreSQL and match the ORM models."""
import importlib.util
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from app.core.startup_checks import EXPECTED_ALEMBIC_REVISION
from app.database import Base
from app import models  # noqa: F401  (registers the tables on Base.metadata)
from .conftest import BACKEND_DIR, admin_engine, reset_schema, run_alembic
from .history_helpers import absence, assign, change_absence, close, operation, post
from .test_history_backfill import FUTURE, build_school, snapshot


def test_upgrade_from_empty_reaches_head_and_matches_the_models(pg_engine):
    reset_schema(pg_engine)
    run_alembic('upgrade', 'head')
    with pg_engine.connect() as connection:
        assert connection.execute(text('SELECT version_num FROM alembic_version')).scalar() == EXPECTED_ALEMBIC_REVISION
        diff = compare_metadata(MigrationContext.configure(connection, opts={'compare_type': True}), Base.metadata)
    # Only differences that do not affect behaviour are tolerated (constraint names and
    # indexes declared in migrations but not on the models). Column types must match.
    assert not [d for d in diff if isinstance(d, tuple) and d[0] in ('add_column', 'remove_column', 'add_table', 'remove_table')], diff
    assert not [d for d in diff if isinstance(d, list) and d and d[0][0] == 'modify_type'], diff


def test_utc_migration_keeps_existing_instants_and_is_reversible(pg_engine):
    reset_schema(pg_engine)
    run_alembic('upgrade', '007_email_logs')
    with pg_engine.begin() as connection:
        connection.execute(text("INSERT INTO teachers (first_name,last_name,email,active) VALUES ('A','B','m@x.test',true)"))
        connection.execute(text("INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Monday',1,'08:25','09:20')"))
        connection.execute(text("INSERT INTO class_groups (name) VALUES ('G')"))
        connection.execute(text("INSERT INTO classrooms (name) VALUES ('R')"))
        connection.execute(text("INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,created_at) "
                                "SELECT '2026-03-29',(SELECT max(id) FROM timeslots),(SELECT max(id) FROM teachers),(SELECT max(id) FROM class_groups),"
                                "(SELECT max(id) FROM classrooms),'x','2026-03-29 00:30:00'"))
        connection.execute(text("INSERT INTO email_logs (recipient_email,subject,status,sent_at) VALUES ('a@b','s','SUCCESS','2026-10-25 01:30:00')"))

    run_alembic('upgrade', 'head')
    with pg_engine.connect() as connection:
        connection.execute(text("SET TIME ZONE 'Europe/Madrid'"))  # results must not depend on the session zone
        # Compared in UTC: 01:30 UTC on 25 Oct is the repeated (ambiguous) 02:30 in Madrid, and
        # Python never treats an ambiguous local time as equal to an instant in another zone.
        assert connection.execute(text('SELECT created_at FROM absences')).scalar().astimezone(timezone.utc) == datetime(2026, 3, 29, 0, 30, tzinfo=timezone.utc)
        assert connection.execute(text('SELECT sent_at FROM email_logs')).scalar().astimezone(timezone.utc) == datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc)
        assert connection.execute(text('SELECT count(*) FROM absences')).scalar() == 1
    columns = {c['name']: c['type'] for c in inspect(pg_engine).get_columns('absences')}
    assert columns['created_at'].timezone is True

    run_alembic('downgrade', '007_email_logs')
    with pg_engine.connect() as connection:
        assert connection.execute(text('SELECT created_at FROM absences')).scalar() == datetime(2026, 3, 29, 0, 30)
    run_alembic('upgrade', 'head')
    with pg_engine.connect() as connection:
        assert connection.execute(text('SELECT created_at FROM absences')).scalar() == datetime(2026, 3, 29, 0, 30, tzinfo=timezone.utc)


# ------------------------------------------------------------------ 013_guard_hardening

IN_PUBLIC = "= (SELECT oid FROM pg_namespace WHERE nspname = 'public')"
NOT_IN_EXTENSION = "NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.classid = '{c}'::regclass AND e.objid = {o} AND e.deptype = 'e')"


@pytest.fixture()
def disposable_schema(pg_engine):
    """These tests stop at fixed revisions, without grants: the schema is rebuilt at the end."""
    yield pg_engine
    reset_schema(pg_engine)
    run_alembic('upgrade', 'head')


def definitions(connection):
    """Every function (text, settings, owner and privileges), constraint, trigger and column
    of schema public, as PostgreSQL stores them. Extensions left out."""
    rows = lambda sql: {tuple(r)[0]: tuple(r)[1:] for r in connection.execute(text(sql))}
    return {
        'functions': rows("SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid), p.proconfig::text, pg_get_userbyid(p.proowner), p.proacl::text "
                          f"FROM pg_proc p WHERE p.pronamespace {IN_PUBLIC} AND p.prokind = 'f' AND " + NOT_IN_EXTENSION.format(c='pg_proc', o='p.oid')),
        'constraints': rows("SELECT conrelid::regclass::text || '.' || conname, pg_get_constraintdef(oid), convalidated "
                            f"FROM pg_constraint WHERE connamespace {IN_PUBLIC} AND contype <> 't'"),
        'triggers': rows("SELECT t.tgrelid::regclass::text || '.' || t.tgname, pg_get_triggerdef(t.oid), t.tgenabled::text FROM pg_trigger t "
                         f"JOIN pg_class c ON c.oid = t.tgrelid WHERE c.relnamespace {IN_PUBLIC} AND NOT t.tgisinternal"),
        'columns': rows("SELECT table_name || '.' || column_name, data_type, character_maximum_length, is_nullable, column_default "
                        "FROM information_schema.columns WHERE table_schema = 'public'"),
    }


def state(engine):
    with engine.connect() as connection:
        history = {t: connection.execute(text(f'SELECT * FROM {t} ORDER BY id')).all()
                   for t in ('timeslots', 'academic_years', 'operations', 'duty_assignments', 'load_adjustments')}
        return (connection.execute(text('SELECT version_num FROM alembic_version')).scalar(), definitions(connection),
                (snapshot(connection), history))


def database_at_012(engine):
    """Real data of the old schema, migrated with its history to 012."""
    reset_schema(engine)
    run_alembic('upgrade', '008_utc_timestamps')
    with engine.begin() as connection: build_school(connection)
    run_alembic('upgrade', '012_idempotency_keys')


def test_013_is_reversible_and_its_downgrade_restores_012_exactly(disposable_schema):
    database_at_012(disposable_schema)
    version, at_012, data = state(disposable_schema)
    assert version == '012_idempotency_keys'
    assert data[1]['duty_assignments'] and data[1]['load_adjustments']  # there is history to preserve

    run_alembic('upgrade', '013_guard_hardening')
    version, at_013, after = state(disposable_schema)
    assert version == '013_guard_hardening' and after == data
    added = {kind: set(at_013[kind]) - set(at_012[kind]) for kind in at_012}
    assert added == {'functions': {'timeslots_lock_references()', 'timeslots_protect_referenced()'},
                     'constraints': {'timeslots.ck_timeslots_weekday'},
                     'triggers': {'timeslots.trg_timeslots_lock_references', 'timeslots.trg_timeslots_protect_referenced'}, 'columns': set()}
    assert all(set(at_012[kind]) <= set(at_013[kind]) for kind in at_012)
    for kind in ('constraints', 'triggers', 'columns'):  # what existed is untouched
        assert {k: v for k, v in at_013[kind].items() if k in at_012[kind]} == at_012[kind]

    run_alembic('downgrade', '012_idempotency_keys')
    version, back, after = state(disposable_schema)
    assert version == '012_idempotency_keys' and after == data
    for kind in at_012: assert back[kind] == at_012[kind], kind

    run_alembic('upgrade', '013_guard_hardening')
    version, again, after = state(disposable_schema)
    assert version == '013_guard_hardening' and after == data
    for kind in at_013: assert again[kind] == at_013[kind], kind


def test_013_changes_the_text_of_two_functions_only(disposable_schema):
    """The others only gain the search_path setting: same source text as in 012."""
    source = f"SELECT p.oid::regprocedure::text, p.prosrc FROM pg_proc p WHERE p.pronamespace {IN_PUBLIC} AND " + NOT_IN_EXTENSION.format(c='pg_proc', o='p.oid')
    database_at_012(disposable_schema)
    with disposable_schema.connect() as connection: before = dict(tuple(r) for r in connection.execute(text(source)))
    run_alembic('upgrade', '013_guard_hardening')
    with disposable_schema.connect() as connection: after = dict(tuple(r) for r in connection.execute(text(source)))
    assert {name for name in before if before[name] != after[name]} == {'history_guard_assignment()', 'temporal_lock_date(date)'}


@pytest.mark.parametrize('weekday', ['monday', 'Lunes', 'Saturday', ''])
def test_013_aborts_with_a_clear_message_when_a_weekday_is_not_valid(disposable_schema, weekday):
    database_at_012(disposable_schema)
    with disposable_schema.begin() as connection:
        bad = connection.execute(text("INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES (:w,1,'08:25','09:20') RETURNING id"), {'w': weekday}).scalar()
    before = state(disposable_schema)
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_alembic('upgrade', '013_guard_hardening')
    assert '013_guard_hardening refused' in error.value.stderr and f'id {bad} = {weekday!r}' in error.value.stderr, error.value.stderr
    assert state(disposable_schema) == before  # still at 012, with the same data and definitions


# ------------------------------------------------------------------ 014_assignment_intervals

NEW_COLUMNS = ('session_start', 'session_end')
# What 014 adds and the functions whose text it replaces (the rest of 013 stays as it was).
ADDED_BY_014 = {
    'functions': {'duty_assignment_session_times()', 'duty_assignment_real_time_check()',
                  'temporal_assignment_conflicts(integer,date,time without time zone,time without time zone,integer,boolean)'},
    'constraints': {'duty_assignments.ex_duty_assignments_real_time'},
    'triggers': {'duty_assignments.trg_duty_assignments_session_times', 'duty_assignments.trg_duty_assignments_real_time'},
    'columns': {'duty_assignments.session_start', 'duty_assignments.session_end'},
}
REPLACED_BY_014 = {'history_guard_assignment()', 'temporal_check_absence()'}


def state_without_014_columns(engine):
    """state() with duty_assignments read without the columns 014 adds (they are compared
    on their own), so the data of 013 and of 014 can be compared."""
    with engine.connect() as connection:
        columns = [c for c in connection.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
                                                      "AND table_name = 'duty_assignments' ORDER BY ordinal_position")).scalars() if c not in NEW_COLUMNS]
        history = {t: connection.execute(text(f'SELECT * FROM {t} ORDER BY id')).all()
                   for t in ('timeslots', 'academic_years', 'operations', 'load_adjustments')}
        history['duty_assignments'] = connection.execute(text(f"SELECT {', '.join(columns)} FROM duty_assignments ORDER BY id")).all()
        return (connection.execute(text('SELECT version_num FROM alembic_version')).scalar(), definitions(connection),
                (snapshot(connection), history))


def database_at_013(engine):
    database_at_012(engine)
    run_alembic('upgrade', '013_guard_hardening')


def test_014_is_reversible_and_its_downgrade_restores_013_exactly(disposable_schema):
    database_at_013(disposable_schema)
    version, at_013, data = state_without_014_columns(disposable_schema)
    assert version == '013_guard_hardening'
    legacy = [row for row in data[1]['duty_assignments'] if row.mode == 'LEGACY']
    assert legacy and len(legacy) == len(data[1]['duty_assignments'])  # LEGACY history from the backfill

    run_alembic('upgrade', '014_assignment_intervals')
    version, at_014, after = state_without_014_columns(disposable_schema)
    assert version == '014_assignment_intervals' and after == data
    with disposable_schema.connect() as connection:  # every row filled with its session's times, without disabling triggers
        assert connection.execute(text('SELECT count(*) FROM duty_assignments d JOIN timeslots t ON t.id = d.timeslot_id '
                                       'WHERE (d.session_start, d.session_end) IS DISTINCT FROM (t.start_time, t.end_time)')).scalar() == 0
        assert connection.execute(text("SELECT tgenabled FROM pg_trigger WHERE tgname = 'trg_duty_assignments_guard'")).scalar() == 'O'
    source = (BACKEND_DIR / 'alembic' / 'versions' / '014_assignment_intervals.py').read_text(encoding='utf-8')
    assert 'DISABLE TRIGGER' not in source and 'session_replication_role' not in source
    added = {kind: set(at_014[kind]) - set(at_013[kind]) for kind in at_013}
    assert added == ADDED_BY_014
    assert all(set(at_013[kind]) <= set(at_014[kind]) for kind in at_013)
    for kind in ('constraints', 'triggers', 'columns'):  # what existed is untouched (ex_duty_assignments_teacher_session included)
        assert {k: v for k, v in at_014[kind].items() if k in at_013[kind]} == at_013[kind], kind
    assert {name for name in at_013['functions'] if at_014['functions'][name] != at_013['functions'][name]} == REPLACED_BY_014
    for name in REPLACED_BY_014:  # replaced, still pinned (AUD-07)
        assert at_014['functions'][name][1] == at_013['functions'][name][1] == '{"search_path=pg_catalog, public"}'

    run_alembic('downgrade', '013_guard_hardening')
    version, back, after = state_without_014_columns(disposable_schema)
    assert version == '013_guard_hardening' and after == data
    for kind in at_013: assert back[kind] == at_013[kind], kind  # pg_get_functiondef, settings, owner and ACL included

    run_alembic('upgrade', '014_assignment_intervals')
    version, again, after = state_without_014_columns(disposable_schema)
    assert version == '014_assignment_intervals' and after == data
    for kind in at_014: assert again[kind] == at_014[kind], kind


def overlapping_assignments_at_013(engine, mode):
    """Two assignments of one teacher on one date, in DIFFERENT sessions that overlap in real
    time (09:00-09:20), written as the history backfill writes them: without triggers, by the
    bootstrap superuser (the shape of the 5 double activities of copia.json)."""
    with engine.begin() as connection:
        monday = connection.execute(text("SELECT id FROM timeslots WHERE weekday = 'Monday' ORDER BY start_time LIMIT 1")).scalar()
        tuesday = connection.execute(text("INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Tuesday',1,'09:00','09:55') RETURNING id")).scalar()
        teachers = connection.execute(text('SELECT id FROM teachers ORDER BY id')).scalars().all()
        year_id = connection.execute(text("SELECT id FROM academic_years WHERE status = 'ACTIVE'")).scalar()
        opened = connection.execute(text("SELECT id FROM operations WHERE kind = 'LEGACY_MIGRATION'")).scalar() if mode == 'LEGACY' else \
            connection.execute(text("INSERT INTO operations (kind, actor_type) VALUES ('AUTO_ASSIGN', 'SYSTEM') RETURNING id")).scalar()
    day = '2026-10-06'  # a Tuesday of the active year
    with admin_engine().begin() as connection:
        connection.execute(text('SET LOCAL session_replication_role = replica'))
        for slot, absent in ((monday, teachers[0]), (tuesday, teachers[1])):
            need = connection.execute(text("INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,academic_year_id,status,source) "
                                           "VALUES (:d,:s,:a,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x',:y,'ACTIVE','LEGACY') RETURNING id"),
                                      {'d': day, 's': slot, 'a': absent, 'y': year_id}).scalar()
            known = "'GUARD', 1, now()" if mode != 'LEGACY' else 'NULL, NULL, NULL'
            connection.execute(text(f"INSERT INTO duty_assignments (academic_year_id,activity_type,absence_id,session_date,timeslot_id,teacher_id,mode,"
                                    f"availability_type,weight,assigned_at,opened_operation_id) VALUES (:y,'SUBSTITUTION',:n,:d,:s,:t,:m,{known},:o)"),
                               {'y': year_id, 'n': need, 'd': day, 's': slot, 't': teachers[5], 'm': mode, 'o': opened})


def test_014_creates_the_real_time_exclusion_over_overlapping_legacy_rows(disposable_schema):
    database_at_013(disposable_schema)
    overlapping_assignments_at_013(disposable_schema, 'LEGACY')
    before = state_without_014_columns(disposable_schema)[2]
    run_alembic('upgrade', '014_assignment_intervals')
    version, at_014, after = state_without_014_columns(disposable_schema)
    assert version == '014_assignment_intervals' and after == before
    assert 'duty_assignments.ex_duty_assignments_real_time' in at_014['constraints']


def test_014_aborts_on_overlapping_rows_that_are_not_legacy(disposable_schema):
    database_at_013(disposable_schema)
    overlapping_assignments_at_013(disposable_schema, 'AUTO')
    before = state_without_014_columns(disposable_schema)
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_alembic('upgrade', '014_assignment_intervals')
    assert 'ex_duty_assignments_real_time' in error.value.stderr, error.value.stderr
    assert state_without_014_columns(disposable_schema) == before  # still at 013, nothing applied


# ------------------------------------------------------------------ 015_projection_and_ledgers

ADDED_BY_015 = {
    'functions': {'operation_transaction()', 'need_reject_reactivation()', 'need_cancelled_check()', 'load_adjustment_operation()',
                  'project_assignment()', 'need_reject_projected_write()', 'need_recorded_check()'},
    'constraints': {'absences.fk_absences_replaces', 'absences.uq_absences_replaces', 'absences.ck_absences_not_self_replacing',
                    'absences.ck_absences_source_present', 'hallway_posts.ck_hallway_posts_source_present'},
    'triggers': {'operations.trg_operations_transaction', 'absences.trg_absences_replaces_once', 'absences.trg_absences_no_reactivation',
                 'hallway_posts.trg_hallway_posts_no_reactivation', 'absences.trg_absences_cancelled', 'hallway_posts.trg_hallway_posts_cancelled',
                 'duty_assignments.trg_duty_assignments_need_active', 'duty_assignments.trg_duty_assignments_project', 'load_adjustments.trg_load_adjustments_operation',
                 'absences.trg_absences_projected', 'hallway_posts.trg_hallway_posts_projected', 'absences.trg_absences_created',
                 'hallway_posts.trg_hallway_posts_created', 'absences.trg_absences_recorded', 'hallway_posts.trg_hallway_posts_recorded'},
    'columns': {'operations.txid', 'absences.replaces_absence_id', 'v_teacher_load.teacher_id', 'v_teacher_load.activity_type',
                'v_teacher_load.timeslot_id', 'v_teacher_load.load'},
}
COLUMNS_OF_014 = {'operations': ('id', 'kind', 'actor_type', 'actor_teacher_id', 'actor_label', 'reason', 'occurred_at', 'request_id')}


def state_at_014_columns(engine):
    """state() with ``operations`` read by the columns it had in 014 (015 adds txid)."""
    version, objects, (school, history) = state(engine)
    with engine.connect() as connection:
        for table, columns in COLUMNS_OF_014.items():
            history[table] = connection.execute(text(f"SELECT {', '.join(columns)} FROM {table} ORDER BY id")).all()
    return version, objects, (school, history)


def database_at_014(engine):
    database_at_013(engine)
    run_alembic('upgrade', '014_assignment_intervals')


def test_015_is_reversible_and_its_downgrade_restores_014_exactly(disposable_schema):
    database_at_014(disposable_schema)
    version, at_014, data = state_at_014_columns(disposable_schema)
    assert version == '014_assignment_intervals'
    assert [row.mode for row in data[1]['duty_assignments']].count('LEGACY') == len(data[1]['duty_assignments']) > 0

    run_alembic('upgrade', '015_projection_and_ledgers')
    version, at_015, after = state_at_014_columns(disposable_schema)
    assert version == '015_projection_and_ledgers' and after == data
    added = {kind: set(at_015[kind]) - set(at_014[kind]) for kind in at_014}
    assert added == ADDED_BY_015
    for kind in at_014:  # 015 only adds: nothing that existed changes
        assert {k: v for k, v in at_015[kind].items() if k in at_014[kind]} == at_014[kind], kind
    source = (BACKEND_DIR / 'alembic' / 'versions' / '015_projection_and_ledgers.py').read_text(encoding='utf-8')
    assert 'DISABLE TRIGGER' not in source and 'session_replication_role' not in source

    run_alembic('downgrade', '014_assignment_intervals')
    version, back, after = state_at_014_columns(disposable_schema)
    assert version == '014_assignment_intervals' and after == data
    for kind in at_014: assert back[kind] == at_014[kind], kind

    run_alembic('upgrade', '015_projection_and_ledgers')
    version, again, after = state_at_014_columns(disposable_schema)
    assert version == '015_projection_and_ledgers' and after == data
    for kind in at_015: assert again[kind] == at_015[kind], kind


def migration_015():
    spec = importlib.util.spec_from_file_location('migration_015', BACKEND_DIR / 'alembic' / 'versions' / '015_projection_and_ledgers.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def test_015_downgrade_is_refused_once_something_was_written(disposable_schema):
    """Design 9.4 (DT-14): with any operation other than LEGACY_MIGRATION, nothing changes."""
    database_at_014(disposable_schema)
    at_014 = state(disposable_schema)[1]
    run_alembic('upgrade', '015_projection_and_ledgers')
    with disposable_schema.begin() as connection:
        connection.execute(text("INSERT INTO operations (kind, actor_type) VALUES ('AUTO_ASSIGN', 'SYSTEM')"))
    before = state(disposable_schema)
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_alembic('downgrade', '014_assignment_intervals')
    assert 'Refusing to downgrade 015_projection_and_ledgers: 1 operation(s)' in error.value.stderr, error.value.stderr
    assert state(disposable_schema) == before

    # The statements themselves work with data of 1C.2 (a covered absence, a cancelled one and a
    # corridor post): only the refusal stops them, and the old columns keep what was projected.
    # Rolled back.
    old = 'SELECT a.id, a.status, a.substitute_teacher_id FROM absences a ORDER BY id'
    with disposable_schema.connect() as connection:
        day, slot = FUTURE + timedelta(days=7), connection.execute(text("SELECT min(id) FROM timeslots WHERE weekday = 'Monday'")).scalar()
        teachers = connection.execute(text('SELECT id FROM teachers ORDER BY id')).scalars().all()
        covered, cancelled = absence(connection, day, slot, teachers[0]), absence(connection, day, slot, teachers[1])
        assign(connection, operation(connection), teachers[2], absence_id=covered)
        held = assign(connection, operation(connection), teachers[3], absence_id=cancelled)
        corridor = post(connection, day, slot); assign(connection, operation(connection), teachers[4], post_id=corridor)
        close(connection, held, 'CANCELLED', operation(connection, 'ABSENCE_CANCEL', 'ADMIN'), end_reason='NEED_CANCELLED')
        change_absence(connection, cancelled, 'CANCEL')
        written = connection.execute(text(old)).all()
        assert (covered, 'ACTIVE', teachers[2]) in written and (cancelled, 'CANCELLED', None) in written
        with Operations.context(MigrationContext.configure(connection)): migration_015().apply_downgrade()
        assert definitions(connection) == at_014
        assert connection.execute(text(old)).all() == written
        assert connection.execute(text('SELECT teacher_id FROM hallway_posts WHERE id = :i'), {'i': corridor}).scalar() == teachers[4]
        connection.rollback()
    assert state(disposable_schema) == before


# ------------------------------------------------------------------ 016_scheduler_runs

ADDED_BY_016 = {
    'functions': {'need_cancelled_by()'},
    'constraints': {'scheduler_runs.scheduler_runs_pkey', 'scheduler_runs.fk_scheduler_runs_operation', 'scheduler_runs.ck_scheduler_runs_job',
                    'scheduler_runs.ck_scheduler_runs_trigger', 'scheduler_runs.ck_scheduler_runs_status', 'scheduler_runs.ck_scheduler_runs_finished'},
    'triggers': {'absences.trg_absences_cancelled_by'},
    'columns': {f'scheduler_runs.{c}' for c in ('id', 'job', 'run_date', 'trigger', 'status', 'started_at', 'finished_at', 'operation_id', 'detail')},
}


def migration_016():
    spec = importlib.util.spec_from_file_location('migration_016', BACKEND_DIR / 'alembic' / 'versions' / '016_scheduler_runs.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def database_at_015(engine):
    database_at_014(engine)
    run_alembic('upgrade', '015_projection_and_ledgers')


def test_016_is_reversible_and_its_downgrade_restores_015_exactly(disposable_schema):
    database_at_015(disposable_schema)
    version, at_015, data = state(disposable_schema)
    assert version == '015_projection_and_ledgers'
    run_alembic('upgrade', '016_scheduler_runs')
    version, at_016, after = state(disposable_schema)
    assert version == '016_scheduler_runs' and after == data
    assert {kind: set(at_016[kind]) - set(at_015[kind]) for kind in at_015} == ADDED_BY_016
    changed = {(kind, k) for kind in at_015 for k in at_015[kind] if at_016[kind].get(k) != at_015[kind][k]}
    assert changed == {('functions', 'history_guard_assignment()')}
    source = (BACKEND_DIR / 'alembic' / 'versions' / '016_scheduler_runs.py').read_text(encoding='utf-8')
    assert 'DISABLE TRIGGER' not in source and 'session_replication_role' not in source

    run_alembic('downgrade', '015_projection_and_ledgers')
    assert state(disposable_schema) == ('015_projection_and_ledgers', at_015, data)
    run_alembic('upgrade', '016_scheduler_runs')
    assert state(disposable_schema) == ('016_scheduler_runs', at_016, data)


@pytest.mark.parametrize('written, told', [
    ("INSERT INTO operations (kind, actor_type) VALUES ('SESSION_CLOSE', 'SCHEDULER')", '1 operation(s) written after the history migration and 0 execution(s)'),
    ("INSERT INTO scheduler_runs (job, run_date, trigger, status, finished_at) VALUES ('DAILY_GENERATION', '2099-09-07', 'CATCH_UP', 'SKIPPED', now())",
     '0 operation(s) written after the history migration and 1 execution(s)')])
def test_016_downgrade_is_refused_once_something_was_written(disposable_schema, written, told):
    """Design 9.4. The statements themselves work with that data: only the refusal stops them."""
    database_at_015(disposable_schema)
    at_015 = state(disposable_schema)[1]
    run_alembic('upgrade', '016_scheduler_runs')
    with disposable_schema.begin() as connection: connection.execute(text(written))
    before = state(disposable_schema)
    with pytest.raises(subprocess.CalledProcessError) as error: run_alembic('downgrade', '015_projection_and_ledgers')
    assert f'Refusing to downgrade 016_scheduler_runs: {told}' in error.value.stderr, error.value.stderr
    assert state(disposable_schema) == before
    with disposable_schema.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)): migration_016().apply_downgrade()
        assert definitions(connection) == at_015
        connection.rollback()
    assert state(disposable_schema) == before


def test_016_refuses_a_post_without_the_weight_of_its_assignment(disposable_schema):
    """H-06: 015 only compared the teacher."""
    database_at_014(disposable_schema)
    with disposable_schema.begin() as connection:
        wrong = connection.execute(text('UPDATE hallway_posts SET weight = weight + 1 WHERE id = (SELECT min(hallway_post_id) FROM duty_assignments '
                                        "WHERE status IN ('ASSIGNED','COMPLETED')) RETURNING id")).scalar_one()
    run_alembic('upgrade', '015_projection_and_ledgers')
    with pytest.raises(subprocess.CalledProcessError) as error: run_alembic('upgrade', 'head')
    assert f'016_scheduler_runs refused: 1 corridor post(s) without the weight of their live assignment (hallway_posts {wrong})' in error.value.stderr, error.value.stderr
    assert state(disposable_schema)[0] == '015_projection_and_ledgers'


# ------------------------------------------------------------------ 017_school_closures

ADDED_BY_017 = {
    'functions': {'school_closure_guard()'},
    'constraints': {f'school_closures.{c}' for c in ('school_closures_pkey', 'fk_school_closures_created', 'fk_school_closures_cancelled',
                                                     'ck_school_closures_weekday', 'ck_school_closures_reason')},
    'triggers': {f'school_closures.trg_school_closures_{t}' for t in ('guard', 'no_delete', 'no_truncate')},
    'columns': {f'school_closures.{c}' for c in ('id', 'date', 'reason', 'created_operation_id', 'cancelled_operation_id')},
}


def migration_017():
    spec = importlib.util.spec_from_file_location('migration_017', BACKEND_DIR / 'alembic' / 'versions' / '017_school_closures.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def database_at_016(engine):
    database_at_015(engine)
    run_alembic('upgrade', '016_scheduler_runs')


def test_017_is_reversible_and_its_downgrade_restores_016_exactly(disposable_schema):
    database_at_016(disposable_schema)
    version, at_016, data = state(disposable_schema)
    run_alembic('upgrade', '017_school_closures')
    version, at_017, after = state(disposable_schema)
    assert version == '017_school_closures' and after == data
    assert {kind: set(at_017[kind]) - set(at_016[kind]) for kind in at_016} == ADDED_BY_017
    assert {k: v for kind in at_016 for k, v in at_017[kind].items() if k in at_016[kind]} == {k: v for kind in at_016 for k, v in at_016[kind].items()}
    run_alembic('downgrade', '016_scheduler_runs')
    assert state(disposable_schema) == ('016_scheduler_runs', at_016, data)
    run_alembic('upgrade', '017_school_closures')
    assert state(disposable_schema) == ('017_school_closures', at_017, data)


def test_017_downgrade_is_refused_once_something_was_written(disposable_schema):
    database_at_016(disposable_schema)
    at_016 = state(disposable_schema)[1]
    run_alembic('upgrade', '017_school_closures')
    with disposable_schema.begin() as connection:
        connection.execute(text("WITH o AS (INSERT INTO operations (kind, actor_type) VALUES ('SCHOOL_CLOSURE_CREATE', 'ADMIN') RETURNING id) "
                                "INSERT INTO school_closures (date, reason, created_operation_id) SELECT '2099-09-07', 'Festivo', id FROM o"))
    before = state(disposable_schema)
    with pytest.raises(subprocess.CalledProcessError) as error: run_alembic('downgrade', '016_scheduler_runs')
    assert 'Refusing to downgrade 017_school_closures: 1 operation(s) written after the history migration and 1 day(s) without class' in error.value.stderr, error.value.stderr
    assert state(disposable_schema) == before
    with disposable_schema.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)): migration_017().apply_downgrade()
        assert definitions(connection) == at_016
        connection.rollback()

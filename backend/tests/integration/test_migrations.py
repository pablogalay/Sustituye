"""Alembic migrations run on a real PostgreSQL and match the ORM models."""
from datetime import datetime, timezone

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text

from app.core.startup_checks import EXPECTED_ALEMBIC_REVISION
from app.database import Base
from app import models  # noqa: F401  (registers the tables on Base.metadata)
from .conftest import reset_schema, run_alembic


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

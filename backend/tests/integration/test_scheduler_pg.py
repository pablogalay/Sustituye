"""Scheduled jobs (Phase 1C.5, design 1.9, 11 and 13.11) on a real PostgreSQL 16, as
sustituye_app. Synthetic data only."""
import pytest
from sqlalchemy import text

from .history_helpers import one
from .test_intervals_pg import refused

RUN = "INSERT INTO scheduler_runs (job, run_date, trigger, status, finished_at) VALUES (:j, '2099-09-07', :t, :s, :f) RETURNING id"


def record_run(conn, job='DAILY_GENERATION', trigger='SCHEDULED', status='SUCCEEDED', finished='2099-09-07T08:00:00Z'):
    return one(conn, RUN, j=job, t=trigger, s=status, f=finished)


# ------------------------------------------------------------------ 1.9: the table

def test_one_successful_generation_per_day_and_any_number_of_the_rest(clean_db, app_engine):
    with app_engine.begin() as conn:
        for status in ('SUCCEEDED', 'FAILED', 'FAILED', 'SKIPPED', 'SKIPPED'): record_run(conn, status=status)
        for job in ('SESSION_CLOSE', 'DAILY_FINALIZE', 'IDEMPOTENCY_CLEANUP'):
            for _ in range(2): record_run(conn, job)
    refused(app_engine, record_run, '23505', 'uq_scheduler_runs_success')


@pytest.mark.parametrize('values, constraint', [
    (dict(job='SOMETHING'), 'ck_scheduler_runs_job'), (dict(trigger='CRON'), 'ck_scheduler_runs_trigger'), (dict(status='DONE'), 'ck_scheduler_runs_status'),
    (dict(status='RUNNING'), 'ck_scheduler_runs_finished'), (dict(status='FAILED', finished=None), 'ck_scheduler_runs_finished')])
def test_the_values_of_a_run_are_checked(clean_db, app_engine, values, constraint):
    refused(app_engine, lambda c: record_run(c, **values), '23514', constraint)


def test_the_application_neither_deletes_nor_truncates_runs(clean_db, app_engine):
    with app_engine.begin() as conn: record_run(conn)
    for statement in ('DELETE FROM scheduler_runs', 'TRUNCATE scheduler_runs'):
        refused(app_engine, lambda c: c.execute(text(statement)), '42501')

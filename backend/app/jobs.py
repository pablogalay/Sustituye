"""Scheduled jobs (Phase 1C.5, design 1.9 and 11): ``python -m app.jobs <job>``.

The scheduler of the host runs them inside the API container, with the application role and the
actor SCHEDULER; no administrator credentials are involved (D-24). Every execution leaves a row
in ``scheduler_runs``: RUNNING, and then SUCCEEDED, FAILED or SKIPPED.

* One execution of each job at a time: a session-level advisory lock, taken before writing
  RUNNING. Whoever finds it taken records SKIPPED. A RUNNING row found with the lock free
  belongs to a process that died, and becomes FAILED.
* A failure undoes the whole transaction it happened in; running the job again is always safe.
* What is recorded and logged are codes, counts and internal ids, never personal data nor the
  text of a database error.

Exit code: 0 SUCCEEDED or SKIPPED, 1 FAILED (or it could not even start).
"""
import argparse
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from .core.clock import now_utc, today_local
from .models import DutyAssignment, HallwayDuty, SchedulerRun
from .services.closures import closure_of
from .services.commitments import ClosedAcademicYear, CommitmentError, CommitmentRequiresAdmin, complete_ended, days_to_complete, open_academic_year_id
from .services.hallway import WEEKDAYS, assign_hallway_duties, school_slots_for
from .services.locking import limit_waiting, lock_dates, lock_loads, lock_sessions
from .services.operations import Actor, Recorder
from .services.transactions import retried

log = logging.getLogger('sustituye.jobs')

SCHEDULER = Actor('SCHEDULER')
JOB_LOCK_BASE = 7_314_000_000_000  # design 4.2: 7_311 dates, 7_312 loads, 7_313 reserved for D-26
KEY_RETENTION_HOURS = 30 * 24  # D-10b; in hours, so it does not depend on the time zone of the session
MAX_IDS = 50


class Skip(Exception):
    """There is nothing to do; ``code`` says why."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Execution:
    """What a job is given, and where it leaves what it did."""
    sessions: sessionmaker
    run_id: int
    run_date: date
    detail: dict = field(default_factory=dict)
    operation_id: int | None = None
    finished: bool = False  # the job itself wrote SUCCEEDED, in the transaction of its work
    failed: bool = False  # part of the work failed and the rest is committed


def error_code(error: Exception) -> str:
    """What may be stored about an error: never its message."""
    if isinstance(error, CommitmentError): return error.code
    sqlstate = getattr(getattr(error, 'orig', None), 'sqlstate', None)
    return f'{type(error).__name__}:{sqlstate}' if sqlstate else type(error).__name__


# ------------------------------------------------------------------ the jobs
@retried
def _close_day(*, db: Session, day: date) -> tuple[int, int | None]:
    lock_dates(db, day)
    recorder = Recorder(db, 'SESSION_CLOSE', SCHEDULER)
    completed = complete_ended(db, recorder, day)
    db.commit()
    return completed, recorder.id if recorder.used else None


def _close(execution: Execution, only: date | None) -> None:
    """One transaction per date: a date that fails does not stop the others."""
    with execution.sessions() as db: days = days_to_complete(db, only)
    completed, operations, failures = 0, [], {}
    for day in days:
        try:
            with execution.sessions() as db: count, operation = _close_day(db=db, day=day)
        except Exception as error:
            failures[day.isoformat()] = error_code(error)
            log.error('The sessions of %s were not closed (%s)', day.isoformat(), failures[day.isoformat()])
            continue
        completed += count
        if operation is not None: operations.append(operation)
    execution.detail.update(completed=completed, operations=operations[:MAX_IDS])
    if len(operations) == 1: execution.operation_id = operations[0]
    if failures: execution.failed = True; execution.detail.update(code='dates_failed', failed_dates=failures)


@retried
def _generate(*, db: Session, execution: Execution) -> None:
    """The corridors of one day, as POST /hallway-duties/generate leaves them. SUCCEEDED is
    written in this same transaction: the day is generated if and only if it says so.

    A session where only an administrator can free a teacher keeps its posts as they are and is
    reported; the others are staffed all the same."""
    day = execution.run_date
    slots = school_slots_for(db, day)
    sessions = [(day, slot.id) for slot in slots]
    lock_sessions(db, *sessions); lock_loads(db, sessions)
    if closure_of(db, day) is not None: raise Skip('school_closed')
    try: open_academic_year_id(db, day)
    except ClosedAcademicYear as error: raise Skip(error.code)
    recorder, blocked = Recorder(db, 'DAILY_GENERATION', SCHEDULER), set()
    for _, timeslot_id in sessions:
        try: assign_hallway_duties(db, recorder, day, timeslot_id)
        except CommitmentRequiresAdmin as error: blocked.update(error.ids['assignment_ids'])
    db.flush()
    def count(*conditions): return db.scalar(select(func.count()).where(*conditions))
    operation = recorder.id if recorder.used else None
    detail = {**execution.detail,
              'posts_created': count(HallwayDuty.generated_operation_id == operation) if operation else 0,
              'assigned': count(DutyAssignment.opened_operation_id == operation) if operation else 0,
              'uncovered': count(HallwayDuty.date == day, HallwayDuty.status == 'ACTIVE', HallwayDuty.teacher_id.is_(None))}
    if blocked: detail['blocked_assignments'] = sorted(blocked)[:MAX_IDS]
    _finish(db, execution.run_id, 'SUCCEEDED', detail, operation)
    db.commit()
    execution.detail, execution.operation_id, execution.finished = detail, operation, True


def daily_generation(execution: Execution) -> None:
    """After the sync of the morning, whether it worked or not (D-20a), and again as CATCH_UP.
    It does not try again to cover the absences of the day (D-21a). Nothing is generated on a day
    without class (017)."""
    day = execution.run_date
    if day < today_local(): raise Skip('past_date')
    if day.weekday() >= len(WEEKDAYS): raise Skip('weekend')
    with execution.sessions() as db:
        if closure_of(db, day) is not None: raise Skip('school_closed')
        if db.scalar(select(SchedulerRun.id).where(SchedulerRun.job == 'DAILY_GENERATION', SchedulerRun.run_date == day, SchedulerRun.status == 'SUCCEEDED')):
            raise Skip('already_done')
        if not school_slots_for(db, day): raise Skip('no_sessions_configured')
        _generate(db=db, execution=execution)
    if execution.detail.get('blocked_assignments'): log.warning('DAILY_GENERATION: some posts wait for an administrator (see the detail of execution %d)', execution.run_id)
    if execution.detail.get('sync_status') == 'FAILED': log.warning('DAILY_GENERATION: generated without the absences of the sync, which failed (D-20)')


def session_close(execution: Execution) -> None:
    """The sessions of today that have already ended."""
    _close(execution, execution.run_date)


def daily_finalize(execution: Execution) -> None:
    """The ended sessions of any date: what no other execution closed."""
    _close(execution, None)


def idempotency_cleanup(execution: Execution) -> None:
    """A key is written and completed in the transaction of its request, so none visible here is
    in use; one deleted while its request is being repeated is claimed again (core/idempotency)."""
    with execution.sessions() as db:
        limit_waiting(db)
        deleted = db.execute(text('DELETE FROM idempotency_keys WHERE created_at < now() - make_interval(hours => :hours)'), {'hours': KEY_RETENTION_HOURS})
        execution.detail['deleted'] = deleted.rowcount
        db.commit()


JOBS: dict[str, Callable[[Execution], None]] = {  # the position gives each one its lock: add new ones at the end
    'DAILY_GENERATION': daily_generation,
    'SESSION_CLOSE': session_close,
    'DAILY_FINALIZE': daily_finalize,
    'IDEMPOTENCY_CLEANUP': idempotency_cleanup,
}


# ------------------------------------------------------------------ one execution
def _open_run(sessions: sessionmaker, job: str, trigger: str, run_date: date, **values) -> int:
    with sessions() as db:
        run = SchedulerRun(job=job, run_date=run_date, trigger=trigger, started_at=now_utc(), **values)
        db.add(run); db.commit()
        return run.id


def _finish(db: Session, run_id: int, status: str, detail: dict, operation_id: int | None = None) -> None:
    db.execute(update(SchedulerRun).where(SchedulerRun.id == run_id).values(status=status, finished_at=now_utc(), detail=detail, operation_id=operation_id))


def _execute(sessions: sessionmaker, job: str, trigger: str, run_date: date, detail: dict) -> tuple[str, dict]:
    """With the lock of the job held."""
    with sessions() as db:
        db.execute(update(SchedulerRun).where(SchedulerRun.job == job, SchedulerRun.status == 'RUNNING')
                   .values(status='FAILED', finished_at=now_utc(), detail={'code': 'interrupted'}))
        db.commit()
    run_id = _open_run(sessions, job, trigger, run_date, status='RUNNING', detail=detail)
    execution = Execution(sessions, run_id, run_date, dict(detail))
    try:
        JOBS[job](execution)
        status = 'FAILED' if execution.failed else 'SUCCEEDED'
    except Skip as skip:
        status = 'SKIPPED'; execution.detail = {**detail, 'code': skip.code}
    except Exception as error:
        status, execution.operation_id = 'FAILED', None  # everything it wrote was undone
        execution.detail = {**detail, 'code': error_code(error)}
        if isinstance(error, CommitmentError) and error.ids: execution.detail.update(error.ids)
    if not (execution.finished and status == 'SUCCEEDED'):
        with sessions() as db: _finish(db, run_id, status, execution.detail, execution.operation_id); db.commit()
    return status, execution.detail


def run(engine: Engine, job: str, trigger: str = 'MANUAL', *, run_date: date | None = None, detail: dict | None = None) -> tuple[str, dict]:
    """One execution of ``job``: its status and its detail, as recorded."""
    run_date, detail = run_date or today_local(), dict(detail or {})
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    key = {'key': JOB_LOCK_BASE + list(JOBS).index(job)}
    # In autocommit: a transaction left open here for the whole job would hold back vacuum.
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as holder:
        if not holder.execute(text('SELECT pg_try_advisory_lock(:key)'), key).scalar():
            status, detail = 'SKIPPED', {**detail, 'code': 'already_running'}
            _open_run(sessions, job, trigger, run_date, status=status, finished_at=now_utc(), detail=detail)
        else:
            # The lock belongs to the connection, which goes back to the pool: released by hand.
            try: status, detail = _execute(sessions, job, trigger, run_date, detail)
            finally: holder.execute(text('SELECT pg_advisory_unlock(:key)'), key)
    log.log(logging.ERROR if status == 'FAILED' else logging.INFO, '%s %s (%s) %s', job, run_date.isoformat(), trigger, status + (f" {detail['code']}" if 'code' in detail else ''))
    return status, detail


# ------------------------------------------------------------------ command line
def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='python -m app.jobs', description='Runs one scheduled job of Sustituye once.')
    parser.add_argument('job', choices=[name.lower().replace('_', '-') for name in JOBS])
    parser.add_argument('--trigger', choices=['SCHEDULED', 'CATCH_UP', 'MANUAL'], default='MANUAL')
    parser.add_argument('--sync-status', choices=['OK', 'FAILED'], help='daily-generation: how the sync that ran before ended')
    parser.add_argument('--date', type=date.fromisoformat, help='daily-generation: another day, today or later (YYYY-MM-DD)')
    arguments = parser.parse_args(argv)
    if arguments.job != 'daily-generation' and (arguments.sync_status or arguments.date): parser.error('--sync-status and --date are only for daily-generation')
    return arguments


def main(argv: list[str] | None = None) -> int:
    arguments = _arguments(argv)
    from .core import startup_checks
    from .database import engine
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s', stream=sys.stderr)
    try:
        startup_checks.enforce(engine)  # the revision and the role of the API, before writing anything
        status, detail = run(engine, arguments.job.upper().replace('-', '_'), arguments.trigger, run_date=arguments.date,
                             detail={'sync_status': arguments.sync_status} if arguments.sync_status else None)
    except Exception as error:
        # An unreachable database, for instance: nothing could be recorded.
        print(f'FAILED {error if isinstance(error, startup_checks.StartupCheckError) else error_code(error)}', file=sys.stderr)
        return 1
    print(status, ' '.join(f'{key}={value}' for key, value in detail.items() if not isinstance(value, (dict, list))))
    return 1 if status == 'FAILED' else 0


if __name__ == '__main__':
    raise SystemExit(main())

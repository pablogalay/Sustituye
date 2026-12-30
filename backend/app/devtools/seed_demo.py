"""Demonstration data for development and test databases (design v3, 9.2; Phase 1C.0a).

Replaces the old ``app/seed.py``, which the container ran on EVERY start and which added
availability rows to databases holding real data. This module never runs implicitly and
writes ONLY when every barrier holds:

1. ``SUSTITUYE_ENV`` is ``development`` or ``test``;
2. the database name ends in ``_dev``, ``_demo`` or ``_test`` and is not ``substitutions``;
3. the database is EMPTY of teachers, timeslots, availability, absences and corridor posts
   (it never fills gaps in a database that already has data);
4. the operator passes ``--confirm-demo-data``.

If any barrier fails it exits with code 2 without writing anything. Everything happens in
one transaction. It only inserts: it never updates nor deletes a row.

Provenance: it records a ``DEMO_SEED`` operation (actor ``SYSTEM``) listing the ids it
created, plus one ``record_changes`` CREATE row per availability (the only seeded entity
type ``record_changes`` admits). That operation is the only positive evidence of demo
origin; a row without it is never classified as demo data.

Run it with the MIGRATIONS role of a development database (it inserts sessions, which the
application role cannot do, and locks the tables it checks)::

    SUSTITUYE_ENV=development DATABASE_URL=postgresql+psycopg://sustituye_migrator:...@localhost:5432/sustituye_dev \\
        python -m app.devtools.seed_demo --confirm-demo-data
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import time
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from ..models import Absence, Availability, ClassGroup, Classroom, HallwayPost, Operation, RecordChange, Teacher, TimeSlot

ALLOWED_ENVIRONMENTS = ('development', 'test')
ALLOWED_SUFFIXES = ('_dev', '_demo', '_test')
FORBIDDEN_NAMES = ('substitutions',)
CONFIRM_FLAG = '--confirm-demo-data'
MUST_BE_EMPTY = (('teachers', Teacher), ('timeslots', TimeSlot), ('availability', Availability),
                 ('absences', Absence), ('hallway_posts', HallwayPost))
EXIT_OK, EXIT_ERROR, EXIT_REFUSED = 0, 1, 2

PERIOD_TIMES = [(time(8, 25), time(9, 20)), (time(9, 20), time(10, 15)), (time(10, 15), time(11, 10)), (time(11, 40), time(12, 35)),
                (time(12, 35), time(13, 30)), (time(13, 30), time(14, 25)), (time(14, 40), time(15, 35))]
WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')
GROUP_NAMES = ('1A', '1B', '2A', '2B', '3ESO A', '3ESO B')
CLASSROOM_NAMES = ('A102', 'A103', 'B201', 'Lab 2', 'Gym')


class SeedRefused(Exception):
    """A barrier failed: nothing was written."""


def database_name(url) -> str:
    """Name the barrier compares: the PostgreSQL database, or the SQLite file stem."""
    url = make_url(url) if isinstance(url, str) else url
    if url.get_backend_name() == 'sqlite': return Path(url.database or '').stem
    return url.database or ''


def configuration_refusals(environment: str | None, url, confirmed: bool) -> list[str]:
    """Barriers 1, 2 and 4 (checked before connecting). Returns the reasons to refuse."""
    refusals = []
    environment = (environment or '').strip().lower()
    if environment not in ALLOWED_ENVIRONMENTS:
        refusals.append(f'SUSTITUYE_ENV debe ser {" o ".join(ALLOWED_ENVIRONMENTS)} (valor actual: {environment or "sin definir"}).')
    name = database_name(url)
    if name in FORBIDDEN_NAMES or not name.endswith(ALLOWED_SUFFIXES):
        refusals.append(f'La base «{name}» no es de desarrollo: su nombre debe terminar en {", ".join(ALLOWED_SUFFIXES)} '
                        f'y no puede ser {", ".join(FORBIDDEN_NAMES)}.')
    if not confirmed:
        refusals.append(f'Falta la confirmación explícita {CONFIRM_FLAG}.')
    return refusals


def non_empty_tables(db: Session) -> list[str]:
    """Barrier 3: the tables that already contain rows."""
    return [name for name, model in MUST_BE_EMPTY if db.scalar(select(func.count()).select_from(model)) > 0]


def populate(db: Session) -> dict:
    """Inserts the demonstration data and its provenance in the CURRENT transaction (no
    commit). Refuses a database that is not empty. Used by the CLI after the barriers and
    directly by the unit tests (which build a fresh in-memory schema)."""
    occupied = non_empty_tables(db)
    if occupied: raise SeedRefused(f'La base no está vacía ({", ".join(occupied)}): la semilla no completa ni modifica datos existentes.')
    teachers = [Teacher(first_name=f'Teacher{i}', last_name=f'Example{i:02}', email=f'teacher{i}@school.local') for i in range(1, 21)]
    groups = [ClassGroup(name=name) for name in GROUP_NAMES if not db.scalar(select(ClassGroup.id).where(ClassGroup.name == name))]
    classrooms = [Classroom(name=name) for name in CLASSROOM_NAMES if not db.scalar(select(Classroom.id).where(Classroom.name == name))]
    slots = [TimeSlot(weekday=day, period_number=period, start_time=start, end_time=end)
             for day in WEEKDAYS for period, (start, end) in enumerate(PERIOD_TIMES, start=1)]
    db.add_all(teachers + groups + classrooms + slots); db.flush()
    availability = [Availability(teacher_id=t.id, timeslot_id=s.id, duty_type='GUARD' if (t.id + s.id) % 5 else 'SUPPORT')
                    for t in teachers for s in slots if (t.id + s.id) % 4]
    db.add_all(availability); db.flush()
    created = {'teachers': [t.id for t in teachers], 'class_groups': [g.id for g in groups], 'classrooms': [c.id for c in classrooms],
               'timeslots': [s.id for s in slots], 'availability': [a.id for a in availability]}
    reason = ('Datos de demostración creados por app.devtools.seed_demo (no son datos reales). Ids creados: '
              + '; '.join(f'{name} {_ranges(ids)}' for name, ids in created.items()))
    operation = Operation(kind='DEMO_SEED', actor_type='SYSTEM', actor_label='app.devtools.seed_demo', reason=reason)
    db.add(operation); db.flush()
    db.add_all([RecordChange(operation_id=operation.id, entity_type='AVAILABILITY', entity_id=a.id, action='CREATE',
                             after={'teacher_id': a.teacher_id, 'timeslot_id': a.timeslot_id, 'duty_type': a.duty_type})
                for a in availability])
    db.flush()
    return {'operation_id': operation.id, **{name: len(ids) for name, ids in created.items()}}


def _ranges(ids: list[int]) -> str:
    """Compact id list: [1,2,3,7] -> '1-3,7' ('ninguno' when empty)."""
    if not ids: return 'ninguno'
    ids = sorted(ids); parts = []; start = prev = ids[0]
    for value in ids[1:] + [None]:
        if value is not None and value == prev + 1: prev = value; continue
        parts.append(f'{start}-{prev}' if prev != start else str(start))
        if value is not None: start = prev = value
    return ','.join(parts)


def run(argv: list[str] | None = None, *, environ=None) -> int:
    parser = argparse.ArgumentParser(prog='python -m app.devtools.seed_demo', description='Datos de demostración (solo desarrollo y pruebas).')
    parser.add_argument(CONFIRM_FLAG, dest='confirmed', action='store_true', help='Confirma que se quieren crear datos de demostración.')
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    from ..database import DATABASE_URL, SessionLocal  # imported late: DATABASE_URL is read at import time

    refusals = configuration_refusals(environ.get('SUSTITUYE_ENV'), DATABASE_URL, args.confirmed)
    if refusals:
        print('Semilla de demostración RECHAZADA; no se ha escrito nada:\n  - ' + '\n  - '.join(refusals), file=sys.stderr)
        return EXIT_REFUSED
    db = SessionLocal()
    try:
        if db.get_bind().dialect.name == 'postgresql':
            # The emptiness check and the inserts must see the same state: block concurrent
            # writers of these tables until this transaction ends.
            db.execute(text('LOCK TABLE teachers, timeslots, availability, absences, hallway_posts IN SHARE ROW EXCLUSIVE MODE'))
        summary = populate(db)
        db.commit()
    except SeedRefused as refusal:
        db.rollback()
        print(f'Semilla de demostración RECHAZADA; no se ha escrito nada:\n  - {refusal}', file=sys.stderr)
        return EXIT_REFUSED
    except Exception as error:  # report without the connection URL
        db.rollback()
        code = getattr(getattr(error, 'orig', None), 'sqlstate', None)
        print(f'Semilla de demostración FALLIDA ({type(error).__name__}{f", código {code}" if code else ""}); '
              'no se ha escrito nada.', file=sys.stderr)
        return EXIT_ERROR
    finally:
        db.close()
    print('Semilla de demostración creada en «%s»: %s' % (database_name(DATABASE_URL), ', '.join(f'{k}={v}' for k, v in summary.items())))
    return EXIT_OK


if __name__ == '__main__':
    sys.exit(run())

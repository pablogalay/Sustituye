"""Demo seed barriers (design v3, 9.2; SEED-02) on SQLite.

The old app/seed.py ran at every container start and filled gaps in databases that
already had data. app.devtools.seed_demo writes only when every barrier holds, never
completes nor modifies existing data, and records its provenance (DEMO_SEED operation).
The PostgreSQL behaviour (roles, table locks, triggers) is covered in
tests/integration/test_seed_demo_pg.py."""
import os
os.environ.setdefault('DATABASE_URL', 'sqlite:///./test_seed_unused.db')
os.environ.setdefault('JWT_SECRET', 'test-secret')

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

import app.database as database
from app.database import Base
from app.devtools import seed_demo
from app.models import Availability, ClassGroup, Classroom, Operation, RecordChange, Teacher, TimeSlot


def _counts(session_factory):
    with session_factory() as db:
        return {model.__tablename__: db.scalar(select(func.count()).select_from(model))
                for model in (Teacher, TimeSlot, Availability, ClassGroup, Classroom, Operation, RecordChange)}


def _isolated_database(monkeypatch, tmp_path, filename='seed_demo_test.db'):
    url = f'sqlite:///{(tmp_path / filename).as_posix()}'
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, 'DATABASE_URL', url)
    monkeypatch.setattr(database, 'SessionLocal', factory)
    return factory


def test_populate_creates_demo_data_and_its_provenance():
    engine = create_engine('sqlite://'); Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        summary = seed_demo.populate(db); db.commit()
    counts = _counts(factory)
    assert counts['teachers'] == 20 and counts['timeslots'] == 35 and counts['class_groups'] == 6 and counts['classrooms'] == 5
    assert counts['availability'] > 0 and counts['operations'] == 1
    assert counts['record_changes'] == counts['availability']
    with factory() as db:
        operation = db.scalar(select(Operation))
        assert (operation.kind, operation.actor_type) == ('DEMO_SEED', 'SYSTEM')
        assert 'teachers 1-20' in operation.reason and 'timeslots 1-35' in operation.reason
        assert {c.entity_type for c in db.scalars(select(RecordChange))} == {'AVAILABILITY'}
    assert summary['operation_id'] == operation.id


def test_populate_refuses_a_database_with_data_and_writes_nothing():
    engine = create_engine('sqlite://'); Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        seed_demo.populate(db); db.commit()
    before = _counts(factory)
    with factory() as db:
        with pytest.raises(seed_demo.SeedRefused, match='no está vacía'):
            seed_demo.populate(db)
        db.rollback()
    assert _counts(factory) == before  # nothing completed nor modified


@pytest.mark.parametrize('table', ['teachers', 'timeslots'])
def test_populate_refuses_when_any_guarded_table_has_rows(table):
    engine = create_engine('sqlite://'); Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    from datetime import time
    with factory() as db:
        db.add(Teacher(first_name='Real', last_name='Person', email='real@example.test') if table == 'teachers'
               else TimeSlot(weekday='Monday', period_number=1, start_time=time(8), end_time=time(9)))
        db.commit()
    before = _counts(factory)
    with factory() as db, pytest.raises(seed_demo.SeedRefused, match=table):
        seed_demo.populate(db)
    assert _counts(factory) == before


@pytest.mark.parametrize('environment,url,confirmed,expected', [
    ('production', 'postgresql+psycopg://u@h/sustituye_dev', True, 'SUSTITUYE_ENV'),
    (None, 'postgresql+psycopg://u@h/sustituye_dev', True, 'SUSTITUYE_ENV'),
    ('development', 'postgresql+psycopg://u@h/substitutions', True, 'no es de desarrollo'),
    ('development', 'postgresql+psycopg://u@h/sustituye', True, 'no es de desarrollo'),
    ('test', 'sqlite:///./substitutions.db', True, 'no es de desarrollo'),
    ('development', 'postgresql+psycopg://u@h/sustituye_dev', False, '--confirm-demo-data'),
])
def test_each_configuration_barrier_refuses(environment, url, confirmed, expected):
    refusals = seed_demo.configuration_refusals(environment, url, confirmed)
    assert len(refusals) == 1 and expected in refusals[0]


@pytest.mark.parametrize('url', ['postgresql+psycopg://u@h/sustituye_dev', 'postgresql+psycopg://u@h/x_demo', 'sqlite:///./tmp/a_test.db'])
def test_configuration_accepts_development_databases(url):
    assert seed_demo.configuration_refusals('development', url, True) == []


def test_cli_refuses_without_confirmation_and_writes_nothing(monkeypatch, tmp_path, capsys):
    factory = _isolated_database(monkeypatch, tmp_path)
    before = _counts(factory)
    assert seed_demo.run([], environ={'SUSTITUYE_ENV': 'development'}) == seed_demo.EXIT_REFUSED
    assert 'RECHAZADA' in capsys.readouterr().err
    assert _counts(factory) == before


def test_cli_refuses_in_production_and_writes_nothing(monkeypatch, tmp_path):
    factory = _isolated_database(monkeypatch, tmp_path)
    before = _counts(factory)
    assert seed_demo.run(['--confirm-demo-data'], environ={'SUSTITUYE_ENV': 'production'}) == seed_demo.EXIT_REFUSED
    assert _counts(factory) == before


def test_cli_refuses_a_production_named_database(monkeypatch, tmp_path):
    factory = _isolated_database(monkeypatch, tmp_path, filename='substitutions.db')
    before = _counts(factory)
    assert seed_demo.run(['--confirm-demo-data'], environ={'SUSTITUYE_ENV': 'development'}) == seed_demo.EXIT_REFUSED
    assert _counts(factory) == before


def test_cli_seeds_once_when_every_barrier_holds_then_refuses(monkeypatch, tmp_path):
    factory = _isolated_database(monkeypatch, tmp_path)
    assert seed_demo.run(['--confirm-demo-data'], environ={'SUSTITUYE_ENV': 'development'}) == seed_demo.EXIT_OK
    after_first = _counts(factory)
    assert after_first['teachers'] == 20 and after_first['operations'] == 1
    # Second run: the database is no longer empty -> refused, nothing added.
    assert seed_demo.run(['--confirm-demo-data'], environ={'SUSTITUYE_ENV': 'development'}) == seed_demo.EXIT_REFUSED
    assert _counts(factory) == after_first


def test_old_startup_seed_module_is_gone():
    import importlib.util
    assert importlib.util.find_spec('app.seed') is None

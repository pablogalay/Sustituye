"""Rollback kit (design 10.2; step b13) without a database server:

* scripts/extract_delta.py validates its arguments BEFORE reading anything: every refusal is
  exit 4 (never argparse's 2, which here means "incomplete access", P-6), writes no file and
  never prints the database URL;
* docker-compose.rollback.yml (template) and docker-compose.yml are checked with yaml.safe_load
  (PyYAML comes with uvicorn[standard]): services present, api runs only uvicorn (neither
  Alembic nor the seed), images given by variable and never built, no secrets.

The PostgreSQL behaviour of the delta is in tests/integration/test_extract_delta_pg.py."""
import re
from pathlib import Path

import pyrage
import pytest
import yaml
from sqlalchemy.engine import URL

from scripts import extract_delta
from scripts.extract_delta import main, parse_since

ROOT = Path(__file__).resolve().parents[2]
# Unreachable synthetic URL, built at run time; the test checks its parts are never printed.
SECRET_URL = URL.create('postgresql+psycopg', username='someone', password='not-printed-9f2c', host='127.0.0.1', port=1,
                        database='nothing').render_as_string(hide_password=False)


@pytest.fixture()
def recipient(monkeypatch):
    monkeypatch.delenv('BACKUP_RECIPIENT', raising=False)
    monkeypatch.delenv('DELTA_DATABASE_URL', raising=False)
    return str(pyrage.x25519.Identity.generate().to_public())


def run(capsys, *argv):
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out + captured.err


@pytest.mark.parametrize('argv', [
    [],                                                              # --since and --output missing
    ['--output', 'x.json.age'],                                      # --since missing
    ['--since', '2027-01-10T15:00:00', '--output', 'x.json.age'],    # no time zone
    ['--since', 'yesterday', '--output', 'x.json.age'],
])
def test_invalid_arguments_exit_4(argv, capsys, recipient, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as stop:
        main(argv)
    assert stop.value.code == 4
    assert list(tmp_path.iterdir()) == []


def test_since_needs_a_time_zone():
    assert parse_since('2027-01-10T15:00:00+01:00').utcoffset().total_seconds() == 3600
    assert parse_since('2027-01-10T14:00:00Z').utcoffset().total_seconds() == 0


@pytest.mark.parametrize('value', [None, '', 'age1notvalid', 'private'])
def test_without_a_valid_recipient_nothing_is_read_nor_written(value, capsys, recipient, tmp_path, monkeypatch):
    if value == 'private': value = str(pyrage.x25519.Identity.generate())
    if value is not None: monkeypatch.setenv('BACKUP_RECIPIENT', value)
    monkeypatch.setenv('DELTA_DATABASE_URL', SECRET_URL)
    monkeypatch.setattr(extract_delta, 'extract', lambda *a: pytest.fail('read the database without a recipient'))
    code, out = run(capsys, '--since', '2027-01-10T15:00:00+01:00', '--output', str(tmp_path / 'd.json.age'))
    assert code == 4 and 'X-RECIPIENT-MISSING' in out and 'RESULT no file written exit=4' in out
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('case, code_text', [
    ('name', 'X-OUTPUT-NAME'), ('exists', 'X-OUTPUT-EXISTS'), ('directory', 'X-OUTPUT-DIRECTORY'),
    ('no_url', 'X-DATABASE-URL'), ('sqlite', 'X-NOT-POSTGRESQL'), ('unreachable', 'X-DATABASE-CONNECT'),
])
def test_refusals_exit_4_without_file_nor_url(case, code_text, capsys, recipient, tmp_path):
    output = tmp_path / 'd.json.age'
    url = {'no_url': None, 'sqlite': 'sqlite:///' + (tmp_path / 'x.db').as_posix()}.get(case, SECRET_URL)
    if case == 'name': output = tmp_path / 'd.json'
    if case == 'exists': output.write_bytes(b'previous')
    if case == 'directory': output = tmp_path / 'missing' / 'd.json.age'
    argv = ['--since', '2027-01-10T15:00:00+01:00', '--recipient', recipient, '--output', str(output)]
    if url: argv += ['--database-url', url]
    code, out = run(capsys, *argv)
    assert code == 4 and code_text in out
    assert 'not-printed-9f2c' not in out and 'someone' not in out
    assert sorted(p.name for p in tmp_path.iterdir()) == (['d.json.age'] if case == 'exists' else [])
    if case == 'exists': assert output.read_bytes() == b'previous'  # never overwritten


def test_queries_cover_the_delta_of_10_4():
    assert extract_delta.TABLES == ('operations', 'record_changes', 'absences', 'duty_assignments', 'load_adjustments', 'email_logs', 'scheduler_runs', 'school_closures')
    assert all(re.search(r':since\b', sql) or 'IN (SELECT id FROM operations WHERE occurred_at > :since)' in sql for sql in extract_delta.QUERIES.values())
    assert all(sql.split()[0] == 'SELECT' and not re.search(r'\b(INSERT|UPDATE|DELETE|ALTER|DROP|GRANT)\b', sql) for sql in extract_delta.QUERIES.values())
    assert "kind = 'MANUAL'" in extract_delta.QUERIES['load_adjustments']


# ------------------------------------------------------------------ compose templates
def _compose(name):
    return yaml.safe_load((ROOT / name).read_text(encoding='utf-8'))


def test_rollback_template_runs_the_previous_images_with_uvicorn_only():
    compose = _compose('docker-compose.rollback.yml')
    services = compose['services']
    assert {'db', 'api', 'web', 'sync'} <= set(services)
    api = services['api']
    assert api['command'] == ['python', '-m', 'uvicorn', 'app.main:app', '--host', '0.0.0.0', '--port', '8000']
    assert not any(word in ' '.join(api['command']).lower() for word in ('alembic', 'seed'))
    for name, variable in (('api', 'API_IMAGE_PRE_1C'), ('web', 'WEB_IMAGE_PRE_1C'), ('sync', 'SYNC_IMAGE_PRE_1C')):
        assert 'build' not in services[name], name
        assert re.fullmatch(r'\$\{' + variable + r':\?[^}]+\}', services[name]['image']), name  # required, no default
    assert re.fullmatch(r'\$\{ROLLBACK_DATABASE_URL:\?[^}]+\}', api['environment']['DATABASE_URL'])
    assert all('build' not in service for service in services.values())


def test_rollback_template_holds_no_secret_nor_real_value():
    text = (ROOT / 'docker-compose.rollback.yml').read_text(encoding='utf-8')
    assert not re.search(r'://[^\s/:@]+:[^\s@/]+@', text)            # no URL with a password
    assert not re.search(r'sha256:[0-9a-f]{64}', text)               # no real digest
    assert 'AGE-SECRET-KEY' not in text and 'PRIVATE KEY' not in text
    for value in _compose('docker-compose.rollback.yml')['services']['api']['environment'].values():
        assert value.startswith('${') or value.startswith('http://sync'), value


def test_built_services_have_an_explicit_image_name():
    services = _compose('docker-compose.yml')['services']
    for name in ('api', 'web', 'sync'):
        assert 'build' in services[name] and services[name]['image'] == f'sustituye-{name}:${{SUSTITUYE_TAG:-local}}', name
    assert 'build' not in services['db']

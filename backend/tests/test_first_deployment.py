"""scripts/first_deployment.py and ops/deploy, without a database (the rest: integration/test_first_deployment_pg.py)."""
import io
import json
import re
import types
from pathlib import Path

import pyrage
import pytest

from scripts import first_deployment as tool
from scripts.import_json_history_rehearsal import EXPECTED_TABLES

DEPLOY = Path(__file__).resolve().parents[2] / 'ops' / 'deploy'


def payload(**changes) -> bytes:
    return json.dumps({'version': 1, 'exported_at': '2026-12-30T08:00:00', 'tables': {name: [] for name in EXPECTED_TABLES}, **changes}).encode()


def test_the_export_of_the_previous_version_is_accepted_also_with_a_byte_order_mark():
    for data in (payload(), b'\xef\xbb\xbf' + payload()):
        tables, exported_at = tool.read_payload(io.BytesIO(data))
        assert set(tables) == set(EXPECTED_TABLES) and exported_at.isoformat() == '2026-12-30T08:00:00+00:00'


@pytest.mark.parametrize('data, said', [
    (b'', 'no es un JSON'), (payload()[:-9], 'incompleto'), (b'age-encryption.org/v1\n-> X25519', 'cifrada'), (b'{"manifest": {}, "tables": {}}', 'formato 2'),
    (b'[]', 'no es una export'), (payload(version=2), 'no es una export'), (payload(tables={}), 'no es una export'), (payload(exported_at='ayer'), 'no es una export')])
def test_any_other_file_is_refused_with_its_reason(data, said):
    with pytest.raises(tool.Refused, match=said): tool.read_payload(io.BytesIO(data))


@pytest.mark.parametrize('data, code', [('{"imported_ids": ["1"]}', 0), ('{"imported_ids": []}', 2), ('{}', 2), ('[]', 2), ('{"imp', 2), ('{"imported_ids": "12"}', 2)])
def test_the_ledger_of_the_sync_must_hold_answers(monkeypatch, data, code):
    monkeypatch.setattr('sys.stdin', types.SimpleNamespace(buffer=io.BytesIO(data.encode())))
    assert tool.main(['check-sync']) == code


def good_environment() -> dict:
    return {'JWT_SECRET': 'j' * 40, 'ADMIN_EMAIL': 'jefatura@example.test', 'ADMIN_PASSWORD': 'p' * 12, 'SYNC_TRIGGER_TOKEN': 't' * 40, 'SYNC_API_TOKEN': 's' * 40,
            'APP_DATABASE_URL': f'postgresql+psycopg://sustituye_app:{"c" * 32}@db:5432/substitutions'}


def test_every_missing_or_public_variable_is_named_without_its_value(monkeypatch):
    monkeypatch.setenv('BACKUP_RECIPIENT', str(pyrage.x25519.Identity.generate().to_public()))
    assert tool.environment_problems(good_environment()) == []
    for name, value in (('JWT_SECRET', ''), ('ADMIN_EMAIL', ''), ('ADMIN_PASSWORD', 'admin123'), ('SYNC_API_TOKEN', 'short'), ('SYNC_API_TOKEN', 't' * 40),
                        ('APP_DATABASE_URL', 'postgresql+psycopg://substitutions:zzzzzzzzzzzzzzzzzz@db:5432/substitutions'), ('APP_DATABASE_URL', '')):
        (problem,) = tool.environment_problems({**good_environment(), name: value})
        assert problem.startswith(name) and (not value or value not in problem)
    monkeypatch.setenv('BACKUP_RECIPIENT', '')
    assert [p.split(':')[0] for p in tool.environment_problems(good_environment())] == ['BACKUP_RECIPIENT']


def test_an_unexpected_error_never_quotes_its_message(monkeypatch, capsys):
    def explode(_args): raise ValueError('ana@example.test')
    monkeypatch.setattr(tool, 'state', explode)
    assert tool.main(['state']) == tool.FAILED
    assert 'ana@' not in ''.join(capsys.readouterr())


def test_the_codes_that_ask_for_a_decision_are_not_those_of_a_command_that_could_not_run():
    assert not {tool.WARNINGS, tool.MANUAL} & {1, 2, 3, 125, 126, 127}
    for kind in ('sh', 'ps1'):
        text = (DEPLOY / f'primer-despliegue.{kind}').read_text(encoding='utf-8-sig')
        assert str(tool.WARNINGS) in text and str(tool.MANUAL) in text


def test_both_scripts_follow_the_same_steps_and_fill_the_whole_template():
    scripts = [(DEPLOY / f'primer-despliegue.{kind}').read_text(encoding='utf-8-sig') for kind in ('sh', 'ps1')]
    steps = [re.findall(r"^\s*(?:paso|Show-Paso) '(\d.*)'", text, re.M) for text in scripts]
    assert steps[0] and sorted(steps[0]) == sorted(steps[1])
    template = (DEPLOY / 'env.plantilla').read_text(encoding='utf-8')
    marks = set(re.findall(r'@[A-Z]{3,}@', template.split('SUSTITUYE_TAG=')[1] + '@ETIQUETA@'))
    for text in scripts: assert all(mark in text for mark in marks)
    # Windows PowerShell reads a script without a mark as ANSI: the accents would be lost.
    assert (DEPLOY / 'primer-despliegue.ps1').read_bytes().startswith(b'\xef\xbb\xbf')

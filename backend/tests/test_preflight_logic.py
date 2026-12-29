"""scripts/preflight_migration.py and scripts/diagnose_seed_traces.py: pure logic, no PostgreSQL.
The queries run in tests/integration/test_preflight_pg.py and test_seed_traces_pg.py."""
import json

import pytest

from app.core import startup_checks
from scripts import diagnose_seed_traces as seed_tool
from scripts import preflight_migration as preflight

LONG = 'unit-test-only-value-0123456789-abcdef'


def check(code, status='DETECTADO'):
    return {'code': code, 'status': status}


def test_the_29_codes_and_their_phases():
    phases = {c.code: c.phases for c in preflight.CHECKS}
    assert list(phases) == [*(f'E-{i:02}' for i in range(1, 18)), *(f'W-{i:02}' for i in range(1, 6)),
                            *(f'L-{i:02}' for i in range(1, 5)), *(f'M-{i:02}' for i in range(1, 4))]
    assert {code for code, p in phases.items() if 'POST' in p} == {'E-01', 'E-02', 'E-03', 'E-12', 'E-14', 'E-16'}
    assert phases['E-17'] == ('PRE',) and preflight.SEVERITY['E'] == ('Bloqueante', 2)
    assert {code for code, p in phases.items() if p == ('PROD',)} == {'E-13', 'W-01'}
    assert {code for code, p in phases.items() if p == ('HOST',)} == {'E-15', 'W-05'}


@pytest.mark.parametrize('checks, expected', [
    ([check('E-01', 'CORRECTO'), check('E-13', 'NO_EVALUADO')], 0),
    ([check('W-02')], 1), ([check('L-01')], 1), ([check('W-02'), check('M-01')], 3),
    ([check('M-01'), check('E-05')], 2), ([check('E-05'), check('W-02', 'ERROR')], 4),
    ([check('E-01'), check('E-04', 'NO_EVALUABLE')], 2), ([check('W-02'), check('E-04', 'NO_EVALUABLE')], 4),
])
def test_exit_code_priority(checks, expected):
    assert preflight.exit_code(checks) == expected


@pytest.mark.parametrize('phase, versions, accepted', [
    ('PRE', ['007_email_logs'], True), ('PRE', ['008_utc_timestamps'], True), ('PRE', ['006_duty_weight'], False),
    ('PRE', ['014_assignment_intervals'], False), ('PRE', ['016_scheduler_runs'], False), ('PRE', [], False),
    ('PRE', ['007_email_logs', '008_utc_timestamps'], False),
    ('POST', ['016_scheduler_runs'], True), ('POST', ['015_projection_and_ledgers'], False), ('POST', ['012_idempotency_keys'], False),
    ('POST', ['008_utc_timestamps'], False)])
def test_e01_accepted_revisions(phase, versions, accepted):
    assert preflight.revision_accepted(phase, versions) is accepted


@pytest.mark.parametrize('row, problems', [
    ((16, True, False, True, True), 0), ((16, True, True, False, False), 0), ((16, True, False, True, None), 0),
    ((15, True, True, True, True), 1), ((17, True, True, True, True), 1), ((16, False, False, False, True), 1),
    ((16, True, False, False, True), 1), ((16, True, False, True, False), 1)])
def test_e02_version_and_extension(row, problems):
    assert len(preflight.extension_problems(*row)) == problems


def test_e13_every_connection_counts_except_the_one_of_the_operator():
    assert preflight.foreign_connections([]) == [] and preflight.foreign_connections([(7, 'postgres')], (7,)) == []
    assert len(preflight.foreign_connections([(7, 'postgres'), (8, 'sustituye_app'), (9, None)], (7,))) == 2


# ------------------------------------------------------------------ baseline
def test_the_baseline_holds_the_documented_totals():
    known = preflight.BASELINES['centro-2026-09-23']['anomalies']
    def total(prefix): return sum(n for key, n in known.items() if key.startswith(prefix))
    assert (total('L-01 absence'), total('L-01 hallway_post'), total('L-02')) == (10, 42, 5)
    assert (total('L-03 ABSENT'), total('L-03 DUPLICATED_ABSENCES grupos'), total('L-03 DUPLICATED_ABSENCES ausencias')) == (1, 1, 2)


def test_comparison_with_the_baseline():
    known = {'a': 2, 'b': 1}
    assert preflight.compare_with_baseline({'a': 2, 'b': 1}, known) == ({}, {})
    assert preflight.compare_with_baseline({'a': 3, 'c': 1}, known) == ({'a': [3, 2], 'c': [1, 0]}, {'b': [0, 1]})


def test_balances():
    expected = preflight.BASELINES['centro-2026-09-23']['balances']
    exact = [(1.0, 0)] * 4 + [(1.0, 3)] * 9
    assert preflight.balance_mismatch(preflight.balance_figures(exact), expected) == []
    assert preflight.balance_mismatch(preflight.balance_figures(exact + [(-1.0, 2)]), expected) == ['pares_defecto: 1 (línea base 0)']
    fewer = preflight.balance_mismatch(preflight.balance_figures(exact[:-1]), expected)
    assert len(fewer) == 2 and all('posible corrección manual; revisar' in p for p in fewer)
    assert preflight.balance_mismatch(preflight.balance_figures([]), preflight.BASELINES['vacia']['balances'], finite=False)


# ------------------------------------------------------------------ HOST: E-15 and W-05
GOOD = {'JWT_SECRET': LONG, 'SYNC_TRIGGER_TOKEN': LONG, 'SYNC_API_TOKEN': LONG, 'ADMIN_PASSWORD': LONG}


@pytest.fixture()
def host(monkeypatch, tmp_path, capsys):
    """Runs the HOST phase with a simulated environment and a sync folder of its own."""
    folder = tmp_path / 'data'; folder.mkdir()
    def call(environ, pending=None, path=folder / 'pending_responses.json'):
        for name in (*GOOD, preflight.URL_VARIABLE): monkeypatch.delenv(name, raising=False)
        for name, value in environ.items(): monkeypatch.setenv(name, value)
        if pending is not None: path.write_text(pending, encoding='utf-8')
        output = tmp_path / f'out{len(list(tmp_path.iterdir()))}'
        code = preflight.main(['--phase', 'HOST', '--output-dir', str(output), '--pending-responses', str(path)])
        files = sorted(output.iterdir())
        contents = [f.read_text(encoding='utf-8') for f in files]
        printed = capsys.readouterr()
        everything = printed.out + printed.err + ''.join(contents)
        assert not [name for name, value in environ.items() if value.strip() and value in everything], 'a value was printed'
        report = json.loads(contents[0])
        assert report['exit_code'] == code and f'código {code}' in contents[1]
        return code, {c['code']: c for c in report['checks']}, everything
    return call


def test_host_with_its_own_secrets_and_nothing_pending_gives_0(host):
    code, checks, _ = host(GOOD)
    assert code == 0 and checks['E-15']['data']['JWT_SECRET'] == 'propio' and checks['E-15']['data']['POSTGRES_PASSWORD'].startswith('PENDIENTE')
    assert checks['E-01']['status'] == 'NO_EVALUADO'


@pytest.mark.parametrize('name, value, state', [
    ('JWT_SECRET', '', 'ausente'), ('JWT_SECRET', 'change-this-secret-in-production', 'por defecto'),
    ('JWT_SECRET', ' Replace-With-A-Long-Random-Secret ', 'por defecto'), ('JWT_SECRET', 'short-value', 'menos de 32 caracteres'),
    ('SYNC_TRIGGER_TOKEN', 'change-this-token-in-production', 'por defecto'), ('SYNC_TRIGGER_TOKEN', 'replace-with-a-long-random-secret', 'por defecto'),
    ('SYNC_TRIGGER_TOKEN', '', 'ausente'), ('SYNC_TRIGGER_TOKEN', 'x' * 31, 'menos de 32 caracteres'), ('SYNC_API_TOKEN', 'x' * 31, 'menos de 32 caracteres'), ('SYNC_API_TOKEN', '', 'ausente'), ('SYNC_API_TOKEN', 'replace-with-a-long-random-secret', 'por defecto'), ('ADMIN_PASSWORD', 'admin123', 'por defecto'), ('ADMIN_PASSWORD', ' ', 'ausente')])
def test_e15_default_or_missing_secrets_block_without_showing_the_value(host, name, value, state):
    code, checks, _ = host({**GOOD, name: value})
    assert code == 2 and checks['E-15']['ids'] == [name] and checks['E-15']['data'][name].startswith(state)


@pytest.mark.parametrize('value', ['', 'change-this-secret-in-production', 'unsafe-development-secret', 'short-value', LONG])
def test_e15_uses_the_rule_of_the_startup_check(monkeypatch, value):
    monkeypatch.setenv('SUSTITUYE_ENV', 'production')
    monkeypatch.setenv('JWT_SECRET', value)
    assert (preflight.secret_states({'JWT_SECRET': value})['JWT_SECRET'] == 'propio') == (startup_checks._secret_problems() == [])


def test_w05_counts_the_pending_answers_and_nothing_else(host):
    code, checks, everything = host(GOOD, json.dumps({'r1': {'profesor': 'Zutanita Perengánez'}, 'r2': {}}))
    assert code == 1 and checks['W-05']['count'] == 2 and 'Zutanita' not in everything and 'r1' not in checks['W-05']['ids']


@pytest.mark.parametrize('content', ['{broken', '[]'])
def test_w05_an_unreadable_file_is_an_error_not_zero(host, content):
    code, checks, _ = host(GOOD, content)
    assert code == 4 and checks['W-05']['status'] == 'ERROR'


def test_w05_a_missing_folder_is_an_error_not_zero(host, tmp_path):
    assert host(GOOD, path=tmp_path / 'nowhere' / 'pending_responses.json')[0] == 4


# ------------------------------------------------------------------ refusals: always 4
REHEARSAL = 'postgresql+psycopg://u@localhost:1/x_rehearsal'


@pytest.mark.parametrize('args', [
    ['--phase', 'PRE'], ['--phase', 'PROD', '--database-url', REHEARSAL], ['--phase', 'PRE', '--allow-production', '--database-url', REHEARSAL],
    ['--phase', 'PRE', '--database-url', 'postgresql+psycopg://u@db:5432/substitutions'],
    ['--phase', 'PRE', '--database-url', 'postgresql+psycopg://u@10.0.0.5:5432/x_rehearsal'],
    ['--phase', 'PRE', '--database-url', f'{REHEARSAL}?host=10.0.0.5'], ['--phase', 'PRE', '--database-url', f'{REHEARSAL}?dbname=substitutions'],
    ['--phase', 'PRE', '--database-url', 'sqlite:///x_test.db'], ['--phase', 'POST', '--database-url', REHEARSAL],
    ['--phase', 'PRE', '--database-url', REHEARSAL]])  # the last one: nobody listens on port 1
def test_preflight_refuses_without_writing_anything(monkeypatch, tmp_path, args):
    for name in (preflight.URL_VARIABLE, preflight.APP_URL_VARIABLE): monkeypatch.delenv(name, raising=False)
    assert preflight.main([*args, '--output-dir', str(tmp_path / 'out')]) == 4
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('tool, args', [(preflight, ['--phase', 'OTHER']), (preflight, []), (seed_tool, [])])
def test_a_usage_error_is_4_not_the_2_of_argparse(tool, args):
    with pytest.raises(SystemExit) as error: tool.main(args)
    assert error.value.code == 4


def test_the_diagnosis_refuses_production(monkeypatch, tmp_path):
    monkeypatch.setenv(seed_tool.URL_VARIABLE, 'postgresql+psycopg://u@db:5432/substitutions')
    assert seed_tool.main(['--output-dir', str(tmp_path / 'out')]) == 4 and not (tmp_path / 'out').exists()


def test_an_unexpected_error_never_shows_its_text(capsys):
    def work(): raise ValueError('Zutanita Perengánez')
    assert seed_tool.run_tool(work) == 4
    assert 'Zutanita' not in capsys.readouterr().err


# ------------------------------------------------------------------ diagnosis and formats
def indicator(code, weight, status='DETECTADO'):
    return {'code': code, 'title': 'señal', 'weight': weight, 'status': status, 'count': 1, 'ids': [1], 'data': {}}


def test_classification_and_exit_code_of_the_diagnosis():
    weak, strong = indicator('I-4', 'INDICIO_DEBIL'), indicator('I-1', 'INDICIO_FUERTE')
    assert seed_tool.classify([indicator('I-1', 'INDICIO_FUERTE', 'NO_EVALUABLE'), indicator('I-7', 'CONTEXTO', 'CONTEXTO')]) == 'SIN_INDICIOS'
    assert seed_tool.classify([weak]) == 'INDICIO_DEBIL' and seed_tool.classify([weak, strong]) == 'INDICIO_FUERTE'
    assert seed_tool.diagnosis_exit_code({'classification': 'SIN_INDICIOS', 'complete': True}) == 0
    assert seed_tool.diagnosis_exit_code({'classification': 'SIN_INDICIOS', 'complete': False}) == 1
    assert seed_tool.diagnosis_exit_code({'classification': 'INDICIO_DEBIL', 'complete': True}) == 1


def test_markdown_of_the_diagnosis_repeats_the_notice_and_says_it_is_provisional():
    result = {'classification': 'SIN_INDICIOS', 'complete': False, 'not_evaluable': ['I-1'], 'demo_seed_operations': [],
              'indicators': [indicator('I-1', 'INDICIO_FUERTE', 'NO_EVALUABLE')], 'notice': seed_tool.NOTICE}
    markdown = seed_tool.diagnosis_markdown({'diagnosis': result, 'snapshot_at': 'x', 'revision': 'y', 'exit_code': 1})
    assert 'Un indicio no demuestra la procedencia. Ningún registro se modifica ni se elimina por este informe.' in markdown
    assert 'Clasificación provisional: no se ha podido evaluar I-1.' in markdown and 'demostrado' not in markdown


def test_markdown_of_the_preflight_lists_every_code_and_keeps_its_table_whole():
    ctx = preflight.Context(phase='HOST', environ=GOOD, pending_responses=None)
    checks = [{'code': c.code, 'severity': 'x', 'phases': list(c.phases), 'title': 'a|b\nc', 'query_id': 'q', 'status': 'CORRECTO', 'count': 0, 'ids': [], 'data': {}}
              for c in preflight.CHECKS]
    lines = [line for line in preflight.report_markdown(preflight.build_report(ctx, checks)).splitlines() if line.startswith('| ') and line[2:6] in {c.code for c in preflight.CHECKS}]
    assert len(lines) == 29 and {line.count('|') for line in lines} == {10}


def test_reports_are_never_overwritten(tmp_path):
    seed_tool.write_reports(tmp_path, 'x', {'a': 'ñ'}, '# x')
    with pytest.raises(seed_tool.ToolError): seed_tool.write_reports(tmp_path, 'x', {'a': 'other'}, '# y')
    assert json.loads((tmp_path / 'x.json').read_text(encoding='utf-8')) == {'a': 'ñ'}

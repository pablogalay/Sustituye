"""Offline verifier against a real PostgreSQL export (design 8.4; step b11), synthetic data:

* a format 2 export made by the API as sustituye_app, decrypted with the test identity (an
  identity file in pytest's tmp_path) and verified: exit 0;
* the foreign keys and CHECK constraints declared in scripts/verify_backup.py are exactly those
  of pg_constraint at head: a constraint added by a future migration and not declared in the
  verifier makes this test fail.
"""
from sqlalchemy import text

from scripts import verify_backup

from .conftest import admin_engine
from .test_backup_v2_pg import api, export  # noqa: F401  (fixture and helper)
from .test_restore_pg import populated  # noqa: F401  (fixture)


def test_a_real_export_decrypts_and_verifies(populated, api, tmp_path, capsys):
    body, document = export(api)
    _, _, key = api
    backup = tmp_path / 'sustituye-backup-v2.json.age'
    backup.write_bytes(body)
    identity = tmp_path / 'custodio.key'
    identity.write_text(f'# synthetic test identity\n{key}\n', encoding='utf-8')
    code = verify_backup.main([str(backup), '--identity', str(identity)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert 'RESULT valid exit=0' in out and 'complete=true' in out
    assert 'x.test' not in out and 'AGE-SECRET-KEY' not in out
    report = verify_backup.verify_document(document)
    assert report.errors == [] and len(document['sequences']) == len(verify_backup.SEQUENCE_TABLES) == 14


def test_declared_foreign_keys_and_checks_are_those_of_the_database(populated):
    with admin_engine().connect() as conn:
        foreign = set()
        for table, target, columns, target_columns in conn.execute(text("""
                SELECT c.conrelid::regclass::text, c.confrelid::regclass::text,
                       array(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY k(n, i)
                             JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.n ORDER BY k.i),
                       array(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY k(n, i)
                             JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.n ORDER BY k.i)
                  FROM pg_constraint c WHERE c.contype = 'f' AND c.connamespace = 'public'::regnamespace""")):
            foreign.add((table, tuple(columns), target, tuple(target_columns)))
        checks = {(table, name) for table, name in conn.execute(text(
            "SELECT conrelid::regclass::text, conname FROM pg_constraint WHERE contype = 'c' AND connamespace = 'public'::regnamespace"))}
        polymorphic = conn.execute(text("SELECT count(*) FROM pg_trigger WHERE tgname NOT LIKE 'RI_%' AND tgfoid = 'public.history_check_record_change_entity()'::regprocedure")).scalar()
    assert foreign == set(verify_backup.FOREIGN_KEYS)
    assert checks == {(table, name) for table, names in verify_backup.CHECKS.items() for name in names}
    assert polymorphic == 1  # the polymorphic reference the verifier declares is enforced by this trigger


def test_an_altered_real_export_is_invalid(populated, api):
    _, document = export(api)
    document['tables']['duty_assignments'][0]['teacher_id'] = 10 ** 6
    assert 'V-TABLE-HASH' in verify_backup.verify_document(document).codes

"""Extraction of the delta of rollback case D (design v3.1, 10.4 point 2; step b13). Read-only.

When the 1C service has been reopened and a rollback is decided (D-18), everything recorded
after the deployment would be lost by restoring the pre-1C dump. This script extracts it,
ENCRYPTED, so an administrator can register it again by hand and the school can warn the
teachers who were e-mailed (10.4 points 5 and 6):

* operations with ``occurred_at`` after ``--since``, with their record_changes;
* absences created, cancelled or corrected after ``--since`` (with source and external_ref):
  created or cancelled by one of those operations, named by one of their record_changes, or
  with ``created_at`` / ``updated_at`` after ``--since`` (rows the pre-1C code wrote);
* duty assignments opened, closed, confirmed or annulled by one of those operations, or with
  ``assigned_at`` / ``closed_at`` after ``--since``;
* MANUAL load adjustments of those operations;
* email_logs with ``sent_at`` after ``--since`` (who was told what).

    cd backend
    DELTA_DATABASE_URL=postgresql+psycopg://sustituye_backup@127.0.0.1:5432/substitutions \\
        python -m scripts.extract_delta --since 2027-01-10T15:00:00+01:00 --output delta.json.age

Role: the delta contains personal data (absences.observations, email_logs.recipient_email and
error_message). sustituye_diag cannot read the e-mail columns (column privileges of
ops/roles/grants.sql), so the COMPLETE delta is extracted with sustituye_backup
(pg_read_all_data, reads everything and writes nothing), as 10.4 foresees. With a role that
lacks a needed privilege the script names the missing table.column, writes nothing and exits
with 2 (stop condition P-6). It never changes privileges.

* One transaction ``REPEATABLE READ, READ ONLY``, checked as in app/backup_v2.py.
* ``--recipient`` (or BACKUP_RECIPIENT) is an age public key (age1...). Without a valid one
  nothing is read and the exit code is 4: the delta is never written in clear. The output file
  is written only once encrypted (to a temporary name, then renamed) and never overwritten.
* The database URL comes from ``--database-url`` or DELTA_DATABASE_URL and is never printed.
* Manifest: counts and sha256 of each table in the canonical form of app/backup_format.py,
  and a global sha256. Console: counts and hashes only, never data.

Exit codes: 0 extracted; 2 incomplete access (P-6), nothing written; 4 error (arguments,
recipient, connection, existing output...), nothing written.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path: sys.path.insert(0, str(BACKEND_DIR))

from app.backup_format import TIMEZONE, canonical_dumps, canonical_value, sha256_of  # noqa: E402

OK, INCOMPLETE, ERROR = 0, 2, 4
FORMAT = 'sustituye-rollback-delta'
FORMAT_VERSION = 1

# Operations after the deployment; every other table hangs from them or from its own instant.
_DELTA_OPERATIONS = 'SELECT id FROM operations WHERE occurred_at > :since'
QUERIES = {
    'operations': 'SELECT * FROM operations WHERE occurred_at > :since ORDER BY id',
    'record_changes': f'SELECT * FROM record_changes WHERE operation_id IN ({_DELTA_OPERATIONS}) ORDER BY id',
    'absences': f"""
        SELECT * FROM absences a
         WHERE a.created_operation_id IN ({_DELTA_OPERATIONS}) OR a.cancelled_operation_id IN ({_DELTA_OPERATIONS})
            OR a.created_at > :since OR a.updated_at > :since
            OR a.id IN (SELECT entity_id FROM record_changes WHERE entity_type = 'ABSENCE' AND operation_id IN ({_DELTA_OPERATIONS}))
         ORDER BY a.id""",
    'duty_assignments': f"""
        SELECT * FROM duty_assignments d
         WHERE d.opened_operation_id IN ({_DELTA_OPERATIONS}) OR d.closed_operation_id IN ({_DELTA_OPERATIONS})
            OR d.confirmed_operation_id IN ({_DELTA_OPERATIONS}) OR d.annulled_operation_id IN ({_DELTA_OPERATIONS})
            OR d.assigned_at > :since OR d.closed_at > :since
         ORDER BY d.id""",
    'load_adjustments': f"SELECT * FROM load_adjustments WHERE kind = 'MANUAL' AND operation_id IN ({_DELTA_OPERATIONS}) ORDER BY id",
    'email_logs': 'SELECT * FROM email_logs WHERE sent_at > :since ORDER BY id',
    'scheduler_runs': 'SELECT * FROM scheduler_runs WHERE started_at > :since ORDER BY id',
    'school_closures': f'SELECT * FROM school_closures WHERE created_operation_id IN ({_DELTA_OPERATIONS}) OR cancelled_operation_id IN ({_DELTA_OPERATIONS}) ORDER BY id',
}
TABLES = tuple(QUERIES)


class DeltaError(Exception):
    """Ends the run with ``exit_code``; ``code`` (and the optional ``detail``, made of table
    and column names only) is all that is printed."""
    def __init__(self, exit_code, code, detail=''):
        super().__init__(code); self.exit_code, self.code, self.detail = exit_code, code, detail


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse would exit with 2, which here means "incomplete access"
        self.print_usage(sys.stderr)
        print(f'ERROR X-ARGUMENTS {message}', file=sys.stderr)
        sys.exit(ERROR)


def parse_since(value: str) -> datetime:
    try:
        since = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError('--since must be an ISO 8601 instant') from None
    if since.tzinfo is None or since.utcoffset() is None:
        raise argparse.ArgumentTypeError('--since needs a time zone (e.g. +01:00 or Z)')
    return since


def recipient(value: str | None):
    import pyrage
    value = (value or os.getenv('BACKUP_RECIPIENT') or '').strip()
    if not value.startswith('age1'):
        raise DeltaError(ERROR, 'X-RECIPIENT-MISSING')
    try:
        return pyrage.x25519.Recipient.from_str(value)
    except Exception:
        raise DeltaError(ERROR, 'X-RECIPIENT-MISSING') from None


def _missing_privileges(conn) -> list[str]:
    from sqlalchemy import text
    missing = []
    for table in TABLES:
        if conn.execute(text('SELECT to_regclass(:t)'), {'t': f'public.{table}'}).scalar() is None:
            missing.append(f'{table} (table missing)'); continue
        # pg_attribute, not information_schema.columns: the latter hides the columns the role
        # has no privilege on, which are exactly the ones to report.
        rows = conn.execute(text("""
            SELECT attname, has_column_privilege(attrelid, attnum, 'SELECT') FROM pg_attribute
             WHERE attrelid = to_regclass(:t) AND attnum > 0 AND NOT attisdropped ORDER BY attnum"""),
            {'t': f'public.{table}'}).all()
        missing += [f'{table}.{column}' for column, allowed in rows if not allowed]
    return missing


def extract(url: str, since: datetime) -> dict:
    """Reads the delta in one read-only snapshot and returns the document (nothing written)."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool
    try:
        engine = create_engine(url, poolclass=NullPool, hide_parameters=True)
    except Exception:
        raise DeltaError(ERROR, 'X-DATABASE-URL') from None
    if engine.dialect.name != 'postgresql':
        raise DeltaError(ERROR, 'X-NOT-POSTGRESQL')
    try:
        conn = engine.connect()
    except Exception:
        raise DeltaError(ERROR, 'X-DATABASE-CONNECT') from None
    try:
        with conn.begin() as transaction:
            conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            settings = conn.execute(text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only'), current_user")).one()
            if tuple(settings[:2]) != ('repeatable read', 'on'):
                raise DeltaError(ERROR, 'X-SNAPSHOT')
            missing = _missing_privileges(conn)
            if missing:
                raise DeltaError(INCOMPLETE, 'P-6', 'missing SELECT on ' + ', '.join(missing))
            revision = conn.execute(text('SELECT version_num FROM alembic_version')).scalar()
            extracted_at = datetime.now(timezone.utc)
            tables = {}
            for table, sql in QUERIES.items():
                result = conn.execute(text(sql), {'since': since})
                tables[table] = [{key: canonical_value(value) for key, value in row._mapping.items()} for row in result]
            transaction.rollback()  # read-only: nothing to keep
    except DeltaError:
        raise
    except Exception as error:  # SQL errors may quote values: print only the type
        if getattr(getattr(error, 'orig', None), 'sqlstate', None) == '42501':  # permission denied: incomplete access
            raise DeltaError(INCOMPLETE, 'P-6', 'permission denied while reading') from None
        raise DeltaError(ERROR, 'X-DATABASE', type(error).__name__) from None
    finally:
        conn.close()
        engine.dispose()
    entries = {name: {'row_count': len(rows), 'sha256': sha256_of(rows)} for name, rows in tables.items()}
    manifest = {
        'format': FORMAT, 'format_version': FORMAT_VERSION, 'alembic_revision': revision,
        'since': canonical_value(since), 'extracted_at': extracted_at.strftime('%Y-%m-%dT%H:%M:%SZ'), 'timezone': TIMEZONE,
        'isolation': 'REPEATABLE READ, READ ONLY', 'role': settings[2], 'complete': True, 'contains_personal_data': True,
        'table_order': list(TABLES), 'tables': entries,
        'sha256': sha256_of({'alembic_revision': revision, 'since': canonical_value(since), 'tables': {n: e['sha256'] for n, e in entries.items()}}),
    }
    return {'manifest': manifest, 'tables': tables}


def write_encrypted(path: Path, document: dict, key) -> bytes:
    import pyrage
    body = pyrage.encrypt(canonical_dumps(document), [key])
    temporary = path.with_name(path.name + '.partial')
    try:
        with open(temporary, 'xb') as handle:  # only ciphertext ever reaches the disk
            handle.write(body)
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise DeltaError(ERROR, 'X-OUTPUT-WRITE') from None
    return body


def main(argv=None) -> int:
    parser = _Parser(description='Extracts the rollback delta (case D) encrypted with age. Read-only.')
    parser.add_argument('--database-url', help='PostgreSQL URL (default: DELTA_DATABASE_URL); never printed')
    parser.add_argument('--since', required=True, type=parse_since, help='deployment instant, ISO 8601 with time zone')
    parser.add_argument('--recipient', help='age public key, age1... (default: BACKUP_RECIPIENT)')
    parser.add_argument('--output', required=True, type=Path, help='file to create, *.json.age (never overwritten)')
    args = parser.parse_args(argv)
    try:
        key = recipient(args.recipient)  # before reading anything
        if not args.output.name.endswith('.json.age'):
            raise DeltaError(ERROR, 'X-OUTPUT-NAME', 'the output file must end in .json.age')
        if args.output.exists() or args.output.with_name(args.output.name + '.partial').exists():
            raise DeltaError(ERROR, 'X-OUTPUT-EXISTS')
        if not args.output.parent.is_dir():
            raise DeltaError(ERROR, 'X-OUTPUT-DIRECTORY')
        url = args.database_url or os.getenv('DELTA_DATABASE_URL') or ''
        if not url:
            raise DeltaError(ERROR, 'X-DATABASE-URL')
        document = extract(url, args.since)
        body = write_encrypted(args.output, document, key)
    except DeltaError as error:
        print(f"{'INCOMPLETE' if error.exit_code == INCOMPLETE else 'ERROR'} {error.code} {error.detail}".rstrip())
        print(f'RESULT no file written exit={error.exit_code}')
        return error.exit_code
    manifest = document['manifest']
    for name, entry in manifest['tables'].items():
        print(f"TABLE {name} rows={entry['row_count']} sha256={entry['sha256']}")
    print(f"DELTA revision={manifest['alembic_revision']} role={manifest['role']} sha256={manifest['sha256']}")
    print(f'FILE {args.output.name} bytes={len(body)} sha256={hashlib.sha256(body).hexdigest()}')
    print(f'RESULT extracted exit={OK}')
    return OK


if __name__ == '__main__':
    sys.exit(main())

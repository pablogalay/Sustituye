"""Backup export, format v2 (design v3.1, 8.3 and 8.6; D-22 a; step b10).

* Content: the 16 application tables with ALL their columns (reflected from the database, so
  a column the models do not map is exported too), ``alembic_version`` as the manifest's
  ``alembic_revision``, and the state of every sequence of schema public.
* Snapshot: ONE transaction ``REPEATABLE READ, READ ONLY`` (PostgreSQL); nothing is written.
* Sequences: the ``pg_sequences`` view, read as the application role. ``is_called`` =
  ``last_value IS NOT NULL``; a sequence never called is exported with ``last_value`` =
  ``start_value``. pg_sequences ALSO returns NULL when the role has no privilege on the
  sequence: the export refuses (BACKUP_SEQUENCE_UNREADABLE) when the role lacks USAGE/SELECT on
  a sequence, or when a sequence of a table WITH rows shows NULL. A missing grant (T9) is
  therefore an error, never a false "not called".
* Encryption (D-22 a, Q1): always, with age (X25519) for the public key in BACKUP_RECIPIENT.
  Without a valid recipient nothing is read and the answer is 503 BACKUP_RECIPIENT_MISSING:
  the backup is never served in clear.
* Record (8.6): an operation BACKUP_EXPORT, in a transaction of its own once the snapshot is
  closed and the file encrypted, and one line in the application log with its id. If the
  operation cannot be written the file is not delivered. An export never contains itself.

The canonical form and the hash rules are in app/backup_format.py.
"""
import logging
import os
from dataclasses import dataclass

import pyrage
from sqlalchemy import MetaData, Table, inspect, select, text
from sqlalchemy.orm import Session

from .backup_format import (EXPORT_TABLES, FORMAT, FORMAT_VERSION, NOT_EXPORTED_AS_DATA, TIMEZONE, canonical_dumps,
                            canonical_value, global_sha256, sha256_of)
from .core.clock import now_utc
from .services.operations import Recorder, actor_of

log = logging.getLogger('sustituye.backup')

MEDIA_TYPE = 'application/octet-stream'


class BackupExportError(Exception):
    """A refused export: HTTP status, stable code and a message without internal details."""

    def __init__(self, status: int, code: str, detail: str):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


RECIPIENT_MISSING = BackupExportError(
    503, 'BACKUP_RECIPIENT_MISSING',
    'La exportación cifrada no está disponible: falta configurar la clave pública de las copias (BACKUP_RECIPIENT, '
    'una clave age que empieza por "age1") en el servidor. La copia nunca se entrega sin cifrar.')


def backup_recipient() -> pyrage.x25519.Recipient:
    """The age public key of BACKUP_RECIPIENT, read at each request (a change needs no restart
    of this module). Raises RECIPIENT_MISSING when it is absent or not a valid age1 key."""
    value = (os.getenv('BACKUP_RECIPIENT') or '').strip()
    if not value.startswith('age1'):
        raise RECIPIENT_MISSING
    try:
        return pyrage.x25519.Recipient.from_str(value)
    except Exception:  # pyrage raises its own error types for a malformed key
        raise RECIPIENT_MISSING from None


def app_version() -> str:
    """Version of the running image, if the deployment sets APP_VERSION; 'unknown' otherwise."""
    return os.getenv('APP_VERSION') or 'unknown'


@dataclass
class Export:
    document: dict
    plaintext: bytes

    @property
    def manifest(self) -> dict:
        return self.document['manifest']


# ------------------------------------------------------------------ reading the snapshot
_PG_COLUMN_TYPES = """
    SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a
     WHERE a.attrelid = to_regclass(:table) AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"""

_PG_SEQUENCES = """
    SELECT s.sequencename, s.start_value, s.last_value, t.relname AS table_name, a.attname AS column_name,
           has_sequence_privilege(c.oid, 'SELECT') OR has_sequence_privilege(c.oid, 'USAGE') AS readable
      FROM pg_sequences s
      JOIN pg_class c ON c.relname = s.sequencename AND c.relnamespace = 'public'::regnamespace AND c.relkind = 'S'
      LEFT JOIN pg_depend d ON d.classid = 'pg_class'::regclass AND d.objid = c.oid
                           AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
      LEFT JOIN pg_class t ON t.oid = d.refobjid
      LEFT JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
     WHERE s.schemaname = 'public'
     ORDER BY s.sequencename"""


def _read_table(conn, name: str) -> tuple[list[dict], list[dict], list[str]]:
    """(rows in canonical form ordered by primary key, column descriptions, primary key)."""
    table = Table(name, MetaData(), autoload_with=conn)
    primary_key = [column.name for column in table.primary_key.columns]
    if not primary_key:
        raise BackupExportError(500, 'BACKUP_SCHEMA_UNEXPECTED', 'Una tabla no tiene clave primaria: no se puede exportar de forma determinista.')
    if conn.dialect.name == 'postgresql':
        types = dict(conn.execute(text(_PG_COLUMN_TYPES), {'table': f'public.{name}'}).all())
    else:
        types = {column.name: str(column.type) for column in table.columns}
    columns = [{'name': column.name, 'type': types[column.name], 'nullable': bool(column.nullable)} for column in table.columns]
    result = conn.execute(select(table).order_by(*(table.c[key] for key in primary_key)))
    rows = [{key: canonical_value(value) for key, value in row._mapping.items()} for row in result]
    return rows, columns, primary_key


def _read_sequences(conn, row_counts: dict) -> list[dict]:
    if conn.dialect.name != 'postgresql':
        return []  # SQLite (unit tests) has no sequences
    sequences = []
    for name, start, last, table, column, readable in conn.execute(text(_PG_SEQUENCES)).all():
        if not readable or (last is None and row_counts.get(table, 0) > 0):
            log.error('Backup export refused: sequence %s is not readable by the application role (table %s, %s rows)',
                      name, table, row_counts.get(table))
            raise BackupExportError(500, 'BACKUP_SEQUENCE_UNREADABLE',
                                    'La exportación se ha cancelado: el rol de la aplicación no puede leer el estado de una secuencia. '
                                    'No se ha generado ningún archivo. Revise los permisos (ops/roles/grants.sql).')
        sequences.append({'name': name, 'table': table, 'column': column, 'start_value': start,
                          'is_called': last is not None, 'last_value': last if last is not None else start})
    return sequences


def _check_tables(conn) -> None:
    present = set(inspect(conn).get_table_names()) - set(NOT_EXPORTED_AS_DATA)
    if present != set(EXPORT_TABLES):
        log.error('Backup export refused: tables not exported %s, expected tables missing %s',
                  sorted(present - set(EXPORT_TABLES)), sorted(set(EXPORT_TABLES) - present))
        raise BackupExportError(500, 'BACKUP_SCHEMA_UNEXPECTED',
                                'La exportación se ha cancelado: el esquema tiene tablas distintas de las que sabe exportar. '
                                'No se ha generado ningún archivo.')


def _alembic_revision(conn):
    if 'alembic_version' not in inspect(conn).get_table_names():
        if conn.dialect.name == 'postgresql':
            raise BackupExportError(500, 'BACKUP_SCHEMA_UNEXPECTED', 'La base de datos no tiene revisión de Alembic.')
        return None  # SQLite unit-test schema (create_all)
    return conn.execute(text('SELECT version_num FROM alembic_version')).scalar()


def build_export(db: Session) -> Export:
    """Reads the whole snapshot in one read-only transaction and builds the v2 document."""
    postgresql = db.get_bind().dialect.name == 'postgresql'
    try:
        conn = db.connection()
        if postgresql:
            # First statement of the transaction: the snapshot and the READ ONLY mode apply to
            # every query below, and to this transaction only.
            conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            isolation = conn.execute(text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")).one()
            if tuple(isolation) != ('repeatable read', 'on'):
                raise BackupExportError(500, 'BACKUP_SNAPSHOT_FAILED', 'No se ha podido abrir una instantánea de solo lectura.')
            isolation_label = 'REPEATABLE READ, READ ONLY'
        else:
            isolation_label = 'SQLite: una sola transacción'
        exported_at = now_utc()
        _check_tables(conn)
        revision = _alembic_revision(conn)
        tables, table_manifest = {}, {}
        for name in EXPORT_TABLES:
            rows, columns, primary_key = _read_table(conn, name)
            tables[name] = rows
            table_manifest[name] = {'row_count': len(rows), 'columns': columns, 'primary_key': primary_key, 'sha256': sha256_of(rows)}
        sequences = _read_sequences(conn, {name: entry['row_count'] for name, entry in table_manifest.items()})
    finally:
        db.rollback()  # read-only: nothing to keep; ends the snapshot
    manifest = {
        'format': FORMAT, 'format_version': FORMAT_VERSION, 'alembic_revision': revision, 'app_version': app_version(),
        'exported_at': exported_at.strftime('%Y-%m-%dT%H:%M:%SZ'), 'timezone': TIMEZONE, 'isolation': isolation_label,
        'complete': True, 'contains_credentials': True,  # teachers.password_hash is included (D-22 a)
        'table_order': list(EXPORT_TABLES), 'tables': table_manifest,
        'sha256': global_sha256(revision, sequences, {name: entry['sha256'] for name, entry in table_manifest.items()}),
    }
    document = {'manifest': manifest, 'tables': tables, 'sequences': sequences}
    return Export(document=document, plaintext=canonical_dumps(document))


def encrypt(plaintext: bytes, recipient: pyrage.x25519.Recipient) -> bytes:
    return pyrage.encrypt(plaintext, [recipient])


def filename(manifest: dict) -> str:
    stamp = manifest['exported_at'].replace('-', '').replace(':', '')  # 20261219T130000Z
    return f"sustituye-backup-v2-{stamp}-{manifest['alembic_revision'] or 'sin-revision'}.json.age"


def record_export(db: Session, user: dict) -> int:
    """The operation BACKUP_EXPORT (design 8.6), committed on its own. Returns its id."""
    operation = Recorder(db, 'BACKUP_EXPORT', actor_of(user)).id
    db.commit()
    return operation


def log_export(user: dict, manifest: dict, size: int, operation: int) -> None:
    """The line of the application log. Internal ids, counts and hashes only: no personal data."""
    who = f"teacher:{user['teacher_id']}" if user.get('teacher_id') is not None else str(user.get('role') or 'unknown')
    counts = ','.join(f"{name}={entry['row_count']}" for name, entry in manifest['tables'].items())
    log.info('BACKUP_EXPORT operation=%d user=%s revision=%s rows=%s sha256=%s bytes=%d', operation, who, manifest['alembic_revision'], counts, manifest['sha256'], size)

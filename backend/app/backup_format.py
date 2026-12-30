"""Backup format v2: constants and the CANONICAL FORM the hashes depend on (design v3.1, 8.3).

Standard library only, so the offline verifier (scripts/verify_backup.py) uses exactly the
same rules as the export (app/backup_v2.py) without a database or the web application.

Canonical form
--------------
* A row is a JSON object ``{column: value}`` with ALL the columns of its table. A table is the
  list of its rows ordered by primary key (as PostgreSQL orders them).
* Serialisation: ``json.dumps(sort_keys=True, separators=(',', ':'), ensure_ascii=False,
  allow_nan=False)`` encoded as UTF-8. Keys sorted, no spaces, no escaping of non-ASCII text.
* Values (``canonical_value``):
  - None, bool, int and str: as JSON;
  - finite float: JSON number (Python's shortest round-trip representation);
  - NaN / Infinity / -Infinity: ``{"$float": "NaN" | "Infinity" | "-Infinity"}``;
  - Decimal: ``{"$decimal": str(value)}`` (keeps the scale the database returned);
  - bytes / bytearray / memoryview: ``{"$bytes": base64}``;
  - date: ``"YYYY-MM-DD"``;
  - time: ``"HH:MM:SS.ffffff"`` (``+HH:MM`` appended only for a time with zone);
  - datetime WITH zone (timestamptz): converted to UTC, ``"YYYY-MM-DDTHH:MM:SS.ffffffZ"``;
  - datetime without zone: ``"YYYY-MM-DDTHH:MM:SS.ffffff"``;
  - dict / list (jsonb): the same rules, recursively (keys sorted by the serialisation).
  Microseconds are always written, so one instant has exactly one text.
* ``sha256`` of a table = SHA-256 (hex) of the canonical serialisation of its row list.
* Global ``sha256`` = SHA-256 of the canonical serialisation of
  ``{"alembic_revision": ..., "sequences": [...], "tables": {name: table sha256}}``.
  ``exported_at`` and the rest of the manifest are left out on purpose: two exports of the
  same data give the same global hash (test B-02).
"""
import base64
import hashlib
import json
import math
from datetime import date, datetime, time, timezone
from decimal import Decimal

FORMAT = 'sustituye-backup'
FORMAT_VERSION = 2
TIMEZONE = 'Europe/Madrid'

# The 17 application tables (design 1.3; scheduler_runs since revision 016, school_closures since
# 017). Parents before children. The export refuses to run if the database has a table
# that is not listed here (or lacks one): a new table must be added deliberately.
EXPORT_TABLES = (
    'teachers', 'timeslots', 'class_groups', 'classrooms', 'academic_years', 'operations',
    'availability', 'assignment_statistics', 'absences', 'hallway_posts', 'email_logs',
    'record_changes', 'duty_assignments', 'load_adjustments', 'idempotency_keys', 'scheduler_runs',
    'school_closures',
)
# Number of the revision that added each table later than the first v2 export.
ADDED_IN = {'idempotency_keys': 12, 'scheduler_runs': 16, 'school_closures': 17}
NOT_EXPORTED_AS_DATA = ('alembic_version',)  # its value is the manifest's alembic_revision


def tables_at(revision) -> tuple[str, ...]:
    """The tables a file exported at ``revision`` must have, so that older copies stay verifiable.
    An unknown revision is held to the current ones."""
    number = int(revision[:3]) if isinstance(revision, str) and revision[:3].isdigit() else max(ADDED_IN.values())
    return tuple(name for name in EXPORT_TABLES if ADDED_IN.get(name, 0) <= number)


def canonical_value(value):
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isfinite(value): return value
        return {'$float': 'NaN' if math.isnan(value) else ('Infinity' if value > 0 else '-Infinity')}
    if isinstance(value, Decimal):
        return {'$decimal': str(value)}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {'$bytes': base64.b64encode(bytes(value)).decode('ascii')}
    if isinstance(value, datetime):  # before date: datetime is a subclass of date
        if value.tzinfo is not None and value.utcoffset() is not None:
            return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        return value.strftime('%Y-%m-%dT%H:%M:%S.%f')
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat(timespec='microseconds')
    if isinstance(value, dict):
        return {str(key): canonical_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonical_value(item) for item in value]
    raise TypeError(f'no canonical form for values of type {type(value).__name__}')


def canonical_dumps(document) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')


def sha256_of(document) -> str:
    return hashlib.sha256(canonical_dumps(document)).hexdigest()


def global_sha256(alembic_revision, sequences, table_hashes: dict) -> str:
    return sha256_of({'alembic_revision': alembic_revision, 'sequences': sequences, 'tables': table_hashes})

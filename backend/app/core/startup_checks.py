"""Startup self-check of the API (design v3, 6.7 and 9.1; Phase 1C.0a).

The API never migrates nor seeds when it starts. Before serving any request it checks
the database it was given and REFUSES TO START (uvicorn exits with a non-zero code) when:

1. ``alembic_version`` is not exactly the revision this image was built for.
2. The connecting role is a superuser, has CREATEROLE / CREATEDB / BYPASSRLS /
   REPLICATION, or is a member of any other role (the application role inherits nothing).
3. The role owns (or is a member of the owner of) the database, the ``public`` schema or
   any table, view, sequence or function in ``public``: an owner can disable triggers,
   alter or drop the protected tables.
4. The role holds TRUNCATE, TRIGGER or REFERENCES on any table in ``public``, CREATE on
   the ``public`` schema, or CREATE / TEMPORARY on the database (design 6.3).
6. ``session_replication_role`` is not ``origin`` (triggers would not fire).
7. Only with SUSTITUYE_ENV=production: ``JWT_SECRET`` is missing, is one of the public
   placeholders of this repository or is shorter than 32 characters (D-JWT): anyone could
   sign administrator tokens.

Check 5 of 6.7 (UPDATE privilege on the projected columns) belongs to the final 1C
privilege model and is deferred to Phase 1C.2, together with the withdrawal of the
transitional grants (ops/roles/grants_1c0.sql).

Checks 1 to 6 run for EVERY PostgreSQL connection, whatever SUSTITUYE_ENV says (stricter
than 6.7, which only required them in production): a developer runs the API with the
application role too. SQLite (unit tests, local experiments) has no roles and is only
accepted outside production.

Messages never contain the connection URL nor any credential: only the database and role
names and the codes of what failed. Check 7 names the rule, never the value.
"""
from __future__ import annotations

import logging
import os

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

# The schema revision this code was written for. tests/test_startup_checks.py asserts it
# equals the head of alembic/versions, so it cannot drift from the shipped migrations.
EXPECTED_ALEMBIC_REVISION = '015_projection_and_ledgers'
PRODUCTION = 'production'

# Values published in this repository, so never secret: the fallback of app/auth.py, the
# default of docker-compose.yml and the placeholder of .env.example. The last two are 32
# characters or longer, so the length rule alone would accept them.
KNOWN_JWT_SECRETS = frozenset({'unsafe-development-secret', 'change-this-secret-in-production',
                               'replace-with-a-long-random-secret'})
MIN_JWT_SECRET_LENGTH = 32

log = logging.getLogger('sustituye.startup')


class StartupCheckError(RuntimeError):
    """The API must not start. The message is safe to log (no credentials)."""


def _environment() -> str:
    return os.getenv('SUSTITUYE_ENV', '').strip().lower()


def _secret_problems() -> list[str]:
    """Check 7 (production only). Reports the first rule that fails, never the value."""
    if _environment() != PRODUCTION: return []
    secret = os.getenv('JWT_SECRET', '').strip()
    if not secret:
        rule = 'no está definido o está vacío'
    elif secret.lower() in KNOWN_JWT_SECRETS:
        rule = 'es un valor de ejemplo publicado en el repositorio'
    elif len(secret) < MIN_JWT_SECRET_LENGTH:
        rule = f'tiene menos de {MIN_JWT_SECRET_LENGTH} caracteres'
    else:
        return []
    return [f'[7] JWT_SECRET {rule}. Con SUSTITUYE_ENV=production hace falta un secreto propio, aleatorio y de al menos '
            f'{MIN_JWT_SECRET_LENGTH} caracteres (README, «Seguridad»).']


def _revision_problems(connection) -> list[str]:
    try:
        versions = [row[0] for row in connection.execute(text('SELECT version_num FROM alembic_version'))]
    except SQLAlchemyError as error:
        code = getattr(getattr(error, 'orig', None), 'sqlstate', None) or type(error).__name__
        return [f'[1] No se puede leer alembic_version (código {code}). La base no está migrada o el rol no puede leerla.']
    if versions != [EXPECTED_ALEMBIC_REVISION]:
        found = ', '.join(versions) or 'ninguna'
        return [f'[1] La base está en la revisión {found} y esta versión de la API necesita exactamente '
                f'{EXPECTED_ALEMBIC_REVISION}. La API no migra al arrancar: ejecute las migraciones con el servicio '
                f'«migrate» (rol de migraciones) o use la imagen correspondiente.']
    return []


ROLE_SQL = """
SELECT r.rolname, r.rolsuper, r.rolcreaterole, r.rolcreatedb, r.rolbypassrls, r.rolreplication,
       ARRAY(SELECT g.rolname FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
             WHERE m.member = r.oid ORDER BY g.rolname) AS member_of
FROM pg_roles r WHERE r.rolname = current_user
"""

OWNERSHIP_SQL = """
SELECT 'base de datos ' || d.datname FROM pg_database d
 WHERE d.datname = current_database() AND pg_has_role(current_user, d.datdba, 'MEMBER')
UNION ALL
SELECT 'esquema public' FROM pg_namespace n
 WHERE n.nspname = 'public' AND pg_has_role(current_user, n.nspowner, 'MEMBER')
UNION ALL
SELECT CASE c.relkind WHEN 'S' THEN 'secuencia ' WHEN 'v' THEN 'vista ' WHEN 'm' THEN 'vista ' ELSE 'tabla ' END || c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f') AND pg_has_role(current_user, c.relowner, 'MEMBER')
UNION ALL
SELECT 'función ' || p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'public' AND pg_has_role(current_user, p.proowner, 'MEMBER')
ORDER BY 1
"""

PRIVILEGE_SQL = """
SELECT c.relname || ': ' || concat_ws(', ',
         CASE WHEN has_table_privilege(c.oid, 'TRUNCATE') THEN 'TRUNCATE' END,
         CASE WHEN has_table_privilege(c.oid, 'TRIGGER') THEN 'TRIGGER' END,
         CASE WHEN has_table_privilege(c.oid, 'REFERENCES') THEN 'REFERENCES' END)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
   AND (has_table_privilege(c.oid, 'TRUNCATE') OR has_table_privilege(c.oid, 'TRIGGER') OR has_table_privilege(c.oid, 'REFERENCES'))
UNION ALL
SELECT 'esquema public: CREATE' WHERE has_schema_privilege('public', 'CREATE')
UNION ALL
SELECT 'base de datos: CREATE' WHERE has_database_privilege(current_database(), 'CREATE')
UNION ALL
SELECT 'base de datos: TEMPORARY' WHERE has_database_privilege(current_database(), 'TEMPORARY')
ORDER BY 1
"""


def _role_problems(connection) -> list[str]:
    problems = []
    role = connection.execute(text(ROLE_SQL)).one()
    attributes = [name for name, flag in (('SUPERUSER', role.rolsuper), ('CREATEROLE', role.rolcreaterole),
                                          ('CREATEDB', role.rolcreatedb), ('BYPASSRLS', role.rolbypassrls),
                                          ('REPLICATION', role.rolreplication)) if flag]
    if attributes:
        problems.append(f'[2] El rol {role.rolname} tiene atributos incompatibles con el rol de aplicación: {", ".join(attributes)}.')
    if role.member_of:
        problems.append(f'[2] El rol {role.rolname} es miembro de otros roles ({", ".join(role.member_of)}); '
                        'el rol de aplicación no debe heredar privilegios de ningún otro.')
    owned = [row[0] for row in connection.execute(text(OWNERSHIP_SQL))]
    if owned:
        sample = ', '.join(owned[:10]) + (f' y {len(owned) - 10} más' if len(owned) > 10 else '')
        problems.append(f'[3] El rol {role.rolname} es propietario (o miembro del propietario) de: {sample}. '
                        'El propietario puede desactivar triggers o alterar las tablas protegidas.')
    privileges = [row[0] for row in connection.execute(text(PRIVILEGE_SQL))]
    if privileges:
        sample = '; '.join(privileges[:10]) + (f' y {len(privileges) - 10} más' if len(privileges) > 10 else '')
        problems.append(f'[4] El rol {role.rolname} tiene privilegios que el rol de aplicación no debe tener: {sample}.')
    replication_role = connection.execute(text("SELECT current_setting('session_replication_role')")).scalar_one()
    if replication_role != 'origin':
        problems.append(f'[6] session_replication_role = {replication_role}: los triggers de protección no se ejecutarían.')
    return problems


def collect_problems(engine: Engine) -> list[str]:
    """Runs every check (read-only, rolled back) and returns the problems found."""
    problems = _secret_problems()
    if engine.dialect.name != 'postgresql':
        if _environment() == PRODUCTION:
            problems.append(f'[0] SUSTITUYE_ENV=production exige PostgreSQL; la conexión configurada es {engine.dialect.name}.')
        return problems
    try:
        # Separate connections: a failed statement (e.g. missing alembic_version) must not
        # abort the transaction the other checks run in.
        with engine.connect() as connection:
            problems += _revision_problems(connection)
            connection.rollback()
        with engine.connect() as connection:
            problems += _role_problems(connection)
            connection.rollback()
    except SQLAlchemyError as error:
        code = getattr(getattr(error, 'orig', None), 'sqlstate', None) or type(error).__name__
        problems.append(f'[0] No se puede conectar o consultar la base de datos (código {code}). Revise DATABASE_URL.')
    return problems


def enforce(engine: Engine) -> None:
    """Called at API startup. Raises StartupCheckError (the API does not start)."""
    problems = collect_problems(engine)
    if problems:
        raise StartupCheckError('La API no arranca: la configuración, la base de datos o el rol de conexión no cumplen '
                                'las condiciones de seguridad (diseño 1C, 6.7).\n  ' + '\n  '.join(problems))
    if engine.dialect.name == 'postgresql':
        log.info('Startup checks passed (revision %s, application role).', EXPECTED_ALEMBIC_REVISION)
    else:
        log.warning('Startup checks skipped: %s database outside production (no roles to check).', engine.dialect.name)

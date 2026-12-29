# Restaurar una copia de la base de datos

Cómo restaurar un volcado de `pg_dump` (formato *custom*) en una base **nueva**. Nunca se restaura
encima de la base actual: se conserva para poder analizarla o volver a ella.

La prueba `backend/tests/integration/test_restore_pg.py` sigue los pasos 1 a 6 con los programas y
los roles reales.

**Antes de empezar**

- Restaurar en el servidor de producción o cambiar la base que usa la aplicación exige autorización
  expresa y un corte comunicado al centro. Haz primero el ensayo (apartado «Ensayo»).
- El volcado contiene datos personales y *hashes* de contraseñas. No lo dejes en el repositorio,
  ni lo envíes por correo, ni lo copies a la nube.
- Hace falta PostgreSQL 16 y programas cliente (`psql`, `pg_restore`) de esa versión.
- Este procedimiento es para volcados en la revisión `012_idempotency_keys` o posterior. Para los
  anteriores, lee «Volcados antiguos».

## Roles

| Rol | Qué hace aquí |
|---|---|
| Superusuario | Crea la base y aplica `create_roles.sql`. Nada más |
| `sustituye_migrator` | Restaura, queda como propietario de todo y concede los permisos |
| `sustituye_diag` | Pasa `history_check` |
| `sustituye_app` | La usa la API; con él se pasa la autocomprobación de arranque |

## Preparación

Las órdenes son para `bash`, desde la raíz del repositorio. Cambia los valores entre `<>`.

```bash
export PGHOST=<servidor> PGPORT=<puerto>
NUEVA=<base nueva>                # por ejemplo, substitutions_r<fecha>
VOLCADO=<ruta del volcado>
```

No pongas contraseñas en las órdenes ni en las URL. `psql` y `pg_restore` la piden, o la leen de un
archivo de contraseñas de PostgreSQL (`PGPASSFILE`) que solo pueda leer el operador. Las
herramientas de Python de este documento también usan ese archivo si la URL no lleva contraseña.

Comprueba que el volcado es el que esperas antes de usarlo:

```bash
sha256sum "$VOLCADO"              # debe coincidir con la huella anotada en el acta de la copia
pg_restore --list "$VOLCADO"      # debe poder leerse
```

## Procedimiento

Si un paso falla, **no sigas con el siguiente**: mira «Si algo falla».

**1. Crear la base nueva** (superusuario)

```bash
psql -v ON_ERROR_STOP=1 -U <superusuario> -d postgres \
  -c "CREATE DATABASE \"$NUEVA\" OWNER sustituye_migrator"
```

**2. Roles y permisos de base** (superusuario), **justo después de crearla**

```bash
psql -v ON_ERROR_STOP=1 -U <superusuario> -d "$NUEVA" -f ops/roles/create_roles.sql
```

Hace falta en **cada** base nueva, aunque los roles ya existan: PostgreSQL permite a cualquiera
crear objetos temporales en una base recién creada, y la API se niega a arrancar así
(comprobación `[4]`). El script puede repetirse sin daño y no cambia contraseñas. En un servidor
nuevo, donde los roles se crean ahora, fija además sus contraseñas con `\password`.

**3. Restaurar** (`sustituye_migrator`)

```bash
pg_restore -U sustituye_migrator -d "$NUEVA" \
  --no-owner --no-privileges --single-transaction --exit-on-error "$VOLCADO"
```

Entra entera o no entra nada. Los *triggers* se crean después de cargar las filas, así que el
historial se restaura tal como estaba, incluidas las anomalías antiguas.

**4. Propiedad del esquema** (`sustituye_migrator`)

```bash
psql -v ON_ERROR_STOP=1 -U sustituye_migrator -d "$NUEVA" \
  -c 'ALTER SCHEMA public OWNER TO sustituye_migrator'
```

`--no-owner` no restaura el propietario del esquema, que queda en `pg_database_owner`. Sin este
paso, el preflight bloquea con `E-03`.

**5. Permisos de la aplicación y del diagnóstico** (`sustituye_migrator`)

```bash
psql -v ON_ERROR_STOP=1 -U sustituye_migrator -d "$NUEVA" -f ops/roles/grants.sql
```

`--no-privileges` no restaura permisos. Sin este paso la API no puede leer nada. No lo resuelvas
conectando la API con otro rol.

**6. Comprobar**

Todas las comprobaciones son de solo lectura.

```bash
cd backend
BASE="$PGHOST:$PGPORT/$NUEVA"

# a) Revisión: debe ser la que necesita la versión de la API que se va a arrancar
psql -At -U sustituye_diag -d "$NUEVA" -c 'SELECT version_num FROM alembic_version'

# b) Historial: salida 0, sin INTEGRITY FAILURES
DATABASE_URL="postgresql+psycopg://sustituye_diag@$BASE" python -m app.history_check

# c) Autocomprobación de arranque con el rol de la aplicación: salida 0 y sin mensajes
DATABASE_URL="postgresql+psycopg://sustituye_app@$BASE" \
  python -c "from app.database import engine; from app.core.startup_checks import collect_problems; problems = collect_problems(engine); print(*problems, sep='\n'); raise SystemExit(bool(problems))"

# d) Preflight POST (solo en el ensayo: ver más abajo)
PREFLIGHT_DATABASE_URL="postgresql+psycopg://sustituye_migrator@$BASE" \
PREFLIGHT_APP_DATABASE_URL="postgresql+psycopg://sustituye_app@$BASE" \
  python -m scripts.preflight_migration --phase POST --output-dir <carpeta>
```

Compara también el número de filas de cada tabla con el acta de la copia.

**7. Usar la base restaurada** (solo con autorización expresa)

1. Detén `web`, `api` y `sync`.
2. Cambia el nombre de la base en `APP_DATABASE_URL` y en la URL de `.env.migrator`. Si hay tareas
   de copia de seguridad, también en ellas: si no, seguirían copiando la base antigua.
3. Arranca la imagen que corresponda a la revisión del punto 6a. La API repite al arrancar la
   autocomprobación y no arranca si algo no cuadra. No migra por su cuenta.
4. **No borres la base anterior.** Todo lo registrado después de la copia solo está en ella.

## Ensayo

Antes de restaurar de verdad, restaura **el mismo volcado** en una base desechable de este equipo,
con los mismos pasos. Es donde se pasa el preflight: solo admite bases locales cuyo nombre termine
en `_rehearsal` o `_test`, y con cualquier otra sale con código 4 sin conectarse.

En la base definitiva, en lugar del preflight, comprueba al menos los propietarios. Esta consulta
no debe devolver ninguna fila:

```sql
SELECT 'schema public' WHERE (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public') <> 'sustituye_migrator'
UNION ALL
SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'S')
   AND pg_get_userbyid(relowner) <> 'sustituye_migrator';
```

### Cómo leer el resultado del preflight

- **0**: correcto.
- **2 con `E-03`**: falta el paso 4, o algún objeto no es del rol de migraciones.
- **2 con `E-14`**: falta el paso 2 o el 5; el informe dice qué comprobación falla.
- **2 con `E-16`, y solo eso**: hay registros sin procedencia. Es lo esperable si la copia se hizo
  **después** de que la API actual empezara a trabajar sobre el esquema nuevo, porque todavía no
  rellena ese dato. No indica que la restauración esté mal; anótalo en el acta.
- **2 con `E-01`**: la copia es de otra revisión. Mira «Volcados antiguos».

## Si algo falla

| Dónde | Qué hacer |
|---|---|
| Huella distinta o `--list` falla | No uses ese volcado. Vuelve a copiarlo desde el origen o usa otro |
| Pasos 1 y 2 | Corrige la causa y repite. `create_roles.sql` puede repetirse |
| Paso 3 | La base queda vacía. Corrige la causa y repite el paso 3 |
| Paso 4 | Comprueba que la base se creó con `OWNER sustituye_migrator` (paso 1) |
| Paso 5 | Va en una transacción: corrige la causa y repítelo |
| Recuentos distintos | No uses la base restaurada. Conserva el volcado y averigua la diferencia |
| `history_check` con `INTEGRITY FAILURES` | No uses la base. No corrijas datos a mano: conserva la salida y consulta |
| `history_check` con `DRIFT` | Los contadores congelados (`assignment_statistics`) no son los de la migración: algo escribió en esa tabla. Compáralo con la base original: debe ser igual |
| `history_check` con `privileges of sustituye_app` | Falta el paso 5 o hay un permiso añadido a mano: repite el paso 5 |
| `history_check` con `LEGACY ANOMALIES` | Informativo: anomalías antiguas que se conservan |
| Autocomprobación de arranque | El mensaje dice qué falta. `[1]` revisión o permisos (pasos 3 y 5); `[2]` atributos del rol (paso 2); `[3]` la URL usa un rol propietario; `[4]` y `[5]` permisos de más o de menos (pasos 2 y 5) |

Mientras no se complete el paso 7, la aplicación sigue con la base de siempre: abandonar la
restauración no tiene efecto sobre el servicio.

## Volcados antiguos

`grants.sql` necesita la revisión 015 o posterior, y la API actual exige exactamente la suya.

- **Copia de la revisión 012:** pasos 1 a 4, migrar (`alembic upgrade head` con `sustituye_migrator`
  sobre la base nueva) y seguir en el paso 5.
- **Copia anterior al historial (007 u 008):** pasos 1 a 4 y, antes de migrar, el preflight en fase
  `PRE` sobre el ensayo (README, «Preflight y diagnóstico»). Si el resultado lo permite, migrar y
  seguir en el paso 5. Todo lo restaurado quedará marcado como histórico.
- En los dos casos se pierde lo registrado después de la copia.
- Las copias **JSON** de la interfaz no siguen este procedimiento y no contienen el historial: no
  sustituyen a un volcado.

## Pendiente de decidir

Este documento no da por hecha ninguna de estas decisiones:

- **Cifrado de los volcados** (Q1): herramienta, quién guarda la clave y dónde. Cuando se decida,
  habrá un paso previo de descifrado, y otro para eliminar de forma segura la copia en claro.
- **Política de copias** (Q2): cada cuánto se hacen, cuántas se conservan, dónde, cuándo se borran
  y cada cuánto se ensaya la restauración.

# Fase 1B — Ensayo con datos reales, roles de base de datos y restricciones heredadas

Documento de referencia para validar las migraciones `009_history_schema` y
`010_history_backfill` antes de la Fase 1C. Nada de lo aquí descrito se ejecuta sobre
producción salvo la obtención de la copia (paso 1), que es de **solo lectura**.

---

## 1. Ensayo de migración sobre una copia de producción

La aplicación desplegada está en **otro ordenador**. El ensayo se hace en dos sitios:

- **Servidor remoto** (lo ejecuta su administrador): solo lectura. Un manifiesto de recuentos y
  un volcado `pg_dump -Fc`. No se migra, no se para nada, no se escribe en el contenedor.
- **Equipo del ensayo** (este repositorio): restauración en la base aislada de
  `docker-compose.rehearsal.yml` y `python -m app.history_rehearsal`.

El procedimiento completo se validó de extremo a extremo con datos **sintéticos** (un
contenedor de pruebas haciendo de servidor, en revisión 007): manifiesto, volcado por `cmd`,
huella, restauración, comparación del manifiesto (0 diferencias) y ensayo (correcto). Eso
prueba los comandos, no los datos reales.

### 1.1 Valores conocidos y valores que debe confirmar el administrador remoto

| Dato | Valor según el repositorio | Estado |
|---|---|---|
| Motor | PostgreSQL en Docker, servicio `db` de `docker-compose.yml`, imagen `postgres:16-alpine` | Confirmar con el manifiesto (`server_version`) |
| Base de datos / usuario | `substitutions` / `substitutions` (fijos en `docker-compose.yml`, no vienen de `.env`) | Confirmar con el paso R1 |
| Acceso | El servicio `db` **no publica puertos**: solo es accesible con `docker compose exec` en el propio servidor. No hay conexión remota posible ni necesaria. | — |
| Carpeta del despliegue | Donde esté el `docker-compose.yml` en el servidor | **Pendiente: la indica el administrador** |
| Nombre del contenedor | Depende del nombre de esa carpeta; no hace falta: `docker compose exec` usa el nombre del servicio | — |
| Sistema operativo del servidor | No consta en el repositorio (los scripts de `sync/` son PowerShell, lo que sugiere Windows, sin confirmar) | **Pendiente** |
| Versión de Docker Compose | El README exige Compose v2 (`docker compose`) | **Pendiente** (`docker compose version`) |
| Revisión Alembic desplegada | Probablemente `007_email_logs` (la Fase 0 no está desplegada) | Confirmar con el manifiesto |
| Versión del código desplegado | — | **Pendiente**: `git log -1 --oneline` en el servidor si es un clon |

Compatibilidad: `pg_dump` se ejecuta **dentro** del contenedor de producción, así que su
versión es la del servidor; el entorno de ensayo usa `postgres:16-alpine` y su `pg_restore`
16 restaura volcados de cualquier 16.x. Si el manifiesto mostrara una versión mayor distinta
de 16, hay que cambiar la imagen de `docker-compose.rehearsal.yml` a esa versión antes de
restaurar (un `pg_restore` más antiguo que el volcado no lo lee).

### 1.2 Comandos para el administrador remoto (solo lectura)

En una consola **en la carpeta del despliegue** (la que contiene `docker-compose.yml`).
Todos los comandos leen; ninguno modifica la base, el volumen, los contenedores ni los
backups existentes. El volcado se escribe en una carpeta nueva y aparte.

**R1. Comprobaciones previas**

```powershell
docker compose version
docker compose ps db
docker compose exec -T db sh -c 'echo "user=$POSTGRES_USER db=$POSTGRES_DB"'
```

Si `user`/`db` no fueran `substitutions`, usar los valores mostrados en todos los comandos
siguientes.

**R2. Manifiesto** (sesión forzada a solo lectura; sirve para comprobar después la copia)

PowerShell (Windows):

```powershell
$dest = "C:\SustituyeEnsayo"            # carpeta NUEVA, fuera del despliegue y de otros backups
New-Item -ItemType Directory -Force $dest | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmm'
$sql = "SELECT 'server_version', current_setting('server_version') UNION ALL SELECT 'alembic_version', version_num FROM alembic_version UNION ALL SELECT 'teachers', count(*)::text FROM teachers UNION ALL SELECT 'timeslots', count(*)::text FROM timeslots UNION ALL SELECT 'availability', count(*)::text FROM availability UNION ALL SELECT 'assignment_statistics', count(*)::text FROM assignment_statistics UNION ALL SELECT 'statistics_total', coalesce(sum(assignment_count),0)::text FROM assignment_statistics UNION ALL SELECT 'absences', count(*)::text FROM absences UNION ALL SELECT 'absences_dates', coalesce(min(date)::text,'-') || ' .. ' || coalesce(max(date)::text,'-') FROM absences UNION ALL SELECT 'hallway_duties', count(*)::text FROM hallway_duties UNION ALL SELECT 'email_logs', count(*)::text FROM email_logs"
docker compose exec -T -e PGOPTIONS="-c default_transaction_read_only=on" db `
  psql -U substitutions -d substitutions -v ON_ERROR_STOP=1 -At -F " = " -c $sql | Tee-Object "$dest\manifiesto-$stamp.txt"
```

**R3. Volcado consistente** (`pg_dump` usa una única instantánea; no bloquea la aplicación)

PowerShell (Windows) — la redirección se hace con `cmd`, porque la de Windows PowerShell 5.1
corrompe datos binarios:

```powershell
cmd /c "docker compose exec -T db pg_dump -U substitutions -d substitutions --format=custom --no-owner --no-privileges > ""$dest\sustituye-$stamp.dump"""
if ($LASTEXITCODE -ne 0) { throw "pg_dump ha fallado: no usar el archivo" }
(Get-FileHash "$dest\sustituye-$stamp.dump" -Algorithm SHA256).Hash | Set-Content "$dest\sustituye-$stamp.dump.sha256"
Get-ChildItem $dest
```

Linux/macOS (bash), equivalente:

```bash
dest="$HOME/sustituye-ensayo"; mkdir -p "$dest"; stamp=$(date +%Y%m%d-%H%M)
sql=$(cat <<'SQL'
SELECT 'server_version', current_setting('server_version') UNION ALL SELECT 'alembic_version', version_num FROM alembic_version UNION ALL SELECT 'teachers', count(*)::text FROM teachers UNION ALL SELECT 'timeslots', count(*)::text FROM timeslots UNION ALL SELECT 'availability', count(*)::text FROM availability UNION ALL SELECT 'assignment_statistics', count(*)::text FROM assignment_statistics UNION ALL SELECT 'statistics_total', coalesce(sum(assignment_count),0)::text FROM assignment_statistics UNION ALL SELECT 'absences', count(*)::text FROM absences UNION ALL SELECT 'absences_dates', coalesce(min(date)::text,'-') || ' .. ' || coalesce(max(date)::text,'-') FROM absences UNION ALL SELECT 'hallway_duties', count(*)::text FROM hallway_duties UNION ALL SELECT 'email_logs', count(*)::text FROM email_logs
SQL
)
docker compose exec -T -e PGOPTIONS='-c default_transaction_read_only=on' db \
  psql -U substitutions -d substitutions -v ON_ERROR_STOP=1 -At -F ' = ' -c "$sql" | tee "$dest/manifiesto-$stamp.txt"
docker compose exec -T db pg_dump -U substitutions -d substitutions --format=custom --no-owner --no-privileges \
  > "$dest/sustituye-$stamp.dump" || echo "pg_dump ha fallado: no usar el archivo"
sha256sum "$dest/sustituye-$stamp.dump" | cut -d' ' -f1 > "$dest/sustituye-$stamp.dump.sha256"
```

El administrador entrega **tres archivos**: `sustituye-<fecha>.dump`, su `.sha256` y
`manifiesto-<fecha>.txt`. Contienen datos personales (nombres y correos del profesorado,
*hashes* de contraseñas): tratarlos como confidenciales.

### 1.3 Transferencia al equipo del ensayo

- Medio a elección del centro: unidad USB cifrada, carpeta compartida de la red interna o
  `scp`. Si sale de la red del centro, comprimir con cifrado (p. ej. 7-Zip AES-256 con
  contraseña enviada por otro canal).
- Destino local: una carpeta **nueva fuera del repositorio** (p. ej. `C:\SustituyeEnsayo`).
  `.gitignore` ignora además `*.dump`, `*.dump.sha256` e `informe-ensayo-*.md` por si se
  copiaran dentro por error.
- Verificar la huella al llegar:

```powershell
$dir = "C:\SustituyeEnsayo"; $dump = Get-ChildItem "$dir\sustituye-*.dump" | Select-Object -First 1
(Get-Content "$($dump.FullName).sha256").Trim() -eq (Get-FileHash $dump.FullName -Algorithm SHA256).Hash   # debe ser True
```

### 1.4 Restauración en la base aislada

Desde la raíz del repositorio, en la misma consola de PowerShell del paso 1.3 (usa `$dir` y `$dump`)
y con la variable `$sql` del paso R2 definida también aquí:

```powershell
docker compose -f docker-compose.rehearsal.yml up -d --wait
# la base de ensayo debe estar vacía (0 tablas) antes de restaurar
docker compose -f docker-compose.rehearsal.yml exec -T rehearsal-db psql -U sustituye -d sustituye_rehearsal -At `
  -c "SELECT current_database(), (SELECT count(*) FROM pg_tables WHERE schemaname='public')"
# se copia el volcado al contenedor (el archivo local no cambia) y se comprueba que se puede leer
docker compose -f docker-compose.rehearsal.yml cp $dump.FullName rehearsal-db:/tmp/copia.dump
docker compose -f docker-compose.rehearsal.yml exec -T rehearsal-db pg_restore --list /tmp/copia.dump | Select-String "TABLE DATA"
# restauración en una sola transacción: o entra entera o no entra nada
docker compose -f docker-compose.rehearsal.yml exec -T rehearsal-db pg_restore -U sustituye -d sustituye_rehearsal `
  --no-owner --no-privileges --exit-on-error --single-transaction /tmp/copia.dump
# mismo manifiesto sobre la copia ($sql del paso R2) y comparación: solo puede diferir la línea
# server_version (versión menor de PostgreSQL 16); cualquier otra diferencia invalida el ensayo
docker compose -f docker-compose.rehearsal.yml exec -T rehearsal-db psql -U sustituye -d sustituye_rehearsal `
  -v ON_ERROR_STOP=1 -At -F " = " -c $sql | Set-Content "$dir\manifiesto-copia.txt"
Compare-Object (Get-Content (Get-ChildItem "$dir\manifiesto-2*.txt")[0]) (Get-Content "$dir\manifiesto-copia.txt")   # vacío = idénticos
```

### 1.5 Ensayo

```powershell
cd backend
python -m app.history_rehearsal `
  --database-url postgresql+psycopg://sustituye:sustituye@localhost:45434/sustituye_rehearsal `
  --report C:\SustituyeEnsayo\informe-ensayo-1b.md
```

Si el administrador solo puede entregar el JSON de Administración → Copia de seguridad →
Exportar, se omite 1.4 (salvo el `up`) y se añade `--load-json C:\SustituyeEnsayo\copia.json`
(la base debe estar vacía; no incluye `email_logs`).

La herramienta hace, en orden:

| Paso | Qué hace |
|---|---|
| Estado inicial | Revisión Alembic (se admite `007_email_logs` o `008_utc_timestamps`), filas por tabla y clasificación prevista por curso. |
| Bloqueantes | Fechas posteriores al 31-08-2027 · profesor con dos actividades en la misma fecha y sesión · sustitución de un profesor por sí mismo · pesos de pasillo ≤ 0 o nulos con profesor · histórico LEGACY de un solo día · contadores no finitos. Si hay alguno **no se migra**. |
| Avisos | Profesor ausente que figura trabajando en esa sesión · ausencias duplicadas · día de la semana distinto del de la sesión · `duty_weight` ≤ 0 · contadores negativos · saldos sin sustituciones actuales que los expliquen (normal: se migran como saldo de apertura) · datos anteriores a 2020. |
| Instantánea | Recuento y suma MD5 de las columnas originales de cada tabla (instantes en UTC), totales de contadores y de pesos de pasillo. |
| Migración | `alembic upgrade head` real en una transacción; si 010 aborta se comprueba que la copia queda intacta. |
| Verificación | `app.history_check`, contadores = saldos + pesos, carga de pasillo, agosto 2026 en LEGACY, registros sin curso, asignaciones inventadas, curso 2026-2027 exacto, comparación antes/después. |

### 1.6 Comprobaciones de seguridad

| Riesgo | Protección |
|---|---|
| Conectar con producción | La base de producción no publica puertos y está en otro equipo; la herramienta exige host `localhost`/`127.0.0.1`/`::1` y nombre terminado en `_rehearsal` o `_test`, y rechaza `substitutions` y el host `db`. |
| Escribir en el servidor | R2 fuerza `default_transaction_read_only`; `pg_dump` solo lee; la salida va a una carpeta nueva del host, no al contenedor ni al volumen. |
| Sobrescribir volúmenes o backups locales | `docker-compose.rehearsal.yml` no declara volúmenes (datos en `tmpfs`), usa su propio proyecto (`sustituye-rehearsal`), puerto `127.0.0.1:45434` y base `sustituye_rehearsal`. No toca el proyecto `appgema` ni el de pruebas. Los archivos recibidos solo se leen. |
| Archivo corrupto o incompleto | Huella SHA-256, `pg_restore --list`, restauración `--single-transaction --exit-on-error` y comparación del manifiesto. |
| Revisión equivocada | El informe muestra la revisión detectada; debe coincidir con `alembic_version` del manifiesto. Si no es 007 u 008 la herramienta se detiene sin migrar. |
| Datos personales | Fuera del repositorio, ignorados por git, transferencia cifrada fuera del centro; `docker compose -f docker-compose.rehearsal.yml down` borra la copia restaurada (RAM). |

### 1.7 Criterios para aprobar o rechazar

**Rechazar** (no desplegar 1B; decidir sobre los datos y repetir el ensayo):

- Cualquier bloqueante, o migración abortada.
- Cualquier «DIFERENTE» en la comparación antes/después, o un manifiesto de la copia distinto
  del remoto.
- Cualquier «FALLO» en los invariantes o fallos de integridad en `history_check`.
- Revisión de partida distinta de la del manifiesto, o versión de PostgreSQL ≠ 16.

**Revisar antes de aprobar** (no bloquean la migración, pero exigen una decisión explícita):

- Cada aviso: profesor ausente y trabajando, duplicados, día de la semana incoherente,
  contadores negativos, datos antiguos (el inicio del curso LEGACY sale de la fecha más
  antigua: si es un dato de prueba, el curso LEGACY empezaría ahí).
- La clasificación resultante: número de asignaciones COMPLETED/ASSIGNED por curso, que agosto
  2026 esté en LEGACY y que los saldos de apertura sumen lo mismo que `statistics_total`.

**Aprobar** solo con: ensayo «CORRECTO» sin bloqueantes, avisos revisados y aceptados por
escrito, y tras ello una decisión expresa. Un ensayo correcto **no aprueba** la Fase 1B
automáticamente.

### 1.8 Cierre

```powershell
docker compose -f docker-compose.rehearsal.yml down
```

Conservar el informe y el manifiesto; eliminar las copias de trabajo del volcado cuando ya no
se necesiten (el original sigue en el servidor del centro).

---

## 2. Decisiones de diseño documentadas

### Saldo de apertura

- Los contadores actuales (`assignment_statistics`) se copian, fila a fila, a
  `load_adjustments` con `kind = 'LEGACY_OPENING_BALANCE'` en el curso activo. Así el
  contador del curso 2026/27 empieza donde estaba.
- No son actividades: `load_adjustments` no tiene fecha ni sesión concreta ni necesidad, y no
  aparece en `duty_assignments`. Cualquier informe de «sustituciones o pasillos realizados» lee
  `duty_assignments`; la **carga** es `saldos + pesos de asignaciones`. Se distinguen por tabla
  y por `kind`.
- Las sustituciones LEGACY de septiembre a diciembre de 2026 sí son asignaciones conocidas
  del curso 2026/27 (`mode = 'LEGACY'`, `completion_evidence = 'LEGACY_RECORD'`), pero con
  `weight = NULL`: su carga ya está dentro del saldo de apertura, por lo que no se cuenta dos
  veces.

### Registros creados entre la 1B y la 1C (transición)

Mientras el código anterior a la 1C escriba sobre una base ya migrada:

| Dato | Cómo queda |
|---|---|
| Ausencias y puestos nuevos | `source = NULL`, `created_operation_id`/`generated_operation_id` NULL, curso deducido de la fecha, `status = 'ACTIVE'`. Sin fila en `duty_assignments`. Las ausencias se pueden seguir borrando físicamente. |
| Cambios de sustituto/titular en registros LEGACY | Solo cambian las columnas antiguas; la asignación LEGACY sigue `ASSIGNED` con el titular anterior (desfase). |
| Contadores | Cambian en `assignment_statistics`, no en `load_adjustments`. |
| Disponibilidad nueva | `valid_from` = fecha de alta (Madrid); la antigua se borra físicamente como hasta ahora. |

`python -m app.history_check` lista todo ello en la sección de desfase. La 1C deberá, antes de
activar la doble escritura: (1) clasificar explícitamente las filas `source IS NULL` con una
operación propia (no como LEGACY, que significa «anterior a la migración»; los valores de
`source` admitidos tendrán que ampliarse o decidirse MANUAL/SYNC con evidencia, p. ej. los
identificadores de `sync/data/imported_ids.json`), (2) cerrar las asignaciones LEGACY
desfasadas con una operación de reconciliación y abrir las vigentes, y (3) recalcular el
saldo de los contadores de la transición. **Recomendación: desplegar 1B y 1C juntas**, de modo
que el periodo de transición sea vacío.

### Ausencias LEGACY

`DELETE /absences/{id}` responde **409** si la ausencia forma parte del historial (cualquier
ausencia migrada, con o sin sustituto). `PUT /absences/{id}` responde **409** si se intenta
cambiar la fecha o la sesión de una ausencia con sustitución registrada en el historial, o
sacarla/meterla en un curso cerrado. En ambos casos la transacción se deshace entera: no se
tocan contadores, pasillos ni historial y no se envía ningún correo. El resto de ediciones
(tarea, aula, grupo, sustituto) siguen funcionando.

---

## 3. Roles de base de datos (propuesta, no aplicada)

Hoy la aplicación, las migraciones y el `seed` usan el mismo usuario `substitutions`, que es
el `POSTGRES_USER` de la imagen: **superusuario y propietario de todo**. Puede hacer
`TRUNCATE`, `ALTER TABLE … DISABLE TRIGGER`, `SET session_replication_role = replica` o
`DROP`, es decir, saltarse cualquier trigger. Los triggers `BEFORE TRUNCATE` añadidos en la
1B frenan errores, no a un propietario decidido. La protección real exige separar roles:

| Rol | Uso | Privilegios |
|---|---|---|
| `sustituye_admin` | Mantenimiento manual (el actual superusuario, renombrado o el `postgres` de la imagen). Nunca en `.env` de la aplicación. | Superusuario. |
| `sustituye_migrator` | Solo `alembic upgrade` en el arranque del contenedor `api`. | `LOGIN`, `NOSUPERUSER`. Propietario del esquema `public` y de todas las tablas, secuencias y funciones. `CREATE` en la base (para `btree_gist`, extensión *trusted* desde PG13). |
| `sustituye_app` | Uvicorn y `app.seed`. | `LOGIN`, `NOSUPERUSER`, no propietario, sin `CREATE` en el esquema. `USAGE` en `public`; `USAGE, SELECT` en secuencias; `SELECT` en todo; `INSERT, UPDATE` en todas las tablas de la aplicación; `DELETE` solo en `teachers`, `availability`, `assignment_statistics`, `absences` (los triggers deciden), `hallway_posts` (necesario para que `DELETE /teachers` reciba el 409 del trigger y no un error de permisos); **sin** `DELETE` en `operations`, `record_changes`, `duty_assignments`, `load_adjustments`, `academic_years`; **sin `TRUNCATE`** en ninguna tabla. |
| `sustituye_backup` (opcional) | `pg_dump` programado. | `LOGIN`, rol predefinido `pg_read_all_data`. |

Sin ser propietario, `sustituye_app` no puede desactivar triggers, alterar tablas ni
truncar; sin ser superusuario no puede cambiar `session_replication_role`.

Procedimiento previsto (en una ventana de mantenimiento, con copia previa, **no ejecutado**):

```sql
-- como superusuario
CREATE ROLE sustituye_migrator LOGIN PASSWORD '…' NOSUPERUSER;
CREATE ROLE sustituye_app LOGIN PASSWORD '…' NOSUPERUSER;
GRANT CREATE, CONNECT ON DATABASE substitutions TO sustituye_migrator;
GRANT CONNECT ON DATABASE substitutions TO sustituye_app;
ALTER SCHEMA public OWNER TO sustituye_migrator;
REASSIGN OWNED BY substitutions TO sustituye_migrator;      -- tablas, secuencias, funciones
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO sustituye_app;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO sustituye_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO sustituye_app;
GRANT DELETE ON teachers, availability, assignment_statistics, absences, hallway_posts TO sustituye_app;
REVOKE UPDATE ON alembic_version FROM sustituye_app;
-- tablas que creen futuras migraciones
ALTER DEFAULT PRIVILEGES FOR ROLE sustituye_migrator IN SCHEMA public GRANT SELECT, INSERT, UPDATE ON TABLES TO sustituye_app;
ALTER DEFAULT PRIVILEGES FOR ROLE sustituye_migrator IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO sustituye_app;
```

Cambios necesarios en el despliegue (fase posterior): `docker-compose.yml` con dos URL
(`MIGRATION_DATABASE_URL` y `DATABASE_URL`) y el `CMD` del `Dockerfile` ejecutando
`alembic upgrade head` con la primera y `app.seed` + `uvicorn` con la segunda
(`alembic/env.py` ya toma la URL de `DATABASE_URL`, basta con fijarla por comando). Probarlo
antes en la base de ensayo: la suite de integración necesita superusuario solo para su
limpieza (`TRUNCATE` con `session_replication_role = replica`).

---

## 4. Restricciones heredadas que afectan a la Fase 1C

Se mantienen en la 1B porque el código actual depende de ellas y no impiden su
funcionamiento.

| Restricción | Qué garantiza hoy | Qué bloqueará en la 1C | Cambio necesario |
|---|---|---|---|
| `uq_substitute_per_slot` — `UNIQUE (date, timeslot_id, substitute_teacher_id)` en `absences` | Un sustituto no cubre dos ausencias en la misma sesión (los NULL no chocan). | Una ausencia **cancelada** que conserve `substitute_teacher_id` impediría asignar a ese profesor otra ausencia de la misma sesión. Tampoco cubre pasillos (eso ya lo hace `ex_duty_assignments_teacher_session`, diferible). | O bien vaciar `substitute_teacher_id` al cancelar (columna espejo de la asignación vigente), o convertirla en índice único parcial `WHERE status = 'ACTIVE' AND substitute_teacher_id IS NOT NULL`. Eliminarla cuando la columna se retire y `duty_assignments` sea la fuente. |
| `uq_hallway_duty_post` — `UNIQUE (date, timeslot_id, post)` en `hallway_posts` | Un puesto por sesión; además el generador concurrente depende de su `IntegrityError` dentro de un *savepoint*. | Cancelar un puesto (`status = 'CANCELLED'`) y volver a generarlo en la misma sesión. | Índice único parcial `WHERE status = 'ACTIVE'` (antes, `status NOT NULL`). Mantener el nombre o adaptar los tests que lo citan; el generador sigue funcionando porque captura cualquier `IntegrityError`. |
| `uq_availability` — `UNIQUE (teacher_id, timeslot_id)` en `availability` | Una disponibilidad por profesor y sesión. | El versionado: cerrar el periodo vigente (`valid_to`) y abrir otro para la misma sesión exige dos filas. | Eliminarla cuando `PUT /availability` deje de borrar y pase a cerrar/abrir periodos; `ex_availability_no_overlap` (ya creada) la sustituye. |
| `uq_absences_external_ref` — `UNIQUE (source, external_ref)` (nuevo en 1B, aún sin uso) | Que una referencia externa de la sincronización no se importe dos veces. | Reimportar una ausencia de EducaMadrid que se canceló. | Decidir en la 1C si una cancelada debe impedir la reimportación (dejarla así) o no (parcial `WHERE status = 'ACTIVE'`). |

---

## 5. Ensayo desde la exportación JSON (`scripts/import_json_history_rehearsal.py`)

Alternativa a 1.4–1.5 cuando solo se dispone del JSON de Administración → Copia de seguridad → Exportar. No usa
el importador de la aplicación (vacía tablas) ni modifica `backup.py`, las migraciones o el archivo.

**Instante de exportación.** `exported_at` no lleva desfase. En todas las revisiones del repositorio lo genera
`datetime.utcnow().isoformat()` (y `absences.created_at` usa `datetime.utcnow`), así que se interpreta como UTC.

**Por qué dos ejecuciones.** 010 clasifica COMPLETED/ASSIGNED con `now()`. Sobre una copia migrada después de
exportarla, las sesiones posteriores a la exportación saldrían COMPLETED con evidencia `LEGACY_RECORD` aunque la copia
no diga nada de ellas. Por eso:

- **A (autoritativa)**, `--clock export`: en la sesión de Alembic de 010, `now()` es el instante de exportación. Para ello
  se crea una función temporal `rehearsal_clock.now()` y se coloca delante de `pg_catalog` mediante `PGOPTIONS`.
  Después se elimina con `RESTRICT` y el script comprueba que no queda ninguna dependencia ni referencia.
- **B (diagnóstica)**, `--clock real`: 010 tal cual, con el reloj real. Sirve para medir la diferencia.

```powershell
docker compose -f docker-compose.rehearsal.yml up -d --wait
docker compose -f docker-compose.rehearsal.yml exec -T rehearsal-db psql -U sustituye -d sustituye_rehearsal -c "CREATE DATABASE sustituye_realclock_rehearsal"
cd backend
$J = "C:\SustituyeEnsayo\copia.json"; $U = "postgresql+psycopg://sustituye:sustituye@localhost:45434"
$N = "class_groups=54,classrooms=53,teachers=68,timeslots=35,availability=182,assignment_statistics=76,absences=82,hallway_duties=288"
python scripts/import_json_history_rehearsal.py run --json $J --database-url "$U/sustituye_rehearsal" --clock export --label "A (autoritativa)" --report C:\SustituyeEnsayo\informe-ensayo-json-A.md --expected-counts $N
python scripts/import_json_history_rehearsal.py run --json $J --database-url "$U/sustituye_realclock_rehearsal" --clock real --label "B (diagnóstica)" --report C:\SustituyeEnsayo\informe-ensayo-json-B.md --expected-counts $N
python scripts/import_json_history_rehearsal.py compare --json $J --a-url "$U/sustituye_rehearsal" --b-url "$U/sustituye_realclock_rehearsal" --report C:\SustituyeEnsayo\informe-ensayo-json-comparacion.md
cd ..; docker compose -f docker-compose.rehearsal.yml down
```

Cada `run` exige una base PostgreSQL 16 vacía, local, con puerto explícito distinto de 5432, nombre `_rehearsal` o `_test`
y un clúster sin base `substitutions`. Después:

1. `alembic upgrade 008_utc_timestamps`.
2. Valida el JSON contra el esquema 008 reflejado: versión, las 8 tablas, columnas exactas, tipos, NOT NULL,
   longitudes, números finitos y fechas ISO. No corrige nada.
3. Importa en una sola transacción, con los ids originales, ajusta las secuencias y relee y compara todo con el JSON
   antes del COMMIT.
4. Comprueba recuentos y claves foráneas.
5. Ejecuta los bloqueantes y avisos de `app.history_rehearsal`.
6. Aplica 009 y luego 010.
7. Verifica:
   - `Rehearsal.verify` y `python -m app.history_check`;
   - saldos y datos originales frente al JSON;
   - clasificación frente al instante de exportación;
   - sondas de restricciones en una transacción deshecha.
8. Escribe el informe Markdown sin datos personales y un resumen `.json`.

**Limpieza, también si el ensayo falla.** El registro del servidor guarda las órdenes SQL y los valores de las filas
rechazadas, así que puede contener datos de la copia. Todo ensayo con `copia.json` termina eliminándolo:

- **Con `docker-compose.rehearsal.yml`:** el `down` del final borra el contenedor, con su registro y su base.
- **En un clúster local sin Docker:** se borran la base y la carpeta del ensayo, se para el servidor y se borra su
  archivo de registro (o se rota y se borra el rotado). No se copia ni se adjunta a ningún informe.

El informe del ensayo deja constancia de ese borrado.

Las pruebas de integración se ejecutan aparte, contra `docker-compose.test.yml`. Hacen `DROP SCHEMA` y nunca deben
apuntar a la base de ensayo.

## 6. Fase 1B.1: validación temporal y exclusividad en tiempo real

**Regla.** Una necesidad (ausencia o puesto de pasillo) solo existe en una sesión real: la fecha cae en el día de la
semana de la sesión y nunca en fin de semana. Un profesor no puede tener, en la misma fecha, dos actividades (ni una
actividad y una ausencia) cuyas sesiones se solapen en tiempo real, con intervalos semiabiertos `[inicio, fin)`. Las
sesiones consecutivas, como 09:20 y 09:20, no chocan.

**Dónde se aplica.**

| Capa | Qué hace |
|---|---|
| API (`app/services/sessions.py`) | Devuelve 422 con un mensaje claro en `POST /absences`, en `PUT /absences/{id}` (solo si cambia la fecha o la sesión, o si se asigna sustituto), en `force-assign`, en `teachers-status` y en `POST /hallway-duties/generate` (fin de semana). Los filtros de ocupado y ausente comparan por solapamiento real, no por `timeslot_id`. Si `force-assign` o `PUT` chocan con otra actividad que no pueden liberar, devuelven 409. |
| Migración `011_temporal_guards` | `timeslots`: `start_time < end_time` y ninguna sesión del mismo día se solapa (`ex_timeslots_no_overlap`). Los triggers `ck_session_weekday` comprueban la fecha frente a la sesión. Los triggers diferidos `ex_teacher_real_time` comprueban, en el COMMIT, la exclusividad del profesor escrito en la fila y toman antes el bloqueo consultivo de la fecha. |
| `lock_sessions` | Toma primero el bloqueo por fecha y después el de sesión, ordenados, con la misma clave que el trigger. |
| `app/main.py` | Traduce `ex_teacher_real_time` a 409 y `ck_session_weekday` a 422. |

**Registros LEGACY.** 011 no lee ni modifica ninguna fila existente. Una fila solo se vuelve a validar cuando una
escritura cambia su fecha, su sesión o su profesor, o cuando se reactiva una necesidad anulada. Si se edita la tarea, el
aula o las observaciones de una ausencia incoherente, se acepta. Al borrarla o moverla no se vuelve a cubrir su sesión
imposible, así que sus puestos de pasillo quedan intactos. `python -m app.history_check` las informa en `LEGACY
ANOMALIES`, sin fallar. Las mismas anomalías en registros no LEGACY son fallos de integridad.

**Concurrencia.** Con READ COMMITTED (el nivel de la aplicación), el bloqueo por fecha serializa los COMMIT. La segunda
transacción ve la primera y falla. Con REPEATABLE READ el trigger se niega a comprobar y aborta.

**Limitaciones.**

- `duty_assignments` (Fase 1C) mantiene `ex_duty_assignments_teacher_session` por `timeslot_id`. Para los datos nuevos
  equivale al tiempo real, pero no frente a filas LEGACY con sesión incompatible. La 1C debe extender
  `temporal_teacher_conflicts` a `duty_assignments`, o añadir una exclusión por intervalo.
- La restauración de copias (`/backup/import`) no valida fechas por su cuenta. Hoy no hace falta, porque se rechaza con 409
  en cuanto existe historial, y 011 siempre se aplica después de 010. Si la 1E admite restaurar sobre una base con 011,
  una copia con registros incoherentes chocará con `ck_session_weekday`; hay que decidir allí cómo tratarla.
- El bloqueo por fecha serializa todas las escrituras de un mismo día. Es aceptable para el volumen de un centro.

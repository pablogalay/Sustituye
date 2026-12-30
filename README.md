<div align="center">

# 🏫 Sustituye — Gestor de Sustituciones del Profesorado

**Registra ausencias del profesorado y asigna automáticamente la persona sustituta
disponible con menos guardias acumuladas en cada franja horaria semanal.**

[![Backend](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Frontend](https://img.shields.io/badge/UI-React%2018%20%2B%20MUI-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![DB](https://img.shields.io/badge/DB-PostgreSQL%2016-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Infra](https://img.shields.io/badge/Deploy-Docker%20Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Tests](https://img.shields.io/badge/Tests-pytest-0A9EDC?logo=pytest&logoColor=white)](https://docs.pytest.org/)

</div>

---

<div align="center">
  <img src="docs/screenshots/dashboard.jpg" alt="Panel de resumen del día" width="880">
</div>

---

## 📑 Índice

- [¿Qué resuelve?](#-qué-resuelve)
- [Características](#-características)
- [Capturas](#-capturas)
- [Arquitectura](#-arquitectura)
- [Puesta en marcha](#-puesta-en-marcha)
- [Cuentas y roles](#-cuentas-y-roles)
- [Política de asignación](#-política-de-asignación)
- [Sincronización con EducaMadrid](#-sincronización-con-educamadrid)
- [Notificaciones por email](#-notificaciones-por-email)
- [Estructura del proyecto](#-estructura-del-proyecto)
- [Desarrollo](#-desarrollo)
- [Estado del desarrollo](#-estado-del-desarrollo)
- [Seguridad](#-seguridad)
- [Licencia](#-licencia)

---

## 🎯 ¿Qué resuelve?

Cuando un profesor o profesora falta, alguien de jefatura de estudios tiene que cubrir
cada una de sus sesiones con el personal de guardia, procurando **repartir la carga con
equidad** a lo largo del curso. Hacerlo a mano con una hoja de cálculo es lento y difícil
de auditar.

**Sustituye** convierte ese proceso en un flujo de dos pasos:

1. Se **comunica la ausencia** (fecha, sesión, grupo, aula, tarea para el alumnado).
2. El sistema **elige la persona sustituta** al instante, siguiendo una política de reparto
   equitativo, actualiza los contadores de guardias y —opcionalmente— **avisa por email**.

Todo queda registrado: historial consultable, estadísticas por docente y sesión, e informe
PDF de guardias y apoyos.

---

## ✨ Características

| Área | Detalle |
|------|---------|
| **Asignación automática** | Elige entre el profesorado de **Guardia** disponible; solo recurre a **Apoyo** cuando no hay ninguna Guardia libre. Desempata al azar entre quienes tienen el contador **ponderado** más bajo en esa sesión. |
| **Peso de guardia por profesor/a** | Cada docente tiene un **peso de guardia** (1 por defecto) configurable en Profesorado. Con un peso superior a 1 (p. ej. 1,5 para media jornada), cada guardia realizada cuenta más en su contador, por lo que se le asignan menos. |
| **Guardias de pasillo** | Además de las sustituciones, cada sesión reserva **tres puestos de pasillo** (planta baja, primera y segunda planta) que se cubren en ese orden con el profesorado que queda libre. |
| **Reasignación en cascada** | Si quien se ausenta ya estaba cubriendo otra sustitución esa misma franja, esa cobertura se libera y se reasigna con prioridad. |
| **Matriz de disponibilidad** | Rejilla semanal de 7 sesiones × 5 días para marcar cada docente como Guardia (G) o Apoyo (A) por franja. |
| **Portal del profesorado** | Cada docente entra con su email y contraseña y solo puede **comunicar su propia ausencia** y ver sus coberturas. |
| **Dashboard del día** | Ausencias de hoy, cuántas están cubiertas y cuántas quedan pendientes de revisión. |
| **Historial y estadísticas** | Filtro por fechas, docente y grupo; barras de carga acumulada por profesor/a; informe **PDF** de guardias/apoyos por sesión. |
| **Copia de seguridad** | Exportación completa y **cifrada** (formato 2, archivo `.json.age`) desde la propia interfaz; solo la abre quien custodia la clave privada. |
| **Inicio de nuevo curso** | Borra sustituciones y estadísticas conservando profesorado, disponibilidad, grupos y aulas. |
| **Sincronización EducaMadrid** | Servicio opcional que inicia sesión en EducaMadrid, descarga las respuestas nuevas del formulario de sustituciones (LimeSurvey) y las importa por la API. |
| **Aviso por email** | Notificación SMTP a la persona sustituta con todos los datos de la cobertura (opcional). |

---

## 📸 Capturas

| Comunicar ausencia | Disponibilidad semanal |
|:---:|:---:|
| <img src="docs/screenshots/absence-form.jpg" alt="Formulario de comunicación de ausencia" width="440"> | <img src="docs/screenshots/availability.jpg" alt="Matriz de disponibilidad de guardias y apoyos" width="440"> |

| Estadísticas de carga | Resumen del día |
|:---:|:---:|
| <img src="docs/screenshots/statistics.jpg" alt="Estadísticas de carga de sustituciones por docente" width="440"> | <img src="docs/screenshots/dashboard.jpg" alt="Dashboard del día" width="440"> |

---

## 🧩 Arquitectura

```mermaid
flowchart LR
    User([Navegador]) -->|"/ y /api/*"| web["web · Nginx + SPA React/MUI"]
    web -->|proxy /api| api["api · FastAPI"]
    api --> db[("db · PostgreSQL 16")]
    api -->|"POST /run (token)"| sync["sync · Playwright / Chromium<br/>login EducaMadrid + LimeSurvey"]
    sync -->|"POST /absences"| api
    api -->|SMTP| mail[["Servidor de correo<br/>(opcional)"]]
```

| Servicio | Imagen / stack | Puerto host | Rol |
|----------|----------------|-------------|-----|
| `web` | Nginx 1.27 + build de Vite | **3000** | Sirve la SPA y hace de proxy inverso a `/api`. |
| `api` | Python 3.13 · FastAPI · SQLAlchemy 2 · Alembic | **8000** | Lógica de negocio, autenticación JWT, informes PDF. |
| `db` | `postgres:16-alpine` | — | Persistencia (volumen `postgres_data`). |
| `sync` | Python + Playwright (Chromium) | — (solo red interna) | Importación desde EducaMadrid bajo demanda. |

Al arrancar, `api` **no migra ni siembra datos**: solo comprueba que la base está exactamente
en la revisión de Alembic que espera su código y que se conecta con el rol de aplicación sin
privilegios (`sustituye_app`). Si no es así, se niega a arrancar con un mensaje que no muestra
credenciales. Las migraciones se ejecutan a mano con el servicio de un solo uso `migrate`
(`docker-compose.ops.yml`) y el rol de migraciones; los roles y permisos están en `ops/roles/`.

---

## 🚀 Puesta en marcha

> **¿Servidor nuevo con los datos de la versión anterior?** Lo hace un guion, paso a paso:
> [`docs/primer-despliegue.md`](docs/primer-despliegue.md). Qué cambia para quien usa la aplicación:
> [`docs/notas-version-1c.md`](docs/notas-version-1c.md).

### Requisitos

- [Docker](https://docs.docker.com/get-docker/) y Docker Compose v2.

### Pasos

```bash
# 1. Configura las variables de entorno
cp .env.example .env
#    edita .env y define JWT_SECRET: obligatorio, aleatorio y de 32 caracteres o más
#    (con el valor de ejemplo la API no arranca). Para generarlo:
#      python -c "import secrets; print(secrets.token_urlsafe(48))"
#    (y ADMIN_EMAIL / ADMIN_PASSWORD si no quieres los valores por defecto)
#    y SYNC_API_TOKEN, distinto de SYNC_TRIGGER_TOKEN, si vas a sincronizar con EducaMadrid
#    y BACKUP_RECIPIENT: la clave PÚBLICA age de las copias (ver «Copias de seguridad cifradas»)

#    y APP_DATABASE_URL con la contraseña de sustituye_app (paso 4)
#    crea .env.migrator a partir de .env.migrator.example (fuera del control de versiones)

# 2. Base de datos (instalación nueva): la contraseña del superusuario solo se usa ahora
POSTGRES_PASSWORD='<contraseña del superusuario>' docker compose up -d db

# 3. Roles (sin contraseñas en el script) y propiedad del esquema
docker compose exec -T db psql -U substitutions -d substitutions -v ON_ERROR_STOP=1 < ops/roles/create_roles.sql
docker compose exec db psql -U substitutions -d substitutions -c 'ALTER SCHEMA public OWNER TO sustituye_migrator'

# 4. Contraseñas de los roles, de forma interactiva (\password sustituye_migrator, sustituye_app, ...)
docker compose exec db psql -U substitutions -d substitutions

# 5. Migraciones (rol de migraciones) y permisos, después de cada migración o restauración.
#    El archivo es siempre grants.sql: los comentarios de las migraciones 012 a 014 que citan
#    grants_1c0.sql son anteriores a su cambio de nombre.
#    La migración usa la imagen de la API: hay que construirla antes, también al actualizar.
docker compose build api
docker compose -f docker-compose.yml -f docker-compose.ops.yml --profile ops run --rm migrate
docker compose exec -T db psql -U sustituye_migrator -d substitutions -v ON_ERROR_STOP=1 < ops/roles/grants.sql

# 6. Levanta toda la plataforma
docker compose up --build -d
```

> Una base que ya existía, creada y migrada con el superusuario, necesita además transferir la
> propiedad de sus objetos: `ops/roles/generate_ownership_transfer.py` genera (sin ejecutar
> nada) las sentencias para revisarlas y ejecutarlas en la ventana de despliegue.

- **Aplicación:** <http://localhost:3000>
- **Documentación de la API (Swagger):** <http://localhost:8000/docs>

Inicia sesión con las credenciales de administrador
(por defecto `admin@school.local` / `admin123`).

> **Nota:** la primera construcción del servicio `sync` descarga la imagen oficial de
> Playwright, con el navegador, y puede tardar varios minutos. Si no vas a usar
> la sincronización con EducaMadrid puedes levantar solo lo esencial:
> `docker compose up --build db api web`.

> **Imágenes con nombre propio.** `docker-compose.yml` nombra las imágenes que construye
> `sustituye-api`, `sustituye-web` y `sustituye-sync`, con la etiqueta `${SUSTITUYE_TAG:-local}`
> (por ejemplo `export SUSTITUYE_TAG=1c-20270110`, que debe seguir definida al construir, al
> migrar y al arrancar), para que una construcción
> nueva no deje sin nombre la imagen anterior. Tras el despliegue, deja `SUSTITUYE_TAG=1c-<fecha>` en
> `.env`: si falta, un `docker compose up -d` posterior cambia la versión desplegada por las imágenes
> `:local`, o las construye con lo que haya en la carpeta. Las imágenes construidas antes de este cambio
> tienen el nombre por defecto de Compose (`<carpeta>-api`, ...): antes de la primera
> construcción con el nombre nuevo hay que etiquetarlas para el rollback, como explica
> [`docs/rollback.md`](docs/rollback.md).

### Reinicios y limpieza

```bash
docker compose down       # detiene los contenedores; conserva la base de datos
docker compose down -v     # además elimina el volumen (habrá que repetir los pasos 2-5)
```

---

## 👥 Cuentas y roles

| Rol | Cómo se crea | Puede hacer |
|-----|--------------|-------------|
| **Administrador** | Definido por `ADMIN_EMAIL` / `ADMIN_PASSWORD` en `.env`. | Todo: profesorado, disponibilidad, ausencias, historial, estadísticas, copias de seguridad, sincronización y reinicio de curso. |
| **Profesor/a** | Un administrador le asigna una contraseña (mínimo 8 caracteres) en **Profesorado**. | Iniciar sesión, **comunicar su propia ausencia** y consultar sus sustituciones e historial. |

Datos de demostración (solo desarrollo y pruebas): `python -m app.devtools.seed_demo
--confirm-demo-data`, con `SUSTITUYE_ENV=development` o `test`, una base cuyo nombre termine en
`_dev`, `_demo` o `_test` y **vacía**, y el rol de migraciones. Si falta cualquiera de esas
condiciones no escribe nada. Nunca completa ni modifica datos existentes. El profesorado de
demostración necesita que un administrador le establezca una contraseña antes de poder entrar.

---

## ⚖️ Política de asignación

Para cada ausencia registrada, la API:

1. Reúne al profesorado **activo** con disponibilidad en esa sesión, **excluyendo** a quien
   se ausenta y a quien ya cubre otra sustitución esa fecha/franja.
2. Considera primero a las **Guardias**; solo si ninguna está libre pasa a los **Apoyos**.
3. Entre las personas elegibles, elige **al azar** entre las que tienen el **contador
   ponderado más bajo** para esa sesión (ver [peso de guardia](#peso-de-guardia-media-jornada)
   más abajo).
4. Guarda la asignación con el **peso de guardia** de la persona elegida (1 por defecto). El
   contador no se guarda: se calcula sumando los pesos. Mientras dura la operación, la carga de
   todas las personas candidatas queda bloqueada, de modo que dos ausencias simultáneas, aunque
   sean de fechas distintas, no eligen con datos anticuados.
5. Si nadie es elegible, la ausencia queda **sin asignar** y aparece como *pendiente*.

Si la persona ausente ya estaba asignada como sustituta en esa misma franja, esa cobertura
se libera primero (restando su peso del contador) y se reasigna con prioridad antes de
resolver la ausencia nueva.

### Anular y corregir

- **Anular** no borra: la ausencia queda en el historial como anulada, no se puede reactivar y,
  si vuelve a hacer falta, se registra otra. El profesorado puede anular las suyas hasta que
  empiece la sesión; la administración, hasta que termine.
- **Cambiar la fecha o la sesión** anula la ausencia y registra otra enlazada con ella.
- **Sesión ya terminada:** cambiar quién la cubrió exige un **motivo**. La asignación anterior
  queda como anulada, deja de contar en la carga y pasa a contar la de quien la hizo.
- **Ausencia de una sesión terminada:** se registra sin buscar sustituto. Si esa persona tenía
  una guardia registrada en esa sesión, antes hay que indicar que no la hizo (la aplicación lo
  ofrece en el propio aviso y en la lista de respuestas pendientes de EducaMadrid).
- Lo importado del historial antiguo (LEGACY) todavía no se puede corregir: llega con 1C.5.

### Peso de guardia (media jornada)

Cada docente tiene un **peso de guardia** configurable en **Profesorado** (1 por defecto).
Este valor multiplica lo que cuenta **cada guardia realizada** —sustitución o guardia de
pasillo— en su contador de carga:

- Con peso **1** (jornada completa), cada guardia suma 1 al contador, igual que antes.
- Con peso **1,5**, por ejemplo, cada guardia suma 1,5: tras la misma cantidad de guardias
  reales, su contador queda más alto que el de un compañero a jornada completa, así que la
  próxima vez se prioriza a quien tiene el contador más bajo, y a quien tiene un peso mayor
  se le asignan menos guardias en total.
- El peso se aplica **por igual a sustituciones y a guardias de pasillo**, cada una con su
  propio contador pero la misma fórmula.
- Cambiar el peso de un profesor/a no reescribe su historial: solo afecta a las guardias que
  se asignen a partir de ese momento.

### Guardias de pasillo

Toda sesión tiene, además de las sustituciones, **tres puestos de pasillo** que se cubren
**siempre que quede profesorado libre**, en este orden:

1. **Pasillo planta baja**
2. **Pasillo primera planta**
3. **Pasillo segunda planta**

- Se reparten entre quienes tienen Guardia o Apoyo en esa sesión y **no** están ausentes ni
  cubriendo una clase; se recurre a los **Apoyos** solo cuando no queda ninguna Guardia libre.
- **Cubrir una clase tiene prioridad**: si alguien con puesto de pasillo pasa a sustituir (o
  se ausenta), deja el puesto y este se vuelve a cubrir con otra persona libre. Al anular
  una ausencia, quien queda liberado vuelve a entrar en el reparto.
- Si no queda nadie libre, los puestos que sobran se quedan **sin cubrir** en lugar de doblar
  a alguien: nadie ocupa dos puestos en la misma sesión.
- El reparto usa su **propio contador** (independiente del de sustituciones), ponderado por
  el mismo [peso de guardia](#peso-de-guardia-media-jornada) de cada docente, y elige al azar
  entre quienes acumulan menos.
- Los puestos ya asignados **no se reorganizan** si la persona sigue libre, de modo que un
  cuadrante ya publicado solo cambia en lo imprescindible.

El cuadrante está en **Guardias de pasillo** (con selector de día, para administración y
profesorado) y en el **Resumen del día**. **Consultarlo nunca lo modifica**: los puestos que
aún no existen aparecen como *Sin generar*. Se crean y cubren de forma explícita:

- al registrar, editar o anular una ausencia (solo la sesión afectada), y
- con el botón **Generar guardias de pasillo** (administración), que crea los puestos que
  faltan de ese día y vuelve a cubrir los que han quedado libres. Los días pasados están
  congelados y ya no se pueden generar.

Todas las fechas («hoy», días pasados o futuros) se calculan en la zona horaria
**Europe/Madrid**.

La matriz de disponibilidad admite **7 sesiones diarias** de lunes a viernes. La página de
**Estadísticas** permite descargar un **PDF** con las guardias y apoyos de cada docente por
sesión.

---

## 🔄 Sincronización con EducaMadrid

`sync/` es un servicio más de `docker-compose.yml` que:

1. Inicia sesión en EducaMadrid con un **Chromium real** (Playwright) para completar el SSO
   de Keycloak.
2. Descarga el CSV de respuestas del formulario de sustituciones (LimeSurvey).
3. Guarda las respuestas nuevas en `sync/data/` **antes** de tocar la API (para no perder
   nada si algo falla después).
4. Traduce cada respuesta a una ausencia y hace `POST /absences` (que ya asigna sustituto y
   envía el email), llevando un registro de ids ya importados para no duplicar. Cada respuesta
   viaja con su identificador: repetir un envío devuelve la misma ausencia, también si después
   se anuló.
5. Deja en una **lista de revisión**, visible en el Dashboard del administrador, las respuestas
   que no se pudieron importar y el motivo. Se reintentan en cada sincronización.

Se dispara **bajo demanda**: un administrador pulsa *«Sincronizar EducaMadrid»* en el
Dashboard, o una tarea programada (Task Scheduler / cron) llama al endpoint
`POST /admin/sync-educamadrid`. El contenedor `sync` **no publica ningún puerto**: solo `api`
puede alcanzarlo, y además debe presentar `SYNC_TRIGGER_TOKEN`. En sentido contrario, `sync`
entra en la API con su propia credencial, `SYNC_API_TOKEN` (32 caracteres o más), que solo
permite leer el profesorado y las sesiones y registrar ausencias. Solo hay una ejecución a la
vez: la segunda recibe un 409.

Configuración detallada, mapeo de columnas y primera ejecución supervisada:
👉 **[`sync/README.md`](sync/README.md)**.

---

## ✉️ Notificaciones por email

Se avisa a quien recibe una sustitución, a quien deja de tenerla (también cuando se la quita un
cambio en cadena), a quien la tiene si cambian el aula o la tarea, y a quien le afecta una
corrección del historial. Los cambios de pasillo no se avisan. Define en `.env` estas variables
SMTP opcionales:

| Variable | Por defecto | Descripción |
|----------|-------------|-------------|
| `SMTP_HOST` | — | Servidor SMTP. Si está vacío, **no se envían correos** (la asignación se crea igual). |
| `SMTP_PORT` | `587` | Puerto SMTP. |
| `SMTP_USERNAME` | — | Usuario de autenticación. |
| `SMTP_PASSWORD` | — | Contraseña / clave de aplicación. |
| `SMTP_FROM` | `SMTP_USERNAME` o `no-reply@localhost` | Remitente del mensaje. |
| `SMTP_USE_TLS` | `true` | STARTTLS. |
| `SMTP_USE_SSL` | `false` | Conexión SSL directa. |

---

## 📁 Estructura del proyecto

```
AppGema/
├── docker-compose.yml         # Orquesta db · api · web · sync
├── docker-compose.ops.yml     # Servicio de un solo uso «migrate» (perfil ops)
├── docker-compose.rollback.yml  # Plantilla de vuelta a la versión anterior a 1C (docs/rollback.md)
├── ops/roles/                 # Roles PostgreSQL, permisos y transferencia de propiedad
├── ops/deploy/                # Primer despliegue desde un JSON: guiones .sh y .ps1 (docs/primer-despliegue.md)
├── .env.example               # Plantilla de variables de entorno
├── backend/                   # API FastAPI
│   ├── app/
│   │   ├── main.py            # Crea la app, middleware de autenticación y monta los routers
│   │   ├── core/              # clock.py (zona horaria Europe/Madrid, UTC) · deps.py (permisos)
│   │   ├── routers/           # Endpoints por área: absences, hallway, teachers, catalog,
│   │   │                      #   statistics (resumen), reports (PDF), admin, auth
│   │   ├── services/          # assignment (reparto y contadores) · hallway (pasillos)
│   │   │                      #   notifications (email) · locking (bloqueo por sesión)
│   │   ├── models.py          # Modelos SQLAlchemy
│   │   ├── schemas.py         # Esquemas Pydantic
│   │   ├── auth.py            # Hash PBKDF2 + JWT
│   │   ├── backup.py          # Exportar / importar base de datos
│   │   ├── core/              # clock · idempotency · startup_checks (autocomprobación al arrancar)
│   │   └── devtools/seed_demo.py  # Datos de demostración (nunca se ejecuta solo)
│   ├── alembic/               # Migraciones (001 … 014)
│   └── tests/                 # pytest (SQLite) · integration/ (PostgreSQL real)
├── frontend/                  # SPA React 18 + MUI (Vite)
│   ├── src/                   # main.tsx (arranque) · App.tsx (navegación) · pages/ · components/
│   │                          #   layouts/ · services/api.ts · types/ · utils/dates.ts · theme.ts
│   └── nginx.conf             # Proxy /api → api:8000
├── sync/                      # Servicio de sincronización con EducaMadrid
│   ├── educamadrid_sync/
│   ├── config/field_mapping.example.json
│   └── README.md
└── docs/                      # primer-despliegue.md · notas-version-1c.md · restauracion.md (restaurar una copia) · tareas-programadas.md · rollback.md (volver a la
                               #   versión anterior a 1C) · screenshots/ (imágenes)
```

---

## 🛠️ Desarrollo

### Backend

```bash
cd backend
pip install --require-hashes -r requirements.lock
pytest                     # tests rápidos (SQLite temporal en archivo, sin servicios externos)
```

`backend/tests/conftest.py` fuerza en **toda** ejecución de pytest un SQLite temporal nuevo
(`DATABASE_URL` apunta a un archivo dentro de un directorio temporal que se borra al
terminar). Ignora cualquier `DATABASE_URL` del entorno y, al acabar la recolección, aborta
con código 3 si el motor global de `app.database` apunta a otra base. Así ninguna prueba
puede escribir en `backend/substitutions.db` ni en una base real. No uses `--noconftest`
ni `--confcutdir`: se saltarían esa protección.

#### Dependencias

`requirements.txt` dice qué paquetes usa cada servicio y `requirements.lock` fija **todos**, también
los indirectos, con el hash de sus archivos. Las imágenes instalan solo desde el `.lock`. Vale para
Windows y Linux, con Python 3.12 y 3.13, las que se prueban. Para cambiar una versión, edita `requirements.txt` y
regenera el otro desde la raíz del repositorio (igual para `sync/`); las que no cambies se conservan:

```bash
uv pip compile backend/requirements.txt --universal --python-version 3.12 --generate-hashes -o backend/requirements.lock
```

#### Pruebas de integración PostgreSQL

Los tests de `tests/integration` usan un **PostgreSQL 16 real y desechable** (migraciones
Alembic, roles reales, permisos, restricciones, transacciones, bloqueos, concurrencia e
idempotencia). Nunca uses la base de datos de producción: la batería borra y reconstruye el
esquema. Sin `TEST_DATABASE_URL`, la carpeta se omite y `pytest` ejecuta solo la batería
rápida.

Variables que lee `tests/integration/conftest.py` (las elimina del entorno nada más leerlas,
para que ningún subproceso las herede):

| Variable | Obligatoria | Para qué |
|----------|-------------|----------|
| `TEST_DATABASE_URL` | Sí | URL `postgresql+psycopg://` del **superusuario de arranque** del clúster de pruebas. Solo prepara y limpia: crea los roles de `ops/roles/create_roles.sql` con contraseñas aleatorias por ejecución, reconstruye el esquema y vacía tablas. La base debe terminar en `_test` (nunca `substitutions` ni el host `db`). |
| `TEST_DATABASE_PASSWORD_FILE` | No | Archivo con la contraseña de ese superusuario. Así la URL puede ir sin contraseña y la contraseña no viaja en el entorno. |
| `TEST_EXPECTED_SYSTEM_IDENTIFIER` | Sí | `system_identifier` del clúster esperado. |
| `TEST_EXPECTED_DATA_DIRECTORY` | Sí | `data_directory` del clúster esperado. |

Cada conexión de superusuario comprueba antes de ejecutar nada que llega al clúster esperado:
`system_identifier`, `data_directory`, puerto y dirección del servidor (`inet_server_addr()`
debe coincidir con el host de la URL, por ejemplo `127.0.0.1`). Si algo no coincide, no se
ejecuta nada. Para obtener los dos valores esperados:

```bash
pg_controldata -D <directorio de datos>      # línea "Database system identifier"
# o, conectado como superusuario a ese clúster:
#   SELECT system_identifier FROM pg_control_system();
#   SHOW data_directory;
```

Con `PG_BIN_DIR` apuntando a los binarios de PostgreSQL se ejecutan también las pruebas de
`pg_dump`/`pg_restore` con el rol de copias. Sin esa variable se omite la de restauración.

**Bases adicionales.** Además de la base de `TEST_DATABASE_URL`, dos pruebas crean y borran otra
en el mismo clúster, con nombre fijo: `sustituye_xfer_test` (transferencia de propiedad) y
`sustituye_restore_test` (restauración de una copia, B-05). Si ya existen, se borran al empezar;
no uses esos nombres para nada más.

El procedimiento de restauración de un volcado, paso a paso, está en
[`docs/restauracion.md`](docs/restauracion.md); la segunda prueba lo sigue con los roles reales.
La vuelta a la versión anterior a la Fase 1C (casos A–D, kit, delta del caso D y condiciones de
parada) está en [`docs/rollback.md`](docs/rollback.md).

**Procedimiento validado (Fase 1C.0a).** Clúster PostgreSQL 16 portátil (binarios sin
instalar, `initdb` propio), sin Docker:

- El clúster escucha solo en `127.0.0.1`, en un puerto propio. Solo admite autenticación
  `scram-sha-256` (sin reglas `trust`) y sin registro de sentencias.
- Un script de ejecución (`run_pg_tests.sh`, fuera del repositorio) hace, por orden:
  1. Verifica un **manifiesto** SHA-256 de los archivos revisados (pruebas de integración,
     `tests/conftest.py`, `app/models.py`, `ops/roles/*`). Cualquier cambio en ellos obliga
     a regenerarlo y a revisarlo de nuevo.
  2. Arranca el clúster si estaba parado. Comprueba que el proceso que escucha es el
     `postgres` de ese directorio y verifica por SQL su identidad y su configuración.
  3. Lanza `pytest tests/integration` con un entorno mínimo: las cuatro variables
     anteriores, la contraseña en archivo y temporales propios.
  4. Pasa un **escáner de secretos** por el log de pytest, los temporales y el log del
     servidor. Falla del lado seguro: ante cualquier coincidencia o error del escáner no
     muestra el log.
  5. Al terminar, detiene el clúster solo si lo arrancó él.
- Cada ejecución requiere autorización expresa.

**Alternativa con Docker (no validada en 1C.0a).** `docker-compose.test.yml` levanta un
PostgreSQL en `127.0.0.1:55432` con datos en RAM. Usar Docker en este proyecto requiere
autorización expresa. Además de `TEST_DATABASE_URL`, también necesita
`TEST_EXPECTED_SYSTEM_IDENTIFIER` y `TEST_EXPECTED_DATA_DIRECTORY`
(`/var/lib/postgresql/data` dentro del contenedor; el identificador cambia en cada
arranque). Con puertos publicados, `inet_server_addr()` es la dirección del contenedor, no
`127.0.0.1`, así que la comprobación de dirección fallará. Esta vía no se ha adaptado ni
probado.

#### Preflight y diagnóstico

Dos herramientas de **solo lectura** para preparar la migración del historial. Trabajan sobre
una **copia restaurada** en esta máquina (nombre terminado en `_rehearsal` o `_test`), nunca
sobre producción, en una transacción `REPEATABLE READ READ ONLY`. La URL va en una variable de
entorno para que no aparezca en la lista de procesos.

```bash
cd backend
# Indicios de datos de ejemplo (DIAGNOSE_DATABASE_URL = propietario de la copia)
python -m scripts.diagnose_seed_traces --output-dir <carpeta>
# Preflight (PREFLIGHT_DATABASE_URL; en POST, también PREFLIGHT_APP_DATABASE_URL)
python -m scripts.preflight_migration --phase PRE  --output-dir <carpeta>   # copia sin migrar (007 u 008)
python -m scripts.preflight_migration --phase POST --output-dir <carpeta>   # la misma copia, ya migrada
python -m scripts.preflight_migration --phase HOST --output-dir <carpeta>   # secretos del entorno y sync
```

La fase `PROD` (conexiones abiertas y zona horaria) exige `--allow-production` y solo se usa en
la ventana de despliegue autorizada. En `PRE`, las anomalías se comparan con la línea base del
centro; `--baseline vacia` es para una base que nunca las tuvo. Cada ejecución escribe un JSON y
un Markdown con ids internos y recuentos, sin datos personales. Un indicio no demuestra la
procedencia de un registro.

| Código de salida | Significado |
|---|---|
| 0 | Sin nada que señalar en esa fase |
| 1 | Advertencias o anomalías LEGACY conocidas: desplegable con firma |
| 2 | Bloqueantes: no desplegable |
| 3 | Intervención manual: no desplegable hasta decidir y documentar |
| 4 | Error de ejecución: no hay resultado válido |

El diagnóstico solo usa 0, 1 (hay indicios o no se pudo evaluar alguno) y 4.

### Frontend

```bash
cd frontend
npm install
npm run dev                # Vite en http://localhost:5173, proxy /api → :8000
```

### Servicio de sincronización

```bash
pytest sync/tests          # cubre mapping.py y state_store.py sin red ni credenciales
```

### Pruebas del frontend

```bash
cd frontend
npm install
npx vitest run             # componentes con una API simulada (tests/unit), sin servicios
```

**Prueba de extremo a extremo** (`frontend/tests/e2e`): un navegador real recorre la aplicación
compilada contra la API y un PostgreSQL reales. El administrador entra, registra una ausencia, ve
quién la cubre, la anula e intenta exportar sin clave pública (503).

```bash
cd frontend
PLAYWRIGHT_SKIP_BROWSER_GC=1 npx playwright install chromium   # una vez; en Windows, a %LOCALAPPDATA%\ms-playwright
python tests/e2e/run.py                                        # con el Python de las pruebas del backend
```

Usa las mismas variables que las pruebas de integración de PostgreSQL y el mismo clúster desechable.
Crea en él la base `sustituye_e2e` con datos sintéticos y la borra al terminar, también si falla. La
API y el frontend escuchan en puertos libres de `127.0.0.1`, sin SMTP ni servicio de sincronización.
Sin `PLAYWRIGHT_SKIP_BROWSER_GC=1`, el instalador borra los navegadores de otras versiones de
Playwright que considere sin uso.

---

## 🗺️ Estado del desarrollo

La Fase 1C (historial como fuente de verdad, exclusividad por intervalos reales, roles de
PostgreSQL y copias verificables) se desarrolla por subfases que **no se despliegan por
separado**: se integran entre sí y se despliegan juntas con las migraciones 009–011 del
historial. Nada de la Fase 1C está en producción.

**Subfase 1C.0b — preparación complementaria: cerrada** (migración `013_guard_hardening`).
Queda listo y probado (batería SQLite con Python 3.13 y 3.12, batería PostgreSQL 16 con los
roles reales) y aceptado con un ensayo sobre una copia real cargada en una base local de
ensayo, del que solo se conservan recuentos:

- refuerzo de los guards de la base: sesiones en uso inmutables, días de la semana válidos,
  `search_path` fijado en las funciones, solo `READ COMMITTED`, cierre de asignaciones LEGACY
  solo por corrección de un administrador y cierre por hora (no después del final de la sesión);
- diagnóstico de procedencia (indicios de datos de ejemplo, sin declarar nada «demostrado»);
- preflight de migración en fases PRE/POST/HOST/PROD (ver «Preflight y diagnóstico»);
- exportación en formato 2, siempre cifrada con age, y verificador fuera de línea;
- procedimiento de restauración de un `pg_dump` ([docs/restauracion.md](docs/restauracion.md));
- kit de rollback sin ejecutar ([docs/rollback.md](docs/rollback.md)).

**Subfase 1C.1 — exclusividad por intervalos reales: implementada** (migración
`014_assignment_intervals`, rama `fase-1c1`), probada con las mismas baterías:

- cada asignación de `duty_assignments` guarda las horas reales de su sesión
  (`session_start`, `session_end`), copiadas de `timeslots` e inmutables;
- restricción de exclusión diferida `ex_duty_assignments_real_time`: un profesor no puede tener
  dos asignaciones ocupantes (no LEGACY) cuyos intervalos se solapen; las sesiones consecutivas
  no chocan;
- trigger diferido que comprueba cada asignación nueva frente a las LEGACY y frente a las
  ausencias del profesor, y la comprobación de ausencias ampliada a `duty_assignments`; los tres
  mecanismos responden con un único 409 (`ex_teacher_real_time`);
- pruebas de concurrencia (dos transacciones a la vez, 50 repeticiones) y de triggers diferidos;
- `history_check`, el preflight (E-12) y el verificador de copias (`V-REAL-TIME`) conocen los
  intervalos nuevos.

**Subfase 1C.2 — escritura y proyección: implementada** (migración `015_projection_and_ledgers`,
rama `fase-1c2`), probada con las mismas baterías:

- `duty_assignments` es la fuente de quién cubre qué. `absences.substitute_teacher_id`,
  `hallway_posts.teacher_id` y `hallway_posts.weight` son una **proyección** que solo escribe un
  trigger de la base; nadie más puede escribirlas, tampoco el propietario por descuido;
- cada petición que cambia algo deja una fila en `operations` y cada ausencia o puesto que crea,
  modifica o anula, su `record_changes`; la base rechaza al confirmar un cambio sin él;
- borrar una ausencia es **anularla**: se conserva con estado `CANCELLED`, nunca se reactiva y las
  listas no la muestran; lo LEGACY, lo completado y las sesiones terminadas solo los puede deshacer
  una corrección de administrador;
- la carga de cada profesor se calcula (vista `v_teacher_load`: saldos de apertura más pesos);
  `assignment_statistics` queda congelada;
- permisos definitivos de la aplicación (`ops/roles/grants.sql`) y comprobación `[5]` al arrancar:
  la API no arranca si al rol le sobra o le falta uno solo;
- cada exportación queda registrada como operación `BACKUP_EXPORT`; el verificador da por
  inválida (`V-PROJECTION`) una copia cuya proyección no coincida con la asignación viva.

**Subfase 1C.3 — ausencias, correcciones y sync: implementada** (sin migración, rama `fase-1c3`,
sin publicar), probada con las mismas baterías:

- anulación por el propio profesor hasta el inicio de la sesión (D-12);
- correcciones de administrador: cambio de fecha o sesión como ausencia nueva enlazada (D-03) y
  cambios en sesiones terminadas con motivo obligatorio (D-05);
  `POST /assignments/{id}/annul` anula una guardia que nadie hizo;
- credencial propia del sync (D-17), referencia externa como clave de idempotencia (D-29), una
  sola ejecución a la vez y lista de revisión del administrador (D-19). El contenedor `sync` ya
  no recibe el `.env` completo;
- correos de las cascadas y de las correcciones (D-15), enviados a quien asignó cada operación.

**Subfase 1C.4 — pasillos y carga: implementada** (sin migración, rama `fase-1c3`, sin publicar),
probada con las mismas baterías:

- bloqueo por profesor (`app/services/locking.py`, diseño 4.4): las operaciones que asignan o
  liberan bloquean la carga de todos los candidatos y vuelven a leerlos; los cambios de
  disponibilidad, peso o baja esperan a que terminen;
- una escritura fuera de lo bloqueado es un error del programa: 500 y nada guardado;
- si una operación pierde una carrera (interbloqueo, espera de más de 5 segundos o candidatos que
  cambian), se repite entera hasta dos veces; después, 503 `CONCURRENT_CHANGE` con `Retry-After`;
- `/statistics` y el reparto leen la misma vista, `v_teacher_load`; generar los pasillos de un día
  dos veces no cambia nada.

**Subfase 1C.5 — tareas programadas y correcciones: implementada** (migración `016_scheduler_runs`,
rama `fase-1c5`, sin publicar), probada con las mismas baterías:

- `python -m app.jobs`: generación diaria de pasillos, cierre de sesiones terminadas, finalización
  diaria y limpieza de claves. Cada ejecución queda en `scheduler_runs` y el resumen de la
  administración avisa de las fallidas. Programarlas es un paso manual:
  [docs/tareas-programadas.md](docs/tareas-programadas.md);
- una guardia solo se completa cuando su sesión ha terminado, y quién anuló una ausencia no se
  puede reescribir: lo impone la base;
- el administrador puede liberar o anular las guardias importadas del registro anterior, con motivo;
  confirmar que una guardia se hizo (no es obligatorio, D-07); y ajustar la carga de un profesor;
- en un curso cerrado solo asigna una corrección de administrador con motivo.

**Subfase 1C.6 — calendario y ensayo: terminada en la rama** (migración `017_school_closures`, rama `fase-1c6`,
sin publicar):

- días sin clase, marcados por un administrador: ese día no se generan pasillos ni se registran
  ausencias, y la tarea diaria lo salta
  ([docs/tareas-programadas.md](docs/tareas-programadas.md));
- las imágenes instalan versiones fijas, con sus hashes (`requirements.lock`, `package-lock.json`);
- el despliegue y el rollback se han ensayado enteros en un Docker aislado, con una copia real; los resultados
  y lo que falta por probar están en [docs/acta-despliegue-1c.md](docs/acta-despliegue-1c.md).

**Antes de cualquier despliegue falta**, como mínimo:

- comprobar en el servidor que producción define un `JWT_SECRET` propio y qué revisión de
  Alembic tiene la base (D-JWT);
- identificar la imagen y el commit que hay hoy en producción, por su Id (P-1);
- decidir la estrategia de rollback tras reabrir el servicio y el rol que usaría la versión
  anterior (D-18 y D-30, documentadas en [docs/rollback.md](docs/rollback.md));
- definir `SYNC_API_TOKEN` en el servidor (el preflight HOST lo comprueba, E-15);
- registrar las tareas programadas en el servidor ([docs/tareas-programadas.md](docs/tareas-programadas.md));
- revisar y firmar lo que bloquea la ventana ([acta](docs/acta-despliegue-1c.md)), y desplegar solo con
  autorización expresa.

---

## 🔐 Seguridad

- **Nunca** subas el archivo `.env` real: contiene `JWT_SECRET`, credenciales de
  administrador, SMTP y de EducaMadrid. Está en `.gitignore`; usa `.env.example` como
  plantilla.
- `sync/data/` contiene datos de profesorado y sustituciones (PII) y también está excluido
  del control de versiones.
- `JWT_SECRET` es **obligatorio en producción** (`SUSTITUYE_ENV=production`, el valor que
  fija `docker-compose.yml`): un valor propio, aleatorio y de **32 caracteres o más**. Si
  falta, es más corto o es uno de los valores de ejemplo del repositorio, la API no arranca.
  Para generarlo: `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Al
  cambiarlo se cierran todas las sesiones abiertas.
- Cambia también `ADMIN_PASSWORD`, `SYNC_TRIGGER_TOKEN` y `SYNC_API_TOKEN` por valores largos y aleatorios
  antes de cualquier despliegue real.
- **Copias de seguridad cifradas** (`BACKUP_RECIPIENT`). La exportación (formato 2) incluye
  todos los datos, también los hashes de las contraseñas, y la API **siempre** la cifra con
  [age](https://age-encryption.org) para una clave pública. Sin `BACKUP_RECIPIENT` válido la
  descarga responde 503 y nunca se entrega en claro. Para crear el par de claves, en el equipo
  del custodio de las copias (no en el servidor):

  ```bash
  age-keygen -o sustituye-copias.key   # clave PRIVADA: la guarda el custodio, fuera del servidor
  age-keygen -y sustituye-copias.key   # muestra la clave PÚBLICA (age1...): esa va en BACKUP_RECIPIENT
  ```

  La clave privada **no va nunca al servidor** ni al repositorio: la custodia una persona
  distinta del administrador (Q2) y es la única forma de abrir las copias
  (`age -d -i sustituye-copias.key copia.json.age > copia.json`). Para comprobar una copia sin
  base de datos: `python -m scripts.verify_backup copia.json.age --identity sustituye-copias.key`
  (desde `backend/`). La exportación en formato 1 (JSON en claro) está retirada (410).
- Las contraseñas del profesorado se almacenan con **PBKDF2-SHA256** (310 000 iteraciones);
  los tokens JWT caducan a las 12 horas.
- Confirma que el uso de automatización del servicio `sync` cumple los términos de uso de
  EducaMadrid en tu centro antes de dejarlo desatendido.

---

## 📄 Licencia
MIT License

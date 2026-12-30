# Volver a la versión anterior a la Fase 1C (rollback)

Qué hacer si el despliegue de la Fase 1C falla y hay que volver a la versión anterior. Resume
las secciones 10.1–10.6 del diseño de la Fase 1C. El kit se prepara en el **paso 0**, antes de
la ventana de despliegue, y nunca durante la incidencia.

**Antes de empezar**

- El procedimiento se ha ensayado en un Docker aislado (último apartado), nunca en producción.
  Ejecutarlo en producción exige autorización expresa y un corte comunicado al
  centro.
- Dos decisiones deben estar **tomadas y firmadas ANTES de la ventana** (Q5): D-18 y D-30
  (apartado «Decisiones pendientes»). Sin D-18 no hay caso D: si el servicio ya se reabrió, se
  detiene todo y se pide intervención (P-5).
- El volcado y el delta contienen datos personales. No van al repositorio, ni por correo, ni a
  la nube (diseño 8.6).

## Por qué no basta con «arrancar la imagen anterior» (10.1)

- El `CMD` de la imagen anterior ejecuta `alembic upgrade head && python -m app.seed && uvicorn`.
  - Contra la base de 1C, Alembic no conoce la revisión: el contenedor falla y
    `restart: unless-stopped` lo repite en bucle.
  - Contra una base restaurada en 007 u 008, la semilla **inserta disponibilidades**.
  - Por eso la API anterior se arranca **solo** con `docker-compose.rollback.yml`, cuyo
    `command` es únicamente uvicorn.
- Con `build:` sin `image:`, un `docker compose build` reutilizaba el nombre de la imagen
  anterior, que quedaba sin nombre y se perdía con una limpieza.
  - Desde la Fase 1C.0b, `docker-compose.yml` da a cada servicio construido un nombre propio:
    `sustituye-api`, `sustituye-web` y `sustituye-sync`, con la etiqueta
    `${SUSTITUYE_TAG:-local}`.
  - **Pero la imagen que hoy está en producción se construyó antes**: tiene el nombre por
    defecto de Compose, `<proyecto>-api`, `<proyecto>-web` y `<proyecto>-sync`, donde
    `<proyecto>` es el nombre de la carpeta.
  - Por eso hay que etiquetarla en el paso 0, antes de construir nada.
- El sync guarda su estado fuera de la base (`sync/data/imported_ids.json` y
  `pending_responses.json`) y reimporta lo que no esté en `imported_ids`.

## Kit de rollback (paso 0)

| # | Elemento | Comprobación |
|---|---|---|
| 1 | Imágenes anteriores de `api`, `web` y `sync` etiquetadas `sustituye-<servicio>:pre-1c-<fecha>`, con su Id en el acta | `docker image inspect` encuentra cada una por su Id y por su etiqueta, y es la misma |
| 2 | Etiqueta git `prod-pre-1c` sobre el commit desplegado | Solo si se sabe qué commit es (P-1) |
| 3 | `docker-compose.rollback.yml` (en la raíz del repositorio) | Plantilla sin secretos; los valores se dan en la ventana |
| 4 | Volcado `pg_dump -Fc` del paso 4 con su `sha256` en el acta, y copia de `sync/data/*.json` | `sha256sum` coincide con el acta |
| 5 | Permisos de la versión anterior | Ver «Roles» (D-30) |
| 6 | `backend/scripts/extract_delta.py` (delta del caso D, solo lectura y cifrado) | Probado con datos sintéticos (`tests/integration/test_extract_delta_pg.py`) |

### Etiquetado de las imágenes y del commit

```bash
# 1. Imagen que está en marcha ahora (nombre por defecto de Compose, sin image:)
docker compose images api web sync
docker inspect --format '{{.Image}}' <contenedor-api>        # Id de la imagen en uso

# 2. Etiquetas pre-1c sobre ESA imagen (por Id, no por nombre)
docker tag <id-imagen-api>  sustituye-api:pre-1c-<AAAAMMDD>
docker tag <id-imagen-web>  sustituye-web:pre-1c-<AAAAMMDD>
docker tag <id-imagen-sync> sustituye-sync:pre-1c-<AAAAMMDD>

# 3. Id al acta (con RepoDigests, si los hay)
docker image inspect --format '{{.Id}} {{json .RepoDigests}}' sustituye-api:pre-1c-<AAAAMMDD>

# 4. Etiqueta git, SOLO si se ha verificado qué commit está desplegado (P-1)
git tag -a prod-pre-1c <commit-desplegado> -m "Commit en producción antes de la Fase 1C"
```

**Qué referencia se usa.** El **Id** (`sha256:…`) identifica una imagen construida en el propio
equipo, tenga o no RepoDigests. La forma `nombre:etiqueta@sha256:…` solo vale si ese *digest* sale en
RepoDigests: con el almacén de imágenes *containerd* de Docker sale y coincide con el Id, pero con el
almacén clásico una imagen local no tiene ninguno. Comprobado con Docker 29.6 y Compose 5.3, almacén
*containerd*: Compose acepta el Id, y con un Id que no existe se niega a arrancar sin descargar nada
(`pull_policy: never`).

**Condición P-1, hoy sin cumplir:**

- No está verificado qué commit corresponde a la imagen de producción. `main` y `origin/main`
  están en `5e43461`, pero eso no prueba que sea lo desplegado.
- Hasta verificarlo (por ejemplo, comparando los archivos de la imagen con un commit), no se
  crea `prod-pre-1c` y el rollback no puede darse por preparado.

Después del etiquetado, la versión nueva se construye con su propia etiqueta:
`export SUSTITUYE_TAG=1c-<AAAAMMDD>` y `docker compose build`. La variable debe seguir definida al
migrar y al arrancar. La imagen anterior conserva su nombre `pre-1c`.

**Tras el despliegue, `SUSTITUYE_TAG=1c-<AAAAMMDD>` se deja escrita en `.env`.** El `export` se pierde al cerrar la
terminal, y Compose lee `.env` para completar `docker-compose.yml`. Si falta la variable, Compose usa la etiqueta
`:local`:

- `docker compose up -d` sustituye la versión desplegada por la imagen `:local` que haya, aunque sea antigua. Si no
  hay ninguna, la construye con lo que haya en ese momento en la carpeta.
- `migrate` se detiene sin hacer nada si no existe `sustituye-api:local`. Si existe, migra con ella.

`docker compose config --images` muestra qué imágenes se usarían, sin arrancar nada. En la siguiente actualización
se cambia el valor de `.env`; si además hay un `export`, manda el `export`.

## Casos (10.3)

| Caso | Situación | Qué hacer |
|---|---|---|
| **A** | Fallo antes del paso 7: la base no ha cambiado | Arrancar con `docker-compose.rollback.yml` (nunca con el `CMD` anterior) apuntando a la base actual. Reactivar el sync |
| **B** | Fallo en los pasos 7–8 | La migración es atómica. Comprobar que la revisión es la anotada en el acta (007 u 008) y recuentos = paso 4. Si se hizo la transferencia de propiedad, devolverla con el script inverso generado en el paso 7. Si todo coincide, caso A; si no, caso C |
| **C** | Base migrada, servicio **no** reabierto: pasos 9–11 y **ningún registro** posterior al instante de reapertura del acta (abajo) | Restaurar el volcado en una base **nueva** ([restauracion.md](restauracion.md), diseño 8.5); comprobar la revisión anotada en el acta y los recuentos; arrancar con `docker-compose.rollback.yml` apuntando a ella. La base migrada se renombra `substitutions_failed_1c_<fecha>` y se conserva |
| **D** | Servicio reabierto: tras el paso 12, o antes si ya hay registros posteriores al instante de reapertura | Solo con D-18 firmada. Procedimiento siguiente |

**¿Caso C o D?** Desde el paso 10 `api` y `web` aceptan registros, aunque falten los pasos 11 y 12. Si el
fallo llega en los pasos 10 u 11, se detienen `web` y `api` y se consulta antes de restaurar:

```sql
SELECT kind, count(*) FROM operations WHERE occurred_at > '<instante de reapertura>' GROUP BY kind;
```

Solo `BACKUP_EXPORT` (la copia del paso 11), o nada: caso C. Cualquier otra operación: caso D.
Los cambios de profesorado, horarios, grupos, aulas y disponibilidades no dejan operación: hay que preguntar si
se hizo alguno.

### Arranque con la plantilla

```bash
export API_IMAGE_PRE_1C='sha256:<Id del acta>'
export WEB_IMAGE_PRE_1C='sha256:<Id del acta>'
export SYNC_IMAGE_PRE_1C='sha256:<Id del acta>'
read -rs ROLLBACK_DATABASE_URL && export ROLLBACK_DATABASE_URL   # URL de la base restaurada; no se escribe en ningún archivo
docker compose -f docker-compose.rollback.yml up -d
```

Si falta una variable, Compose se niega a arrancar.

**Permisos después de restaurar.** Tras cada migración o restauración a la revisión 017 o
posterior hay que ejecutar `ops/roles/grants.sql` con `sustituye_migrator`
([restauracion.md](restauracion.md)); sin él la API de 1C se niega a arrancar (comprobación
`[5]`). En una base restaurada en la revisión 007 u 008 **no** se ejecuta: el script necesita las
tablas de 1C, y la versión anterior usa el rol que decida D-30.

**Credencial del sync.** La versión anterior del sync entra como administrador: necesita
`ADMIN_EMAIL` y `ADMIN_PASSWORD` en `.env`, y no usa `SYNC_API_TOKEN`.

## Caso D: lo registrado después de reabrir (10.4)

1. Detener `web`, `api`, `sync` y las tareas programadas.
2. **Extraer el delta, cifrado**, de la base de 1C:
   ```bash
   # La base no publica puertos: se usa la imagen de 1C (SUSTITUYE_TAG) dentro de la red de Compose
   read -rs DELTA_DATABASE_URL && export DELTA_DATABASE_URL   # rol sustituye_backup (ver abajo), servidor «db»
   docker compose run --rm --no-deps -e DELTA_DATABASE_URL -v /ruta/cifrada:/delta api \
       python -m scripts.extract_delta --since <instante de reapertura, p. ej. 2027-01-10T15:00:00+01:00> \
       --output /delta/delta-<fecha>.json.age                 # clave pública: BACKUP_RECIPIENT de .env o --recipient
   ```
   - **`--since`:** el instante de reapertura del acta, anterior a arrancar `api` en el paso 10.
   - **Contenido:** operaciones posteriores con sus `record_changes`; ausencias creadas,
     anuladas o corregidas, con `source` y `external_ref`; asignaciones abiertas, cerradas o
     anuladas; ajustes de carga manuales; y `email_logs`.
   - **Manifiesto:** recuentos y `sha256` en la forma canónica de las copias v2.
   - **Salida 0:** delta extraído.
   - **Salida 2:** acceso incompleto (**P-6**), no escribe nada.
   - **Salida 4:** error, por ejemplo sin clave pública, y no escribe nada.
   - El script nunca escribe en claro, nunca imprime la URL ni datos, y no sobrescribe archivos.
   - **Rol:** el delta incluye datos personales (`observations`, `recipient_email`,
     `error_message`).
     - `sustituye_diag` no puede leer las columnas de correo (permisos por columna de
       `ops/roles/grants.sql`): con él, el script sale con 2 y nombra las columnas que
       faltan.
     - El delta completo se extrae con **`sustituye_backup`** (`pg_read_all_data`: lee todo y no
       escribe nada).
     - No hace falta ningún permiso nuevo.
3. **Sync:** restaurar `sync/data/*.json` del paso 4, con `sync` parado y **antes** del punto 4: la
   plantilla arranca también `sync`. Sin esa copia se para (**P-7**). Las respuestas importadas después del despliegue se vuelven a
   importar en la siguiente ejecución, porque no están en `imported_ids`.
4. Restaurar la base y arrancar la plantilla, como en el caso C.
5. **Altas, anulaciones y correcciones posteriores:** las vuelve a registrar un administrador a
   partir del delta. En la versión anterior, anular es borrar.
6. **Comunicación:** la versión anterior elegirá sustitutos con su algoritmo, y pueden no
   coincidir con los avisados por correo.
   - Con `email_logs` del delta, el centro avisa a los afectados: qué aviso deja de valer y
     quién cubre ahora la sesión.
   - Avisar también al profesorado y a jefatura de que se ha vuelto a la versión anterior y de
     qué registros hay que repetir.
7. **Acta:** qué se perdió, qué se reintrodujo y quién lo hizo.

## Roles en el rollback (10.5)

La versión anterior funcionaba con el superusuario. Es la decisión **D-30**, ver abajo.

## Decisiones pendientes (se deciden ANTES de la ventana, Q5)

No están tomadas. Este documento no elige ninguna.

### D-18: rollback después de reabrir el servicio

- **Pregunta:** ¿acepta el centro restaurar con pérdida de lo registrado tras el despliegue,
  reintroducido después a mano desde el delta (10.4)?
- **Alternativa 1, rollback (caso D):** trabajo manual y avisos a profesores.
- **Alternativa 2, corregir hacia delante sin rollback:** el servicio sigue con el defecto hasta
  la corrección.
- El diseño no da una recomendación técnica: es una decisión del centro. Sin ella firmada, las
  operaciones posteriores a la reapertura son la condición de parada P-5.

### D-30: rol de la versión anterior durante el rollback

- **(a) `sustituye_app`** con los permisos que necesite el código anterior.
  - Su `PUT /absences` y su `DELETE /absences` escriben columnas y borran filas que 1C
    prohíbe.
  - Exige probar la versión anterior con otros permisos.
- **(b) Superusuario, temporalmente**, como estaba.
  - Riesgo aceptado y temporal, que se documenta en el acta.
  - **Recomendación del diseño:** (b) durante el rollback, porque (a) obliga a probar la versión
    anterior con otros permisos en plena incidencia.
- La URL de `ROLLBACK_DATABASE_URL` lleva el rol que se decida.

## Condiciones de parada (10.6): detener y pedir intervención manual

| Id | Condición |
|---|---|
| P-1 | La imagen anterior no existe por su Id del acta, o no se sabe qué commit era |
| P-2 | El `sha256` del volcado no coincide con el acta, o `pg_restore` da cualquier error |
| P-3 | La base restaurada no está en la revisión esperada o sus recuentos difieren del paso 4 |
| P-4 | `history_check` falla en la base restaurada |
| P-5 | Existen operaciones posteriores a la reapertura y no hay decisión D-18 firmada |
| P-6 | No se puede extraer el delta completo (caso D): `extract_delta.py` sale con 2 o con 4 |
| P-7 | No hay copia de `sync/data/*.json` del paso 4 |
| P-8 | La API anterior no arranca con la plantilla (por ejemplo, por permisos) |
| P-9 | Falta espacio en disco para la base nueva conservando la fallida |
| P-10 | Cualquier paso exigiría borrar la base de 1C antes de tener la restauración verificada |

## Lo comprobado en el ensayo (1C.6)

El 29 de diciembre de 2026, en un proyecto de Docker aislado, con la versión anterior construida desde
`5e43461` y la opción (b) de D-30 (superusuario):

- **RB-01:** la plantilla arranca la versión anterior solo con uvicorn, y `availability` no cambia. Vale
  para los casos A, C y D. Del caso B solo se ha probado el script inverso de propiedad.
- **RB-02:** con su `CMD` original, la imagen anterior falla al migrar (`Can't locate revision`) y no toca
  la base en 017. Una base **restaurada** en 008 tampoco le sirve si la imagen se construyó desde
  `5e43461`, que solo conoce hasta la 007: otra razón para usar siempre la plantilla.
- **RB-03 (caso D):** delta extraído y descifrado, volcado restaurado, el sync reimporta lo posterior al
  despliegue y las altas manuales se repiten a partir del delta.
- **RB-04:** se detectan las diez paradas. P-5, P-7 y P-9 no las detecta ningún programa: hay que mirarlo.

Tres avisos que salieron del ensayo:

- **El delta no incluye** los cambios de profesorado, horarios, grupos, aulas ni disponibilidades hechos
  después de reabrir. Si los hubo, se repiten a mano, y antes que las ausencias que dependan de ellos.
- **P-8:** la versión anterior arranca y deja entrar al administrador aunque no llegue a la base. Hay que
  consultar algo, por ejemplo el listado de profesores, para saber que funciona.
- **P-4** solo se aplica a una base en la revisión de 1C: `history_check` no puede leer una base en 007 u 008. Ahí
  valen la revisión y los recuentos (P-3).

Sigue pendiente ensayarlo con la imagen real de producción (P-1).

# Acta de despliegue de la Fase 1C (plantilla)

Se rellena durante la ventana. **Este documento no autoriza nada**: el despliegue real espera una
autorización expresa y por escrito. No se anotan aquí nombres de profesorado, correos, contraseñas,
claves ni URL con credenciales; las personas responsables se indican por su cargo.

El procedimiento es el de la sección 9.6 del diseño. Para volver atrás: [rollback.md](rollback.md).

## 1. Lo que bloquea la ventana

Con una sola fila sin resolver no se empieza.

| Id | Qué falta | Quién lo resuelve | Resultado | Fecha |
|---|---|---|---|---|
| Autorización | Autorización por escrito, fecha y horario del corte | Dirección del centro | | |
| D-18 | ¿Se acepta volver atrás después de reabrir, con pérdida y registro manual desde el delta, o se corrige hacia delante? | Dirección del centro | | |
| D-JWT | Producción define un `JWT_SECRET` propio, de 32 caracteres o más (se anota sí o no, nunca el valor) | Administración del servidor | | |
| Revisión | Revisión de Alembic de la base de producción. Vale `007_email_logs` (la última que conoce `5e43461`) o `008_utc_timestamps`; con otra no se empieza. Se anota: es la que comprueban los casos B y C | Administración del servidor | | |
| P-1 | Qué commit e imágenes hay en producción | Administración del servidor | | |
| Preflight HOST | Sin valores por defecto y con `SYNC_API_TOKEN` definido (E-15) | Administración del servidor | | |
| Claves de las copias | `BACKUP_RECIPIENT` con la clave pública `age1…` en `.env` (se anota sí o no) y custodio disponible, con la clave privada, para los pasos 6 y 11. Sin ella no hay copia v2 ni delta, y el preflight HOST no la comprueba | Administración del servidor y custodio | | |
| Ensayo | Ensayo integral 1C.6 en Docker aprobado | Quien desarrolla | Realizado en Docker aislado; ver el apartado 6. Lo que no cubre sigue pendiente | 2026-12-29 |

**D-30** (rol de la versión anterior durante un rollback) está documentada en
[rollback.md](rollback.md). El diseño recomienda el superusuario, de forma temporal. Opción firmada: ______

Accesos que hay que confirmar antes (9.6):

- [ ] consola del servidor con `docker compose`;
- [ ] superusuario de PostgreSQL;
- [ ] espacio en disco para dos volcados y para una base nueva conservando la anterior;
- [ ] base de ensayo donde restaurar la copia;
- [ ] ubicación de la tarea `EducaMadridSubstitutionSync` en el Programador de tareas.

## 2. Imágenes

| Servicio | Anterior (`pre-1c-<fecha>`): Id | Nueva (`1c-<fecha>`): Id | Commit de la nueva |
|---|---|---|---|
| api | | | |
| web | | | |
| sync | | | |

## 3. Pasos

La columna «Ensayo» es el tiempo medido en el ensayo del 29 de diciembre de 2026, con una base muy pequeña
(volcado de 41 kB) y órdenes encadenadas por un guion. En la ventana real, lo que cuenta es el tiempo de las
personas: no sirve como previsión de la duración del corte.

| Paso | Acción | Comprobación | Ensayo | Inicio | Fin | Resultado | Responsable |
|---|---|---|---|---|---|---|---|
| 0 | Kit de rollback completo, imágenes construidas y etiquetadas; `.env` con `APP_DATABASE_URL` y `BACKUP_RECIPIENT`, y `.env.migrator`, con las contraseñas que se fijarán en el paso 7 | Apartados 1 y 2 rellenos | | | | | |
| 1 | Detener `web` y `api` | `docker compose ps` | 1,2 s | | | | |
| 2 | Deshabilitar la sincronización y las tareas de 1C; detener `sync` | Sin llamadas en los registros | 0,6 s (sin las tareas) | | | | |
| 3 | Sin más conexiones que la del operador | E-13 | 0,9 s | | | | |
| 4 | `pg_dump -Fc` y `sha256`; copia de `sync/data/*.json`; restauración de prueba | Recuentos iguales (apartado 4) | 1,0 s | | | | |
| 5 | Preflight PRE sobre la copia restaurada | Salida 0, o 1 con firma | 1,0 s (salida 1) | | | | |
| 6 | Sobre la copia: roles, transferencia, migración, `grants.sql`, `history_check`, copia v2, verificador y arranque con `sustituye_app` | Sin errores | 6,2 s | | | | |
| 7 | **Producción:** `create_roles.sql`; contraseñas de los cuatro roles con `\password` (el script no las pone); transferencia de propiedad; guardar el script inverso | Propietarios correctos; `sustituye_migrator` y `sustituye_app` entran con su contraseña | 0,7 s | | | | |
| 8 | Migración con `sustituye_migrator` | Revisión `017_school_closures` | 2,1 s | | | | |
| 9 | `grants.sql` y `history_check` | Salida 0; recuentos iguales a los del paso 6 | 0,8 s | | | | |
| 10 | Anotar el **instante de reapertura** y, después, arrancar `api` y `web` nuevas | La autocomprobación pasa; consultas de comprobación | 1,8 s | | | | |
| 11 | Copia v2 y verificador; estadísticas | Verificador 0; iguales a las del paso 6 | 1,0 s | | | | |
| 12 | Reactivar `sync` y su tarea; activar las tareas de 1C | Primera sincronización correcta | 1,6 s (sin las tareas) | | | | |
| 13 | Dejar `SUSTITUYE_TAG=1c-<fecha>` escrita en `.env` | En una terminal nueva, `docker compose config --images` muestra las tres imágenes `1c-<fecha>` | no ensayado | | | | |

Sin el paso 13, la etiqueta se pierde al cerrar la terminal y el siguiente `docker compose up -d` pone en marcha las
imágenes `:local`, o las construye con lo que haya en la carpeta ([rollback.md](rollback.md)).

Instante de reapertura, con zona horaria: ______

Es la hora **justo anterior** a arrancar `api` en el paso 10, no la del paso 12: desde que `api` y `web`
arrancan, cualquiera puede registrar ausencias. Es el `--since` del delta si hubiera que volver atrás.

**Herramientas de Python contra producción** (pasos 3, 7 y 9). La base no publica puertos: se ejecutan
dentro de la red de Compose, con la imagen nueva de la API (`SUSTITUYE_TAG` definida) y `db` como servidor en
la URL. La URL se lee con `read -rs` y se exporta; no se escribe en la orden. En el ensayo no se probaron
con esta forma exacta: conviene repetirlas antes de la ventana.

```bash
# Paso 3, E-13 (PREFLIGHT_DATABASE_URL)
docker compose run --rm --no-deps -e PREFLIGHT_DATABASE_URL -v <carpeta>:/salida api \
    python -m scripts.preflight_migration --phase PROD --allow-production --output-dir /salida
# Paso 7: ops/roles no está en la imagen, el guion entra por la entrada estándar (DATABASE_URL)
docker compose run --rm --no-deps -T -e DATABASE_URL api python - \
    < ops/roles/generate_ownership_transfer.py > transfer_ownership.sql
# Paso 9 (DATABASE_URL, rol sustituye_diag)
docker compose run --rm --no-deps -e DATABASE_URL api python -m app.history_check
```

## 4. Recuentos y hashes

Cada celda lleva el valor del ensayo entre paréntesis; el de la ventana se escribe delante.

| Tabla | Paso 4, original | Paso 4, restaurada | Paso 6 | Paso 9 |
|---|---|---|---|---|
| teachers | (71) | (71) | (71) | (71) |
| timeslots | (35) | (35) | (35) | (35) |
| class_groups | (55) | (55) | (55) | (55) |
| classrooms | (54) | (54) | (54) | (54) |
| availability | (182) | (182) | (182) | (182) |
| assignment_statistics | (77) | (77) | (77) | (77) |
| absences | (83) | (83) | (83) | (83) |
| hallway_duties (desde 009, `hallway_posts`) | (291) | (291) | (291) | (291) |
| email_logs | (1) | (1) | (1) | (1) |
| duty_assignments | no existe | no existe | (300) | (300) |
| school_closures | no existe | no existe | (0) | (0) |

| Archivo | `sha256` |
|---|---|
| Volcado del paso 4 | |
| Copia de `sync/data` del paso 4 | |
| Script de transferencia de propiedad | |
| Copia v2 del paso 11 | |

## 5. Paradas y cierre

Si se cumple una condición P-1 a P-10 ([rollback.md](rollback.md)), se detiene todo y se anota aquí.

| Hora | Paso | Condición | Decisión | Responsable |
|---|---|---|---|---|
| | | | | |

- Resultado de la ventana (desplegado, o caso A, B, C o D): ______
- Hora de reapertura del servicio: ______
- Firma de quien autoriza y de quien ejecuta: ______

## 6. Resultado del ensayo (29 de diciembre de 2026)

Proyecto de Docker aislado, con PostgreSQL 16.14, la copia real cargada en la revisión `008_utc_timestamps` y la
versión anterior construida desde `5e43461`.

| Prueba | Resultado |
|---|---|
| Ventana, pasos 1 a 12 | Sin errores. El preflight PRE sale con 1: tres advertencias (W-02, W-03 y W-04) y cuatro anomalías antiguas (L-01 a L-04) que hay que **firmar** |
| Estadísticas y recuentos | Iguales en la copia y en la base definitiva. `operations` difiere en 1: la exportación hecha antes sobre la copia |
| Carga de cada profesor | Equivalente a la anterior (A, A', B, C y D) |
| Jornada simulada | Sincronización, generación, altas, cambios, anulación, corrección, cierre, finalización y un día sin clase: correcto |
| Carga | 20 usuarios durante 300 s: 5841 peticiones, sin errores; p95 de 27 ms en lecturas y 80 ms en escrituras; 20 altas simultáneas en 0,8 s |
| `history_check`, copia v2 y verificador, delta | Correctos, también después de la prueba de carga |
| RB-01 y casos A, C y D | La versión anterior arranca sin Alembic ni semilla, y `availability` no cambia |
| RB-02 | La imagen anterior con su propio `CMD` falla y no modifica la base |
| RB-04 | Las diez paradas P-1 a P-10 se detectan ([rollback.md](rollback.md)) |

Tras el ensayo, la revisión final cambió textos de documentación, un mensaje de «Días sin clase», los
`.dockerignore` y una prueba. Con las imágenes reconstruidas se repitieron la migración (sin cambios
pendientes), el arranque, las consultas y la copia; no la ventana entera ni la prueba de carga.

**El ensayo no ha probado**, y sigue pendiente:

- una copia reciente de producción, ni la imagen que hay allí de verdad (P-1);
- la ventana ni la vuelta atrás desde `007_email_logs`: el ensayo partió de `008_utc_timestamps`;
- el Programador de tareas y la tarea `EducaMadridSubstitutionSync`: las tareas se lanzaron a mano;
- EducaMadrid y el servidor de correo reales: se usaron sustitutos locales;
- los tiempos, el disco y los accesos del servidor del centro.

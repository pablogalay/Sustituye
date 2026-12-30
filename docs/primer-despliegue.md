# Primer despliegue en un servidor nuevo

Instala la aplicación en un servidor vacío y carga los datos de la versión anterior a partir de su
exportación JSON. Lo hace un guion, en dos variantes equivalentes: `ops/deploy/primer-despliegue.ps1`
(Windows) y `ops/deploy/primer-despliegue.sh` (Linux). Para actualizar un servidor que conserva su base, el
procedimiento es otro: [acta-despliegue-1c.md](acta-despliegue-1c.md).

**No borre el servidor anterior, ni su volumen de datos,** hasta terminar el apartado 5: es la única vuelta
atrás. Si va a usar la misma máquina, clone en una carpeta con **otro nombre** que la anterior: Compose usa ese
nombre para el volumen, y así no se mezclan.

## 1. Qué hace falta

- Docker en marcha, con Compose v2, y conexión a Internet para construir las imágenes (la del
  sync incluye un navegador: unos 2 GB). En Windows, Docker Desktop con contenedores Linux.
- Git, y los puertos 3000 (web) y 8000 (API) libres.
- Del **servidor anterior**, copiados por un medio seguro:

| Qué | Dónde va en el nuevo |
|---|---|
| Exportación JSON (apartado 3) | Fuera de la carpeta del proyecto |
| `sync/config/field_mapping.json` | En la misma ruta |
| `sync/data/imported_ids.json` | En la misma ruta |
| `sync/data/pending_responses.json`, si existe | En la misma ruta |

Los tres archivos del sync no están en Git, y la carpeta `sync/data` hay que crearla. Sin `imported_ids.json`, la primera sincronización volvería a
importar **todas** las respuestas del formulario. Si el centro no usa EducaMadrid, no hacen falta: añada
`-SinEstadoSync` (`--sin-estado-sync` en Linux) al desplegar.

- Una **clave de copias**. El custodio la crea en su propio equipo, no en el servidor, con
  [age](https://age-encryption.org): `age-keygen -o clave-copias.txt`. Muestra la clave pública (`age1…`), que
  es la que va en `.env`. El archivo no sale de su poder: si se pierde, las copias no se pueden abrir.

## 2. Descargar y preparar

```powershell
git clone --branch main https://github.com/pablogalay/Sustituye.git
cd Sustituye
powershell -ExecutionPolicy Bypass -File ops\deploy\primer-despliegue.ps1 preparar
```

```bash
git clone --branch main https://github.com/pablogalay/Sustituye.git
cd Sustituye
bash ops/deploy/primer-despliegue.sh preparar
```

Crea tres archivos con secretos aleatorios, que no se muestran, y no sobrescribe los que existan. Git los ignora.

| Archivo | Contenido | Después |
|---|---|---|
| `.env` | Lo que necesita la aplicación | Se queda |
| `.env.migrator` | Contraseña del rol que migra | Se queda: hace falta al actualizar |
| `.env.deploy` | Contraseñas del superusuario, de diagnóstico y de copias | Se guarda en lugar seguro y se retira del servidor |

Complete `.env` con un editor, sin espacios alrededor del `=`. Si una contraseña de `SMTP_*` o `EDUCAMADRID_*`
lleva `$`, `#`, comillas o espacios, escríbala entre comillas simples: `SMTP_PASSWORD='a$b#c'`. Sin ellas, Docker
Compose la cambiaría.

| Variable | Obligatoria | Valor |
|---|---|---|
| `ADMIN_EMAIL` | Sí | Correo con el que entra la administración |
| `BACKUP_RECIPIENT` | Sí | La clave pública `age1…` |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS`, `SMTP_USE_SSL` | Para enviar correos | Los del servidor anterior |
| `EDUCAMADRID_USERNAME`, `EDUCAMADRID_PASSWORD`, `EDUCAMADRID_SURVEY_URL`, `EDUCAMADRID_SURVEY_ID` | Para sincronizar | Los del servidor anterior |
| `ADMIN_PASSWORD` | Sí, ya generada | Es la contraseña de `ADMIN_EMAIL`. Puede poner otra: 12 o más letras sin acento, cifras, `-` o `_`, sin comillas |
| `JWT_SECRET`, `SYNC_API_TOKEN`, `SYNC_TRIGGER_TOKEN` | Sí, ya generadas | No las cambie ni copie las del servidor anterior |
| `APP_DATABASE_URL` | Sí, ya generada | No la cambie |
| `SUSTITUYE_TAG` | Sí, ya generada | Etiqueta de las imágenes, `1c-<fecha>`. **No la quite**: sin ella, el siguiente `docker compose up -d` arrancaría otras imágenes |

Si prefiere generar un secreto a mano: `openssl rand -hex 32`, uno distinto para cada variable.

## 3. Exportar del servidor anterior

1. Avise de que nadie use la aplicación: lo que se registre después de exportar se pierde.
2. Desactive allí la tarea programada `EducaMadridSubstitutionSync`.
3. Entre como administración y, en «Estadísticas», apartado «Gestión de base de datos», descargue la copia: un archivo
   `backup-<fecha>.json`.
4. Copie **después** los archivos de `sync/data` del apartado 1, para que correspondan al mismo momento.

El JSON contiene datos personales y contraseñas cifradas de todo el profesorado. No lo envíe por correo.

## 4. Desplegar

```powershell
powershell -ExecutionPolicy Bypass -File ops\deploy\primer-despliegue.ps1 desplegar -Json C:\ruta\backup-2027-01-10.json
```

```bash
bash ops/deploy/primer-despliegue.sh desplegar --json /ruta/backup-2027-01-10.json
```

| Paso | Qué hace |
|---|---|
| 1 | Comprueba los requisitos y las variables |
| 2 | Construye las imágenes y valida el archivo JSON, antes de tocar la base |
| 3 | Arranca solo la base y comprueba en qué estado está |
| 4 | Crea los roles y les pone las contraseñas |
| 5 y 6 | Crea la base en la revisión 008, carga el JSON y lo valida |
| 7 y 8 | Pasa la propiedad al rol de migraciones y migra |
| 9 | Aplica los permisos |
| 10 | Comprueba el historial y que cada dato es igual al del JSON |
| 11 y 12 | Arranca la aplicación y comprueba el acceso, las consultas, el sync y una copia cifrada |

Termina con `DESPLIEGUE TERMINADO`. Hasta entonces nadie debe entrar en la aplicación, aunque ya responda.

**Lo habitual es que la primera vez se detenga en el paso 6** para que
alguien lea la validación previa.

### La validación previa

Muestra una línea por hallazgo, con cantidades e identificadores, sin nombres. Todavía no se ha migrado nada.
Antes de aceptar, compruebe que la fecha de exportación y los recuentos de filas que salen en los pasos 2 y 6
son los del centro: un JSON correcto de otro centro también se cargaría.

| Código | Qué significa | Qué hacer |
|---|---|---|
| 0 | Nada que revisar | Continúa solo |
| 1 | Avisos `W-` y anomalías ya conocidas `L-` | Leerlos y, si se aceptan, repetir la orden con `-Aceptar 1` (`--aceptar 1`) |
| 3 | Decisión manual, `M-` | Leer la tabla siguiente y, si se acepta, repetir con `-Aceptar 3` (`--aceptar 3`) |
| 2 | Error `E-`: los datos impiden migrar | No se puede aceptar. Corregir en la aplicación **anterior**, exportar otra vez y empezar de cero (apartado 6) |
| 4 | La comprobación no se ha podido ejecutar | Repetir la orden; si sigue igual, consultar a quien desarrolla |

| Hallazgo | Qué es | ¿Se acepta? |
|---|---|---|
| W-02 | Contadores de carga a cero | Sí |
| W-03 | Guardias que aún no se han celebrado: siguen asignadas | Sí |
| W-04 | Parecen datos de demostración | Solo si se reconocen como datos del centro |
| L-01, L-02, L-03 | Fechas que no corresponden al día de la sesión, dobles guardias, ausentes que figuran trabajando | Sí: se conservan como están, marcados como anteriores |
| L-04 | El contador de alguien no coincide con sus guardias | Sí: se conserva el contador |
| M-01, M-02 | Lo mismo, con casos que no estaban en la copia que se analizó en septiembre de 2026. **Es lo normal** en una exportación más reciente | Sí, tras leerlos |
| M-03 | Alguien figura ausente y con una guardia futura a la vez | Mejor corregirlo en la aplicación anterior y volver a exportar |
| E-04 a E-09, E-11, E-17 | Sesiones mal definidas o solapadas, fechas fuera del curso, sustituto igual al ausente, pesos no válidos, dos guardias a la vez, referencias rotas | No |

Anote qué se aceptó y quién lo decidió.

## 5. Después del despliegue

1. Abra `http://<servidor>:3000`, entre con `ADMIN_EMAIL` y compare con el servidor anterior el profesorado, la
   disponibilidad, las ausencias de esta semana y las estadísticas.
2. Compruebe que un docente entra con su contraseña de siempre.
3. Si se usa EducaMadrid, pulse «Sincronizar ahora» en «Resumen». Solo debe importar respuestas nuevas.
4. Compruebe el correo: registre una ausencia de prueba en una fecha futura, mire en «Registro de correos» que
   figura enviado y que ha llegado, y anúlela. Recibirá el aviso quien salga como sustituto: avíselo antes. Si
   falla, corrija `SMTP_*` como se explica abajo.
5. Registre las tareas programadas: [tareas-programadas.md](tareas-programadas.md), apartado «En un servidor
   nuevo». **Sin ellas los pasillos no se reparten solos.**
6. Haga la primera copia («Estadísticas», «Gestión de base de datos») y pida al custodio que compruebe que puede abrirla.
7. Guarde `.env.deploy` y una copia de `.env` y `.env.migrator` en lugar seguro. Después borre del servidor
   `.env.deploy` y el JSON, y ejecute `docker compose up -d`: vuelve a crear el contenedor de la base sin la
   contraseña del superusuario. Los datos no cambian. El aviso de que `POSTGRES_PASSWORD` no está definida es
   normal desde entonces.
8. Limite el acceso a los puertos 3000 y 8000 a la red del centro, o ponga delante un proxy con HTTPS: por sí
   sola, la aplicación no cifra la conexión.
9. Solo ahora, retire el servidor anterior. Conserve su JSON fuera del servidor el tiempo que decida el centro.

**Si cambia algo en `.env`** más adelante, aplíquelo con `docker compose up -d`. Si desplegó con `-Proyecto`
(`--proyecto`), añada `-p <nombre>` a todas las órdenes de `docker compose`, también en las tareas programadas.

Para repasar la instalación cuando se quiera, sin cambiar datos (la prueba de copia queda anotada en el historial):
`primer-despliegue.ps1 comprobar` o `primer-despliegue.sh comprobar`.

## 6. Si algo falla

**Repita la misma orden.** El guion no borra datos y mira en qué estado está la base para continuar donde se
quedó, también tras un corte de luz. La carga entra entera o no entra.

| Mensaje | Qué hacer |
|---|---|
| Un problema en una variable | Corregirla en `.env` y repetir |
| «no es un JSON», «incompleto» | El archivo está dañado o a medias: descargarlo otra vez |
| «cifrada», «formato 2» | Es una copia de la versión nueva, no una exportación de la anterior: [restauracion.md](restauracion.md) |
| «no es una exportación» | Es de otra versión o le faltan tablas. Exportar desde la aplicación anterior |
| «no contiene respuestas importadas» | `imported_ids.json` no es el del servidor anterior, o está vacío o dañado: copiarlo otra vez |
| «ya tiene otros datos», «no es equivalente al archivo» | Se cargó antes otro archivo. Usar el mismo o empezar de cero |
| «No se puede entrar en la base» | Ya había un volumen con otra contraseña. **No lo borre: puede ser la base anterior.** Clone en una carpeta con otro nombre y empiece por el apartado 2. Si es de esta instalación, recupere el `.env.deploy` original |
| «Falta .env.deploy» | Recuperarlo de donde se guardó. Si se ha perdido y no se ha terminado de desplegar: borrar `.env` y `.env.migrator`, empezar de cero y volver a `preparar` |
| «ya está desplegado» | No hay nada que hacer: no se ha tocado nada |
| «ya se ha usado con esta base» | La base ya estaba migrada y en uso antes de este procedimiento. No la borre; revísela con `comprobar`. Para actualizarla, [acta-despliegue-1c.md](acta-despliegue-1c.md) |
| Un puerto ocupado | Parar el programa que lo usa y repetir |

`primer-despliegue.ps1 estado` (o `.sh estado`) dice en qué punto está la base: `VACIA`, `SIN_CARGAR`,
`CARGADA`, `MIGRADA`, `COMPROBADA`, `TERMINADA`, `EN_USO` o `DESCONOCIDA`. `COMPROBADA` significa que los datos ya se
compararon con el JSON y solo faltaba arrancar y hacer las comprobaciones finales: basta con repetir la orden.

### Empezar de cero

Solo mientras la aplicación no se haya usado en el servidor nuevo: **borra su base entera**. Hágalo solo si
`estado` responde `SIN_CARGAR`, `CARGADA` o `MIGRADA`, o si está seguro de que ese volumen lo creó este despliegue.
Con cualquier otra respuesta, o si `estado` no puede entrar en la base, no lo borre y consulte.

```bash
docker compose down
docker volume ls --filter name=postgres_data   # el de este proyecto: <carpeta en minúsculas>_postgres_data
docker volume rm <carpeta en minúsculas>_postgres_data
```

Después, repita el apartado 4 con el archivo correcto. `.env`, `.env.migrator` y `.env.deploy` siguen valiendo.

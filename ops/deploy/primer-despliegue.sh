#!/usr/bin/env bash
# Primer despliegue en un servidor nuevo a partir del JSON que exporta la versión anterior.
# Procedimiento completo: docs/primer-despliegue.md. En Windows, primer-despliegue.ps1.
#
#   ops/deploy/primer-despliegue.sh preparar [--etiqueta 1c-20270110]
#   ops/deploy/primer-despliegue.sh desplegar --json /ruta/copia.json [--aceptar CÓDIGO] [--sin-estado-sync]
#   ops/deploy/primer-despliegue.sh estado | comprobar
#
# «--proyecto NOMBRE» cambia el nombre del proyecto de Compose (por defecto, el de la carpeta).
# Nunca borra datos. Si se corta, se repite la misma orden: continúa donde estaba.
set -euo pipefail
desde=$PWD
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
export MSYS_NO_PATHCONV=1  # Git Bash no debe tocar las rutas del contenedor

paso() { printf '\n== %s (%s)\n' "$1" "$(date +%H:%M:%S)"; }
fallo() { printf 'NO SE CONTINÚA. %s\n' "$*" >&2; exit 2; }
trap 'codigo=$?; [ $codigo -eq 0 ] || printf "\nInterrumpido con código %s. No se ha borrado nada; véase «Si algo falla» en docs/primer-despliegue.md.\n" "$codigo" >&2' EXIT

orden=${1:-}; [ $# -gt 0 ] && shift
json='' aceptar='' etiqueta="1c-$(date +%Y%m%d)" proyecto='' sin_sync=0
while [ $# -gt 0 ]; do
    case $1 in
        --json|--aceptar|--etiqueta|--proyecto) [ $# -ge 2 ] || fallo "Falta el valor de $1."; valor=$2 ;;&
        --json) json=$valor; shift 2 ;;
        --aceptar) aceptar=$valor; shift 2 ;;
        --etiqueta) etiqueta=$valor; shift 2 ;;
        --proyecto) proyecto=$valor; shift 2 ;;
        --sin-estado-sync) sin_sync=1; shift ;;
        *) fallo "Opción desconocida: $1" ;;
    esac
done

archivos=(-f docker-compose.yml)
[ -f docker-compose.override.yml ] && archivos+=(-f docker-compose.override.yml)
[ -n "$proyecto" ] && archivos=(-p "$proyecto" "${archivos[@]}")
dc() { docker compose "${archivos[@]}" "$@"; }
# Valor de una variable de un archivo .env, sin ejecutarlo.
valor_de() { sed -n "s/^$2=//p" "$1" | tail -1 | tr -d '\r'; }
psql_admin() { dc exec -T db psql -X -q -v ON_ERROR_STOP=1 -U substitutions -d substitutions "$@"; }
# Python de la imagen de la API, en un contenedor de un solo uso, con la URL indicada en $url.
python_api() { DATABASE_URL=$url dc run --rm --no-deps -T -e DATABASE_URL api python "$@"; }
herramienta() { python_api -m scripts.first_deployment "$@"; }

requisitos() {
    command -v docker >/dev/null || fallo 'Falta Docker.'
    docker info >/dev/null 2>&1 || fallo 'Docker no responde. Arránquelo y repita la orden.'
    docker compose version >/dev/null 2>&1 || fallo 'Falta Docker Compose v2.'
}

aleatorio() { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; }
preparar() {
    [[ $etiqueta =~ ^[A-Za-z0-9_.-]+$ ]] || fallo 'La etiqueta solo admite letras, cifras, «.», «_» y «-».'
    for archivo in .env .env.migrator .env.deploy; do [ ! -e "$archivo" ] || fallo "$archivo ya existe: no se sobrescribe. Bórrelo usted si quiere empezar de nuevo."; done
    umask 077
    local app migrador; app=$(aleatorio); migrador=$(aleatorio)
    sed -e "s/@ETIQUETA@/$etiqueta/" -e "s/@APP@/$app/" -e "s/@JWT@/$(aleatorio)/" -e "s/@ADMIN@/$(aleatorio | cut -c1-24)/" \
        -e "s/@DISPARO@/$(aleatorio)/" -e "s/@SYNC@/$(aleatorio)/" ops/deploy/env.plantilla > .env
    printf 'DATABASE_URL=postgresql+psycopg://sustituye_migrator:%s@db:5432/substitutions\n' "$migrador" > .env.migrator
    printf '# Solo para instalar y para las copias. Guárdelo fuera del servidor y bórrelo de aquí al terminar.\nPOSTGRES_PASSWORD=%s\nDIAG_PASSWORD=%s\nBACKUP_PASSWORD=%s\n' \
        "$(aleatorio)" "$(aleatorio)" "$(aleatorio)" > .env.deploy
    echo 'Creados .env, .env.migrator y .env.deploy, con secretos aleatorios que no se muestran.'
    echo 'Complete ahora en .env: ADMIN_EMAIL, BACKUP_RECIPIENT y, si se usan, SMTP_* y EDUCAMADRID_*.'
}

# Lo que necesita la aplicación en marcha: solo .env, porque .env.deploy se retira al terminar.
leer_env() {
    [ -f .env ] || fallo 'Falta .env. Ejecute antes: ops/deploy/primer-despliegue.sh preparar'
    # Lo exportado en la consola tendría prioridad sobre .env sin que se viera.
    unset APP_DATABASE_URL JWT_SECRET ADMIN_EMAIL ADMIN_PASSWORD SYNC_TRIGGER_TOKEN SYNC_API_TOKEN SUSTITUYE_TAG COMPOSE_FILE COMPOSE_PROFILES
    clave_app=$(valor_de .env APP_DATABASE_URL | sed -n 's#^postgresql+psycopg://sustituye_app:\([^@]*\)@db:5432/substitutions$#\1#p')
    url_app="postgresql+psycopg://sustituye_app:$clave_app@db:5432/substitutions"
}

leer_secretos() {
    for archivo in .env .env.migrator .env.deploy; do [ -f "$archivo" ] || fallo "Falta $archivo. Ejecute antes: ops/deploy/primer-despliegue.sh preparar"; done
    leer_env
    POSTGRES_PASSWORD=$(valor_de .env.deploy POSTGRES_PASSWORD); export POSTGRES_PASSWORD
    url_migrador=$(valor_de .env.migrator DATABASE_URL)
    clave_migrador=$(printf '%s' "$url_migrador" | sed -n 's#^postgresql+psycopg://sustituye_migrator:\([^@]*\)@db:5432/substitutions$#\1#p')
    clave_diag=$(valor_de .env.deploy DIAG_PASSWORD); clave_copias=$(valor_de .env.deploy BACKUP_PASSWORD)
    for clave in "$POSTGRES_PASSWORD" "$clave_app" "$clave_migrador" "$clave_diag" "$clave_copias"; do
        [[ $clave =~ ^[A-Za-z0-9_-]{16,}$ ]] || fallo 'Una contraseña de .env, .env.migrator o .env.deploy falta o no vale: 16 o más letras, cifras, «-» o «_».'
    done
    # Con otros signos, Compose y las tareas programadas podrían leer una contraseña distinta de la escrita.
    [[ $(valor_de .env ADMIN_PASSWORD) =~ ^[A-Za-z0-9_-]{12,}$ ]] || fallo 'ADMIN_PASSWORD en .env no vale: 12 o más letras sin acento, cifras, «-» o «_», sin comillas.'
    [ -n "$(valor_de .env SUSTITUYE_TAG)" ] || fallo 'Falta SUSTITUYE_TAG en .env.'
    url_admin="postgresql+psycopg://substitutions:$POSTGRES_PASSWORD@db:5432/substitutions"
}

terminado() { fallo 'Este servidor ya está desplegado: no se ha tocado nada. Para revisarlo: primer-despliegue.sh comprobar'; }
desplegar() {
    [ -n "$json" ] || fallo 'Falta --json con el archivo exportado por la versión anterior.'
    case $json in /*|[A-Za-z]:*) ;; *) json=$desde/$json ;; esac
    [ -f "$json" ] && [ -r "$json" ] || fallo 'No se puede leer el archivo de --json.'
    paso '1. Requisitos y variables'
    requisitos; leer_secretos
    if [ $sin_sync = 0 ]; then
        [ -f sync/config/field_mapping.json ] || fallo 'Falta sync/config/field_mapping.json: cópielo del servidor anterior.'
        [ -f sync/data/imported_ids.json ] || fallo 'Falta sync/data/imported_ids.json: cópielo del servidor anterior; sin él, la primera sincronización volvería a importar todas las respuestas. Si no se usa EducaMadrid, añada --sin-estado-sync.'
    fi

    # Antes de construir nada: en un servidor terminado las imágenes desplegadas no se cambian.
    local marca='' nombre volumen; nombre=$(dc config | sed -n 's/^name: //p')
    volumen=$(docker volume ls -q --filter "label=com.docker.compose.project=$nombre" --filter label=com.docker.compose.volume=postgres_data)
    if [ -n "$volumen" ]; then
        dc up -d --wait db
        marca=$(psql_admin -At -c "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()")
    fi
    case $marca in 'sustituye: primer despliegue terminado'*) terminado ;; esac

    paso '2. Construcción de las imágenes'
    dc build api web sync
    url=$url_admin
    herramienta check-env
    herramienta check-json < "$json"
    if [ $sin_sync = 0 ]; then herramienta check-sync < sync/data/imported_ids.json; fi

    paso '3. Base de datos'
    dc up -d --wait db
    # Una base que ya existía conserva su contraseña: mejor saberlo aquí.
    local estado; estado=$(herramienta state | tr -d '\r') || fallo 'No se puede entrar en la base con la contraseña de .env.deploy. Si el volumen ya existía, no es una instalación nueva.'
    echo "Estado: $estado"
    case $estado in
        TERMINADA) terminado ;;
        EN_USO) fallo 'La aplicación ya se ha usado con esta base: no se han tocado sus datos. Lea «Si algo falla» en docs/primer-despliegue.md.' ;;
        DESCONOCIDA) fallo 'La base tiene datos que no son de este procedimiento: no se ha tocado nada.' ;;
        VACIA|SIN_CARGAR|CARGADA|MIGRADA|COMPROBADA) ;;
        *) fallo 'No se reconoce el estado de la base.' ;;
    esac

    paso '4. Roles y contraseñas'
    psql_admin < ops/roles/create_roles.sql
    # Por la entrada estándar y sin que el servidor anote la orden, ni siquiera si falla.
    psql_admin <<SQL
SET log_statement = 'none'; SET log_min_error_statement = 'panic'; SET log_min_duration_statement = -1; SET log_min_duration_sample = -1; SET log_transaction_sample_rate = 0;
ALTER ROLE sustituye_migrator PASSWORD '$clave_migrador';
ALTER ROLE sustituye_app PASSWORD '$clave_app';
ALTER ROLE sustituye_diag PASSWORD '$clave_diag';
ALTER ROLE sustituye_backup PASSWORD '$clave_copias';
SQL

    if [ "$estado" != MIGRADA ] && [ "$estado" != COMPROBADA ]; then
        paso '5 y 6. Base en la revisión 008 y carga del JSON'
        herramienta load < "$json"
        local codigo=0; herramienta preflight || codigo=$?
        case $codigo in
            0) ;;
            11|13) codigo=$((codigo - 10)); [ "$aceptar" = $codigo ] || fallo "La validación previa pide una decisión. Lea «La validación previa» en docs/primer-despliegue.md y, si se acepta, repita la orden con --aceptar $codigo" ;;
            *) fallo 'La validación previa impide migrar. Lea «La validación previa» en docs/primer-despliegue.md.' ;;
        esac

        paso '7. Propiedad de los objetos'
        # Entero y después ejecutado: si la generación falla, no se aplica nada a medias.
        local transferencia; transferencia=$(python_api - < ops/roles/generate_ownership_transfer.py)
        printf '%s\n' "$transferencia" | psql_admin

        paso '8. Migraciones'
        dc -f docker-compose.ops.yml --profile ops run --rm -T migrate
    fi

    paso '9. Permisos'
    dc exec -T db psql -X -q -v ON_ERROR_STOP=1 -U sustituye_migrator -d substitutions < ops/roles/grants.sql

    paso '10. Comprobación del historial y equivalencia con el JSON'
    local historial; historial=$(python_api -m app.history_check) || { printf '%s\n' "$historial"; fallo 'El historial no pasa la comprobación.'; }
    printf '%s\n' "$historial" | grep -E '^(==|All)'
    # Comprobada una vez, no se repite: desde el paso 11 los datos ya pueden cambiar con el uso.
    [ "$estado" = COMPROBADA ] || herramienta compare < "$json"

    paso '11. Arranque'
    dc up -d --wait
    comprobaciones
    url=$url_admin; herramienta finish
    printf '\nDESPLIEGUE TERMINADO. Siga con «Después del despliegue» en docs/primer-despliegue.md.\n'
}

comprobaciones() {
    paso '12. Comprobaciones finales'
    url=$url_app
    # La API y el sync pueden tardar unos segundos en aceptar conexiones.
    for _ in $(seq 30); do dc exec -T api python -c 'import socket; [socket.create_connection(a, 2) for a in (("127.0.0.1", 8000), ("sync", 8080))]' 2>/dev/null && break; sleep 1; done
    herramienta check
}

case $orden in
    preparar) preparar ;;
    desplegar) desplegar ;;
    estado) requisitos; leer_secretos; url=$url_admin; herramienta state ;;
    comprobar) requisitos; leer_env; export POSTGRES_PASSWORD=''; comprobaciones; echo 'Todo correcto.' ;;
    *) fallo 'Indique preparar, desplegar, estado o comprobar. Véase docs/primer-despliegue.md.' ;;
esac

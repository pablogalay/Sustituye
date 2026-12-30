<#
Primer despliegue en un servidor Windows nuevo a partir del JSON que exporta la versión anterior.
Procedimiento completo: docs/primer-despliegue.md. En Linux, primer-despliegue.sh.

  powershell -ExecutionPolicy Bypass -File ops\deploy\primer-despliegue.ps1 preparar [-Etiqueta 1c-20270110]
  powershell -ExecutionPolicy Bypass -File ops\deploy\primer-despliegue.ps1 desplegar -Json C:\ruta\copia.json [-Aceptar CÓDIGO] [-SinEstadoSync]
  powershell -ExecutionPolicy Bypass -File ops\deploy\primer-despliegue.ps1 estado | comprobar

«-Proyecto NOMBRE» cambia el nombre del proyecto de Compose (por defecto, el de la carpeta).
Nunca borra datos. Si se corta, se repite la misma orden: continúa donde estaba.
#>
param(
    [Parameter(Position = 0)][string]$Orden = '',
    [string]$Json = '', [string]$Aceptar = '', [string]$Etiqueta = "1c-$(Get-Date -Format yyyyMMdd)", [string]$Proyecto = '', [switch]$SinEstadoSync
)
$ErrorActionPreference = 'Stop'
$OutputEncoding = New-Object System.Text.ASCIIEncoding
$desde = (Get-Location).ProviderPath
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).ProviderPath
Set-Location -LiteralPath $repo
[Environment]::CurrentDirectory = $repo

class Parada : System.Exception { [int]$Codigo; Parada([string]$texto, [int]$codigo) : base($texto) { $this.Codigo = $codigo } }
function Show-Paso([string]$texto) { Write-Host ''; Write-Host "== $texto ($(Get-Date -Format HH:mm:ss))" }
function Stop-Despliegue([string]$texto, [int]$codigo = 2) { throw [Parada]::new($texto, $codigo) }

$archivos = @('-f', 'docker-compose.yml')
if (Test-Path docker-compose.override.yml) { $archivos += @('-f', 'docker-compose.override.yml') }
if ($Proyecto) { $archivos = @('-p', $Proyecto) + $archivos }

# Docker escribe su progreso en la salida de errores, que Windows PowerShell tomaría por un fallo: decide el código.
# «Permitidos» son los códigos que trata quien llama; están en $script:codigo.
function Invoke-Docker([string[]]$argumentos, [int[]]$permitidos = @(0), [string]$entrada = $null) {
    $ErrorActionPreference = 'Continue'
    if ($entrada) { $entrada | & docker @argumentos } else { & docker @argumentos }
    $script:codigo = $LASTEXITCODE
    if ($permitidos -notcontains $script:codigo) { Stop-Despliegue "Ha fallado la orden de Docker (código $script:codigo)." $script:codigo }
}
function Invoke-Compose([string[]]$argumentos, [int[]]$permitidos = @(0), [string]$entrada = $null) { Invoke-Docker (@('compose') + $archivos + $argumentos) $permitidos $entrada }
# Un archivo por la entrada estándar, byte a byte: la tubería de PowerShell cambiaría su codificación.
function Send-Archivo([string]$archivo, [string[]]$argumentos, [string]$salida = '') {
    $opciones = @{ FilePath = 'docker'; ArgumentList = (@('compose') + $archivos + $argumentos); RedirectStandardInput = $archivo; NoNewWindow = $true; Wait = $true; PassThru = $true }
    if ($salida) { $opciones.RedirectStandardOutput = $salida }
    $script:codigo = (Start-Process @opciones).ExitCode
    if ($script:codigo -ne 0) { Stop-Despliegue "Ha fallado la orden de Docker (código $script:codigo)." $script:codigo }
}
$psql = @('exec', '-T', 'db', 'psql', '-X', '-q', '-v', 'ON_ERROR_STOP=1', '-d', 'substitutions', '-U')
# Python de la imagen de la API, en un contenedor de un solo uso, con la URL de $env:DATABASE_URL.
$python = @('run', '--rm', '--no-deps', '-T', '-e', 'DATABASE_URL', 'api', 'python')
$herramienta = $python + @('-m', 'scripts.first_deployment')

function Test-Requisitos {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Stop-Despliegue 'Falta Docker.' }
    Invoke-Docker @('info', '--format', '{{.ServerVersion}}') @(0..255) | Out-Null
    if ($script:codigo -ne 0) { Stop-Despliegue 'Docker no responde. Arránquelo y repita la orden.' }
    Invoke-Docker @('compose', 'version') @(0..255) | Out-Null
    if ($script:codigo -ne 0) { Stop-Despliegue 'Falta Docker Compose v2.' }
}

function New-Secreto([int]$bytes = 32) {
    $datos = New-Object byte[] $bytes
    $generador = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generador.GetBytes($datos) } finally { $generador.Dispose() }
    -join ($datos | ForEach-Object { $_.ToString('x2') })
}
function Write-Protegido([string]$nombre, [string]$texto) {
    $ruta = Join-Path $repo $nombre
    [IO.File]::WriteAllText($ruta, '')
    # Solo quien lo ejecuta, los administradores y el sistema.
    & icacls $ruta /inheritance:r /grant:r "*$([Security.Principal.WindowsIdentity]::GetCurrent().User.Value):F" '*S-1-5-32-544:F' '*S-1-5-18:F' | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop-Despliegue "No se han podido restringir los permisos de $nombre." }
    [IO.File]::WriteAllText($ruta, $texto, (New-Object Text.UTF8Encoding $false))
}
function Initialize-Variables {
    if ($Etiqueta -notmatch '^[A-Za-z0-9_.-]+$') { Stop-Despliegue 'La etiqueta solo admite letras, cifras, «.», «_» y «-».' }
    foreach ($nombre in '.env', '.env.migrator', '.env.deploy') { if (Test-Path $nombre) { Stop-Despliegue "$nombre ya existe: no se sobrescribe. Bórrelo usted si quiere empezar de nuevo." } }
    $texto = [IO.File]::ReadAllText((Join-Path $repo 'ops\deploy\env.plantilla')).Replace("`r`n", "`n")
    $valores = [ordered]@{ '@ETIQUETA@' = $Etiqueta; '@APP@' = (New-Secreto); '@JWT@' = (New-Secreto); '@ADMIN@' = (New-Secreto 12); '@DISPARO@' = (New-Secreto); '@SYNC@' = (New-Secreto) }
    foreach ($marca in $valores.Keys) { $texto = $texto.Replace($marca, $valores[$marca]) }
    Write-Protegido '.env' $texto
    Write-Protegido '.env.migrator' "DATABASE_URL=postgresql+psycopg://sustituye_migrator:$(New-Secreto)@db:5432/substitutions`n"
    Write-Protegido '.env.deploy' "# Solo para instalar y para las copias. Guárdelo fuera del servidor y bórrelo de aquí al terminar.`nPOSTGRES_PASSWORD=$(New-Secreto)`nDIAG_PASSWORD=$(New-Secreto)`nBACKUP_PASSWORD=$(New-Secreto)`n"
    Write-Host 'Creados .env, .env.migrator y .env.deploy, con secretos aleatorios que no se muestran.'
    Write-Host 'Complete ahora en .env: ADMIN_EMAIL, BACKUP_RECIPIENT y, si se usan, SMTP_* y EDUCAMADRID_*.'
}

# Valor de una variable de un archivo .env, sin ejecutarlo.
function Get-Valor([string]$archivo, [string]$nombre) {
    $linea = [IO.File]::ReadAllLines((Join-Path $repo $archivo)) | Where-Object { $_.StartsWith("$nombre=") } | Select-Object -Last 1
    if ($linea) { $linea.Substring($nombre.Length + 1) } else { '' }
}
function Get-Clave([string]$url, [string]$rol) { if ($url -match "^postgresql\+psycopg://${rol}:([^@]*)@db:5432/substitutions$") { $Matches[1] } else { '' } }
# Lo que necesita la aplicación en marcha: solo .env, porque .env.deploy se retira al terminar.
function Read-Env {
    if (-not (Test-Path .env)) { Stop-Despliegue 'Falta .env. Ejecute antes: primer-despliegue.ps1 preparar' }
    # Lo definido en la consola tendría prioridad sobre .env sin que se viera.
    foreach ($nombre in 'APP_DATABASE_URL', 'JWT_SECRET', 'ADMIN_EMAIL', 'ADMIN_PASSWORD', 'SYNC_TRIGGER_TOKEN', 'SYNC_API_TOKEN', 'SUSTITUYE_TAG', 'COMPOSE_FILE', 'COMPOSE_PROFILES') { [Environment]::SetEnvironmentVariable($nombre, $null, 'Process') }
    $script:urlApp = "postgresql+psycopg://sustituye_app:$(Get-Clave (Get-Valor '.env' 'APP_DATABASE_URL') 'sustituye_app')@db:5432/substitutions"
    $env:POSTGRES_PASSWORD = ' '
}
function Read-Secretos {
    foreach ($nombre in '.env', '.env.migrator', '.env.deploy') { if (-not (Test-Path $nombre)) { Stop-Despliegue "Falta $nombre. Ejecute antes: primer-despliegue.ps1 preparar" } }
    Read-Env
    $env:POSTGRES_PASSWORD = Get-Valor '.env.deploy' 'POSTGRES_PASSWORD'
    $script:claves = [ordered]@{
        sustituye_migrator = Get-Clave (Get-Valor '.env.migrator' 'DATABASE_URL') 'sustituye_migrator'
        sustituye_app      = Get-Clave (Get-Valor '.env' 'APP_DATABASE_URL') 'sustituye_app'
        sustituye_diag     = Get-Valor '.env.deploy' 'DIAG_PASSWORD'
        sustituye_backup   = Get-Valor '.env.deploy' 'BACKUP_PASSWORD'
    }
    foreach ($clave in @($env:POSTGRES_PASSWORD) + @($script:claves.Values)) {
        if ($clave -notmatch '^[A-Za-z0-9_-]{16,}$') { Stop-Despliegue 'Una contraseña de .env, .env.migrator o .env.deploy falta o no vale: 16 o más letras, cifras, «-» o «_».' }
    }
    # Con otros signos, Compose y las tareas programadas podrían leer una contraseña distinta de la escrita.
    if ((Get-Valor '.env' 'ADMIN_PASSWORD') -notmatch '^[A-Za-z0-9_-]{12,}$') { Stop-Despliegue 'ADMIN_PASSWORD en .env no vale: 12 o más letras sin acento, cifras, «-» o «_», sin comillas.' }
    if (-not (Get-Valor '.env' 'SUSTITUYE_TAG')) { Stop-Despliegue 'Falta SUSTITUYE_TAG en .env.' }
    $script:urlAdmin = "postgresql+psycopg://substitutions:$($env:POSTGRES_PASSWORD)@db:5432/substitutions"
}

function Invoke-Comprobaciones {
    Show-Paso '12. Comprobaciones finales'
    $env:DATABASE_URL = $urlApp
    # La API y el sync pueden tardar unos segundos en aceptar conexiones.
    foreach ($intento in 1..30) {
        Invoke-Compose @('exec', '-T', 'api', 'python', '-c', "import socket;exit(any(socket.socket().connect_ex(a) for a in (('127.0.0.1',8000),(socket.gethostbyname('sync'),8080))))") @(0..255)
        if ($script:codigo -eq 0) { break }
        Start-Sleep -Seconds 1
    }
    Invoke-Compose ($herramienta + 'check')
}

function Stop-Terminado { Stop-Despliegue 'Este servidor ya está desplegado: no se ha tocado nada. Para revisarlo: primer-despliegue.ps1 comprobar' }
function Start-Despliegue {
    if (-not $Json) { Stop-Despliegue 'Falta -Json con el archivo exportado por la versión anterior.' }
    $ruta = [IO.Path]::Combine($desde, $Json)
    if (-not (Test-Path -LiteralPath $ruta -PathType Leaf)) { Stop-Despliegue 'No se puede leer el archivo de -Json.' }
    # Windows PowerShell no sabe entregar por la entrada estándar un archivo con corchetes en la ruta.
    if ("$ruta$repo" -match '[\[\]]') { Stop-Despliegue 'La ruta del JSON o la de esta carpeta tiene corchetes: cámbiele el nombre.' }

    Show-Paso '1. Requisitos y variables'
    Test-Requisitos; Read-Secretos
    if (-not $SinEstadoSync) {
        if (-not (Test-Path sync\config\field_mapping.json)) { Stop-Despliegue 'Falta sync\config\field_mapping.json: cópielo del servidor anterior.' }
        if (-not (Test-Path sync\data\imported_ids.json)) { Stop-Despliegue 'Falta sync\data\imported_ids.json: cópielo del servidor anterior; sin él, la primera sincronización volvería a importar todas las respuestas. Si no se usa EducaMadrid, añada -SinEstadoSync.' }
    }

    # Antes de construir nada: en un servidor terminado las imágenes desplegadas no se cambian.
    $nombre = "$(Invoke-Compose @('config') | Where-Object { $_ -match '^name: ' })".Substring(6)
    if (Invoke-Docker @('volume', 'ls', '-q', '--filter', "label=com.docker.compose.project=$nombre", '--filter', 'label=com.docker.compose.volume=postgres_data')) {
        Invoke-Compose @('up', '-d', '--wait', 'db')
        $marca = "$(Invoke-Compose ($psql + @('substitutions', '-At')) @(0) "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database();")"
        if ($marca.StartsWith('sustituye: primer despliegue terminado')) { Stop-Terminado }
    }

    Show-Paso '2. Construcción de las imágenes'
    Invoke-Compose @('build', 'api', 'web', 'sync')
    $env:DATABASE_URL = $urlAdmin
    Invoke-Compose ($herramienta + 'check-env')
    Send-Archivo $ruta ($herramienta + 'check-json')
    if (-not $SinEstadoSync) { Send-Archivo (Join-Path $repo 'sync\data\imported_ids.json') ($herramienta + 'check-sync') }

    Show-Paso '3. Base de datos'
    Invoke-Compose @('up', '-d', '--wait', 'db')
    $estado = "$(Invoke-Compose ($herramienta + 'state') @(0..255))".Trim()
    if ($script:codigo -ne 0) { Stop-Despliegue 'No se puede entrar en la base con la contraseña de .env.deploy. Si el volumen ya existía, no es una instalación nueva.' }
    Write-Host "Estado: $estado"
    switch ($estado) {
        'TERMINADA' { Stop-Terminado }
        'EN_USO' { Stop-Despliegue 'La aplicación ya se ha usado con esta base: no se han tocado sus datos. Lea «Si algo falla» en docs/primer-despliegue.md.' }
        'DESCONOCIDA' { Stop-Despliegue 'La base tiene datos que no son de este procedimiento: no se ha tocado nada.' }
        default { if ($estado -notin 'VACIA', 'SIN_CARGAR', 'CARGADA', 'MIGRADA', 'COMPROBADA') { Stop-Despliegue 'No se reconoce el estado de la base.' } }
    }

    Show-Paso '4. Roles y contraseñas'
    Send-Archivo (Join-Path $repo 'ops\roles\create_roles.sql') ($psql + 'substitutions')
    # Por la entrada estándar y sin que el servidor anote la orden, ni siquiera si falla.
    $sql = "SET log_statement = 'none'; SET log_min_error_statement = 'panic'; SET log_min_duration_statement = -1; SET log_min_duration_sample = -1; SET log_transaction_sample_rate = 0;`n"
    foreach ($rol in $claves.Keys) { $sql += "ALTER ROLE $rol PASSWORD '$($claves[$rol])';`n" }
    Invoke-Compose ($psql + 'substitutions') @(0) $sql

    if ($estado -notin 'MIGRADA', 'COMPROBADA') {
        Show-Paso '5 y 6. Base en la revisión 008 y carga del JSON'
        Send-Archivo $ruta ($herramienta + 'load')
        Invoke-Compose ($herramienta + 'preflight') @(0..255)
        if ($script:codigo -in 11, 13) {
            $codigo = $script:codigo - 10
            if ($Aceptar -ne "$codigo") { Stop-Despliegue "La validación previa pide una decisión. Lea «La validación previa» en docs/primer-despliegue.md y, si se acepta, repita la orden con -Aceptar $codigo" }
        } elseif ($script:codigo -ne 0) { Stop-Despliegue 'La validación previa impide migrar. Lea «La validación previa» en docs/primer-despliegue.md.' }

        Show-Paso '7. Propiedad de los objetos'
        # Entero y después ejecutado: si la generación falla, no se aplica nada a medias.
        $temporal = [IO.Path]::GetTempFileName()
        try {
            Send-Archivo (Join-Path $repo 'ops\roles\generate_ownership_transfer.py') ($python + '-') $temporal
            Send-Archivo $temporal ($psql + 'substitutions')
        } finally { Remove-Item -LiteralPath $temporal -Force -Confirm:$false }

        Show-Paso '8. Migraciones'
        Invoke-Compose @('-f', 'docker-compose.ops.yml', '--profile', 'ops', 'run', '--rm', '-T', 'migrate')
    }

    Show-Paso '9. Permisos'
    Send-Archivo (Join-Path $repo 'ops\roles\grants.sql') ($psql + 'sustituye_migrator')

    Show-Paso '10. Comprobación del historial y equivalencia con el JSON'
    $historial = Invoke-Compose ($python + @('-m', 'app.history_check')) @(0..255)
    $correcto = $script:codigo -eq 0
    $historial | Where-Object { -not $correcto -or $_ -match '^(==|All)' } | ForEach-Object { Write-Host $_ }
    if (-not $correcto) { Stop-Despliegue 'El historial no pasa la comprobación.' }
    # Comprobada una vez, no se repite: desde el paso 11 los datos ya pueden cambiar con el uso.
    if ($estado -ne 'COMPROBADA') { Send-Archivo $ruta ($herramienta + 'compare') }

    Show-Paso '11. Arranque'
    Invoke-Compose @('up', '-d', '--wait')
    Invoke-Comprobaciones
    $env:DATABASE_URL = $urlAdmin
    Invoke-Compose ($herramienta + 'finish')
    Write-Host ''
    Write-Host 'DESPLIEGUE TERMINADO. Siga con «Después del despliegue» en docs/primer-despliegue.md.'
}

$salida = 0
try {
    switch ($Orden) {
        'preparar' { Initialize-Variables }
        'desplegar' { Start-Despliegue }
        'estado' { Test-Requisitos; Read-Secretos; $env:DATABASE_URL = $urlAdmin; Invoke-Compose ($herramienta + 'state') }
        'comprobar' { Test-Requisitos; Read-Env; Invoke-Comprobaciones; Write-Host 'Todo correcto.' }
        default { Stop-Despliegue 'Indique preparar, desplegar, estado o comprobar. Véase docs/primer-despliegue.md.' }
    }
} catch {
    $salida = 1
    if ($_.Exception -is [Parada]) { $salida = $_.Exception.Codigo }
    Write-Host "NO SE CONTINÚA. $($_.Exception.Message)"
    Write-Host 'No se ha borrado nada; véase «Si algo falla» en docs/primer-despliegue.md.'
} finally {
    # Las claves no se quedan en la consola.
    Remove-Item Env:\DATABASE_URL, Env:\POSTGRES_PASSWORD -ErrorAction SilentlyContinue
    Set-Location -LiteralPath $desde
}
exit $salida

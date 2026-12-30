# Tareas programadas

Cómo ejecutar cada día las tareas de la Fase 1C.5 con el Programador de tareas de Windows del
equipo donde corre Docker. **Este documento no crea ninguna tarea:** los comandos de registro los
ejecuta una persona, una sola vez, después de desplegar la revisión `017_school_closures`.

## Qué hace cada tarea

| Tarea | Comando dentro del contenedor `api` | Cuándo | Si falla |
|---|---|---|---|
| Generación diaria | `python -m app.jobs daily-generation` | L-V, al terminar la sincronización de las 07:19 | La repite el respaldo de las 07:45 |
| Respaldo | la misma, con `--trigger CATCH_UP` | L-V 07:45 | Generar los pasillos a mano desde la aplicación |
| Cierre de sesiones | `python -m app.jobs session-close` | L-V, cada 15 minutos de 08:30 a 16:00 | Lo recoge la siguiente |
| Finalización | `python -m app.jobs daily-finalize` | Todos los días a las 23:00 | Lo recoge la del día siguiente |
| Limpieza de claves | `python -m app.jobs idempotency-cleanup` | Domingos a las 22:00 | Lo recoge la de la semana siguiente |

- **Generación:** crea los puestos de pasillo del día y reparte las guardias. Solo se hace una vez al
  día: si ya hay un éxito, la segunda ejecución queda `SKIPPED` y no escribe nada más.
- **Cierre y finalización:** pasan a «completada» las guardias de sesiones terminadas. Ninguna regla
  depende de que se ejecuten, porque la aplicación decide por la hora.
- **Limpieza:** borra las claves de envíos repetidos con más de 30 días.

Todas se pueden repetir sin peligro. Si dos ejecuciones de la misma tarea coinciden, la segunda queda
`SKIPPED`. El comando termina con 0 si la tarea se hizo o no hacía falta, y con 1 si falló.

## Festivos y otros días sin clase

Un administrador los marca en la aplicación, en **Días sin clase**, por días sueltos o por rangos
(los fines de semana no hacen falta). En un día marcado:

- la generación diaria queda `SKIPPED` con el código `school_closed` y no crea nada;
- no se pueden generar pasillos a mano, ni registrar ausencias, ni mover una a ese día;
- las respuestas de EducaMadrid para ese día quedan en la lista de pendientes, con el motivo.

Las tareas programadas no se desactivan: ellas mismas comprueban el calendario.

Un día ya marcado conserva su motivo aunque se vuelva a marcar con otro, y la aplicación lo dice. Para
cambiarlo, quite la marca y vuelva a ponerla.

**Si el día ya tiene pasillos o ausencias**, la aplicación no deja marcarlo hasta que se anulen:
las ausencias en **Sustituciones** y los pasillos en **Guardias de pasillo**, con «Anular los
pasillos del día». Así ninguna guardia de ese día cuenta en la carga. Dos límites:

- los puestos anulados no se recuperan, aunque después se quite la marca. Los de sesiones que aún no
  se habían generado sí se crean mientras el día no esté marcado: márquelo justo después de anular;
- si hoy ya ha terminado alguna sesión con guardias, el día no se puede marcar.

Un festivo que **no** se haya marcado genera pasillos como cualquier día lectivo.

## Dónde se ve el resultado

- El **resumen** de la administración avisa de las tareas fallidas, de una generación hecha sin la
  sincronización y de las guardias que solo puede corregir un administrador. El aviso
  desaparece con otra ejecución correcta, con los pasillos generados a mano o al acabar ese día; el
  de las guardias por corregir, solo al acabar el día.
- `GET /admin/scheduler-runs` devuelve las ejecuciones de los últimos siete días.
- El motivo técnico de un fallo está en la salida del comando.

La aplicación no puede avisar de una tarea que **no llegó a ejecutarse**, por ejemplo con el equipo
apagado. `-StartWhenAvailable` la lanza al volver a encenderlo.

## Tarea de la mañana

La generación va después de la sincronización, haya ido bien o mal (D-20): los pasillos tienen que
estar a las 08:25. Las ausencias que entren más tarde recalculan su propia sesión.

Guarde este guion como `manana.ps1`, fuera del repositorio, y ajuste la ruta:

```powershell
$repo = 'C:\ruta\AppGema'
Set-Location $repo
$sync = 'OK'
try { & "$repo\sync\scripts\trigger_sync.ps1" } catch { $sync = 'FAILED' }
docker compose exec -T api python -m app.jobs daily-generation --trigger SCHEDULED --sync-status $sync
exit $LASTEXITCODE
```

La sincronización puede tardar casi 4 minutos y su tarea actual tiene un límite de 5. Por eso la
mañana necesita **una tarea propia de 15 minutos**, y hay que quitar las 07:19 de la tarea
`EducaMadridSubstitutionSync`, que conserva las demás horas. Si se quedara en las dos, una de las
sincronizaciones respondería 409 y la generación quedaría marcada como hecha sin sincronizar.

## Registro (lo ejecuta una persona)

En PowerShell, con el usuario que inicia Docker:

```powershell
$repo = 'C:\ruta\AppGema'
$laborables = 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'
$ajustes = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15)

function New-JobAction([string]$argumentos) {
    New-ScheduledTaskAction -Execute 'docker.exe' -WorkingDirectory $repo `
        -Argument "compose exec -T api python -m app.jobs $argumentos"
}

# 1. Mañana: sincronización y generación
Register-ScheduledTask -TaskName 'Sustituye-Manana' -Settings $ajustes `
    -Action (New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -File "C:\ruta\manana.ps1"') `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $laborables -At '07:19')

# 2. Respaldo de la generación
Register-ScheduledTask -TaskName 'Sustituye-Respaldo' -Settings $ajustes `
    -Action (New-JobAction 'daily-generation --trigger CATCH_UP') `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $laborables -At '07:45')

# 3. Cierre de sesiones cada 15 minutos, de 08:30 a 16:00
$cierre = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $laborables -At '08:30'
$cierre.Repetition = (New-ScheduledTaskTrigger -Once -At '08:30' -RepetitionInterval (New-TimeSpan -Minutes 15) `
    -RepetitionDuration (New-TimeSpan -Hours 7 -Minutes 30)).Repetition
Register-ScheduledTask -TaskName 'Sustituye-Cierre' -Settings $ajustes `
    -Action (New-JobAction 'session-close --trigger SCHEDULED') -Trigger $cierre

# 4. Finalización diaria
Register-ScheduledTask -TaskName 'Sustituye-Finalizacion' -Settings $ajustes `
    -Action (New-JobAction 'daily-finalize --trigger SCHEDULED') -Trigger (New-ScheduledTaskTrigger -Daily -At '23:00')

# 5. Limpieza semanal
Register-ScheduledTask -TaskName 'Sustituye-Limpieza' -Settings $ajustes `
    -Action (New-JobAction 'idempotency-cleanup --trigger SCHEDULED') `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At '22:00')
```

### En un servidor nuevo

Además de las cinco tareas anteriores:

**Sincronización del resto del día.** En un servidor nuevo no existe `EducaMadridSubstitutionSync`. Se registra ya
sin las 07:19, que hace la tarea de la mañana (no use para esto `sync/scripts/register_task_scheduler.ps1`, que las
incluye):

```powershell
$horas = @('10:10', '13:33', '16:02' | ForEach-Object { New-ScheduledTaskTrigger -Weekly -DaysOfWeek $laborables -At $_ })
$horas += New-ScheduledTaskTrigger -Weekly -DaysOfWeek Saturday, Sunday -At '20:02'
Register-ScheduledTask -TaskName 'EducaMadridSubstitutionSync' -Trigger $horas `
    -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd -ExecutionTimeLimit (New-TimeSpan -Minutes 5)) `
    -Action (New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$repo\sync\scripts\trigger_sync.ps1`"")
```

**Hora local todo el año.** Algunas versiones de Windows guardan la hora de estas órdenes en UTC, y tras el cambio
de hora la tarea se ejecutaría una hora antes o después. Esto la deja en hora local:

```powershell
foreach ($tarea in Get-ScheduledTask -TaskName 'Sustituye-*', 'EducaMadridSubstitutionSync' -ErrorAction SilentlyContinue) {
    foreach ($inicio in $tarea.Triggers) { $inicio.StartBoundary = ([datetime]$inicio.StartBoundary).ToString('s') }
    Set-ScheduledTask -InputObject $tarea
}
```

**Centro sin EducaMadrid.** No registre esa tarea ni use `manana.ps1`: la mañana es solo la generación. Con
`manana.ps1`, el resumen avisaría cada día de que la sincronización ha fallado.

```powershell
Register-ScheduledTask -TaskName 'Sustituye-Manana' -Settings $ajustes -Action (New-JobAction 'daily-generation --trigger SCHEDULED') `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $laborables -At '07:19')
```

### En Linux

Guarde este guion como `/usr/local/bin/sustituye-manana`, con permiso de ejecución, y ajuste la ruta:

```bash
#!/bin/bash
cd /ruta/Sustituye || exit 1
# 0: todo importado; 1: importado, con respuestas por revisar; otro: no se ha sincronizado
docker compose exec -T sync python -m educamadrid_sync.run; case $? in 0|1) sync=OK ;; *) sync=FAILED ;; esac
docker compose exec -T api python -m app.jobs daily-generation --trigger SCHEDULED --sync-status $sync
```

En un centro sin EducaMadrid, quite la línea de `sync` y `--sync-status $sync`, y no ponga las cuatro líneas de
`educamadrid_sync` del archivo siguiente. Con `crontab -e`, en la cuenta que maneja Docker y con el servidor en la hora de
Madrid (`timedatectl set-timezone Europe/Madrid`):

```
19 7 * * 1-5          /usr/local/bin/sustituye-manana
45 7 * * 1-5          cd /ruta/Sustituye && docker compose exec -T api python -m app.jobs daily-generation --trigger CATCH_UP
30,45 8 * * 1-5       cd /ruta/Sustituye && docker compose exec -T api python -m app.jobs session-close --trigger SCHEDULED
*/15 9-15 * * 1-5     cd /ruta/Sustituye && docker compose exec -T api python -m app.jobs session-close --trigger SCHEDULED
0 16 * * 1-5          cd /ruta/Sustituye && docker compose exec -T api python -m app.jobs session-close --trigger SCHEDULED
0 23 * * *            cd /ruta/Sustituye && docker compose exec -T api python -m app.jobs daily-finalize --trigger SCHEDULED
0 22 * * 0            cd /ruta/Sustituye && docker compose exec -T api python -m app.jobs idempotency-cleanup --trigger SCHEDULED
10 10 * * 1-5         cd /ruta/Sustituye && docker compose exec -T sync python -m educamadrid_sync.run
33 13 * * 1-5         cd /ruta/Sustituye && docker compose exec -T sync python -m educamadrid_sync.run
2 16 * * 1-5          cd /ruta/Sustituye && docker compose exec -T sync python -m educamadrid_sync.run
2 20 * * 0,6          cd /ruta/Sustituye && docker compose exec -T sync python -m educamadrid_sync.run
```

### Comprobación

```powershell
Get-ScheduledTask -TaskName 'Sustituye-*' | Get-ScheduledTaskInfo | Select-Object TaskName, LastRunTime, LastTaskResult, NextRunTime
```

## Ejecución a mano

```powershell
docker compose exec -T api python -m app.jobs daily-finalize
docker compose exec -T api python -m app.jobs daily-generation --date 2026-10-05
```

`--date` admite hoy o un día posterior, nunca uno pasado.

## Durante un despliegue o una restauración

Desactive las tareas antes de abrir la ventana y actívelas al terminar:

```powershell
Get-ScheduledTask -TaskName 'Sustituye-*' | Disable-ScheduledTask
Get-ScheduledTask -TaskName 'Sustituye-*' | Enable-ScheduledTask
```

Si alguna se ejecutara a mitad de la ventana, no escribiría nada: comprueba primero la revisión de la
base y su propio rol, igual que la API al arrancar.

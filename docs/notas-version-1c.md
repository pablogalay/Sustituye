# Qué cambia en esta versión

Para jefatura de estudios y profesorado. La aplicación se usa igual que antes, con las mismas pantallas y los
mismos datos. La diferencia principal es que ahora **conserva la historia**: lo que ocurrió no se borra ni se
reescribe, y cada corrección queda anotada.

## Lo nuevo

- **Días sin clase.** Una pantalla para marcar festivos y otros días sin clase. En ellos no se reparten
  pasillos ni se admiten ausencias. Los fines de semana no hace falta marcarlos.
- **Pasillos fijos.** Las guardias de pasillo se reparten solas cada mañana lectiva y ya no cambian al volver a
  mirar la pantalla. También se pueden generar con un botón, y anular los de un día entero.
- **Correcciones en el historial.** Se puede corregir quién hizo de verdad una guardia ya pasada, o si no se
  hizo, y confirmarla. Se pide el motivo.
- **Ajustar carga.** En «Estadísticas» se puede sumar o restar carga a una persona, con su motivo.
- **Respuestas de EducaMadrid por revisar.** El resumen muestra las respuestas del formulario que no se han
  podido importar y por qué. Se vuelven a intentar en cada sincronización.
- **Avisos en el resumen** si una tarea automática no se ha ejecutado o ha fallado.

## Lo que cambia en el día a día

| Antes | Ahora |
|---|---|
| Una ausencia se **eliminaba** y desaparecía | Se **anula**: sale de la lista y se avisa a quien la cubría, pero queda guardada |
| Se podía eliminar en cualquier momento | No se anula cuando la hora ya ha terminado: se corrige en el historial |
| Solo la administración podía retirarla | Cada docente puede anular su propia ausencia antes de que termine la hora |
| Cambiar la fecha o la hora modificaba la ausencia | Se anula la anterior y se crea otra unida a ella. En pantalla se hace igual |
| Una ausencia de un día pasado recibía sustituto | Se registra sin sustituto; quién la cubrió se anota después |
| Al cambiar algo ya terminado no se pedía nada | Se pide un motivo |
| Los pasillos se calculaban al abrir la pantalla | Hasta que se reparten, aparece «Sin generar» |
| Se avisaba por correo a quien recibía una guardia | También se avisa a quien deja de tenerla |
| La copia de seguridad era un archivo legible | Va **cifrada** (`.json.age`): solo la abre quien custodia la clave |
| Se podía eliminar a un docente que solo tenía pasillos | Si tiene cualquier guardia registrada, no se elimina |

## Lo que se ha retirado

- **Restaurar desde la pantalla.** El botón «Restaurar» sigue a la vista, pero la aplicación lo rechaza cuando
  ya hay historial, para no perderlo, y tampoco admite los archivos JSON antiguos. Una restauración la hace
  quien administra el servidor ([restauracion.md](restauracion.md)). Los datos de la versión anterior se cargan
  una sola vez, al instalar ([primer-despliegue.md](primer-despliegue.md)).
- **Borrar los datos con «Empezar nuevo curso».** La tarjeta sigue a la vista, pero ya no borra: responde que no
  está disponible. El cambio de curso llegará en una versión posterior.

## Conviene saber

- Los datos anteriores se conservan. Las guardias ya pasadas aparecen como importadas del registro anterior y sin
  verificar, porque entonces no se anotaba si se hacían. Se pueden confirmar o corregir.
- El registro de correos empieza vacío si la aplicación se instala en un servidor nuevo: la exportación de la
  versión anterior no lo incluye.
- El curso abierto es 2026-2027. No se admiten fechas a partir del 1 de septiembre de 2027 hasta que exista
  el cambio de curso.

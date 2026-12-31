# Pasar el CI a un equipo dedicado

Hoy los runners comparten 8 núcleos con desarrollo, test, producción y observabilidad. Casi las mismas 3.937 pruebas
tardaron 514 s en un run y 1.079 s en otro (30 y 31 de diciembre de 2026).

**Qué se mueve:** `solvershub-ci` y `solvershub-ci-2` (agent-core). Los del panel, la app y los `livianos` pueden seguir igual.

## Requisitos del equipo

- Linux x64, sin servicios de producción ni sus credenciales: agent-core es público y sus jobs ejecutan código de las PR.
- Punto de partida para dos runners: 12 núcleos o más, 32 GB de RAM y 100 GB de SSD libres. Cada integración usa 5 workers
  más Postgres. Con 8 núcleos, un solo runner. Es una estimación; se confirma con el paso 5.
- Python 3.12 con `venv` (como `python3`), Docker, `git`, `curl`, `jq` y `gh`. `uv` se instala solo si falta.
- Un usuario propio en el grupo `docker`. Ese grupo equivale a root: otra razón para no compartir el equipo.

## Pasos

1. En GitHub: agent-core → Settings → Actions → Runners → New self-hosted runner. Sigue los comandos de esa pantalla en el
   equipo nuevo. El token dura una hora: no lo pegues en un chat ni en un archivo del repo.
2. Nombre `solvershub-ci-dedicado-1`, con las etiquetas por defecto (`self-hosted`, `linux`, `x64`): `ci.yml` no cambia.
   No le pongas `livianos`.
3. Instálalo como servicio: `sudo ./svc.sh install <usuario>` y `sudo ./svc.sh start`. Repite en otra carpeta para el segundo.
4. En el equipo actual, sin runs en curso, detén los dos viejos (`sudo ./svc.sh stop` en `~/actions-runner` y
   `~/actions-runner-2`). No los desregistres todavía.
5. Relanza un CI de develop y mira el tiempo del paso de integración. Meta: mediana bajo 6 min en la PR y bajo 9 min en develop.
   La primera corrida es más lenta porque descarga imágenes y llena la caché de `uv`.
6. Tras una semana estable, desregistra los viejos con `./config.sh remove`.

**Volver atrás:** `sudo ./svc.sh start` en las dos carpetas viejas y detener los nuevos.

## Mientras no haya equipo

Los renders de video, Blender y las suites locales compiten con el CI por los mismos núcleos. Conviene lanzarlos cuando no haya
un merge en curso. Un tercer runner en el mismo equipo empeora la saturación.

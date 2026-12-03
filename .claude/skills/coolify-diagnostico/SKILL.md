---
name: coolify-diagnostico
description: >
  Diagnóstico de solo lectura del Coolify local de SolversHub (test y producción): qué commit
  corre cada recurso, si el contenedor está sano, por qué falló un build, qué imágenes quedan
  para restaurar. Úsala ante "¿qué hay desplegado?", "el deploy falló", "el worker no levanta",
  "está caído test/prod" o antes de desplegar. No modifica nada. Aloja el script `coolify.sh`
  que usan también `desplegar-test-agent-core` y `desplegar-produccion`.
---

# Diagnóstico de Coolify (solo lectura)

Todo sale de `scripts/coolify.sh`, que lee Docker y la base de Coolify (`coolify-db`); no
necesita token (solo `deploy`, y solo para test). Alias: test = `api worker beat conector panel
landing`; producción = `p-api p-worker p-beat p-panel p-landing`; también acepta un UUID.

```bash
S=.claude/skills/coolify-diagnostico/scripts/coolify.sh
$S inventario            # entorno · uuid · nombre · commit · estado, de test y producción
$S estado api            # contenedor, entorno, commit, reinicios, último deploy
$S fallo api             # cola del log del último deploy
$S imagenes api          # imágenes del recurso, incluidas las sin etiqueta
$S verificar-test        # semáforo completo de test (exit 1 si algo falla)
$S verificar-prod        # semáforo de producción, solo lectura
```

## Reglas para leer los resultados

- **El nombre engaña, el UUID no.** La app, el worker y el beat de producción se llaman
  `agent-core-test*` por herencia. Confirmar siempre el entorno por la etiqueta
  `coolify.environmentName`, que `estado` imprime.
- **El commit del contenedor** sale de su variable `SOURCE_COMMIT`. Si API, worker, beat y
  conector no coinciden, quedó un despliegue a medias.
- **"finished" de Coolify no es sano.** Un deploy puede figurar `finished` con el contenedor
  muerto por una migración pendiente o un import roto: `docker logs <contenedor>`.
- **Con el deploy fallido el contenedor viejo sigue vivo**; no hay caída, solo nada nuevo.
- **Un cero en el log del túnel no prueba nada** (el resumen diario contó «0 cortes» durante una
  caída real): mirar la respuesta HTTP de `www` y `app`.
- Producción usa la base `agent_core_prod`; test, `agent_core`. Ambas viven en Postgres
  distintos (`huvhzaxim…` prod, `48h2r2la…` test).

## Árbol de diagnóstico

| Síntoma | Mirar | Causa frecuente |
| --- | --- | --- |
| Build `failed` | `$S fallo <alias>` | timeout de red a pip o GitHub (reintentar); dependencia sin fijar |
| Contenedor reiniciando | `docker logs --tail 80 <c>` | migración pendiente, import roto, env faltante |
| Worker sin latido | `agentcore_worker_heartbeat_age_seconds`, `docker ps` | worker abajo o en otro commit; ver runbook de observabilidad |
| API no encola | logs de la API | Redis/worker; tras un `restart` con kombu 5.7.0 sin `packaging` (core#678) |
| Conector sin responder | `$S estado conector` | imagen vieja (no se redesplegó con el resto) o dos contenedores vivos |
| `app.solvershub.site` da 530 | `pgrep -c -x cloudflared`, HTTP de www y app | túnel caído por DNS en el arranque; revisar el watchdog (`~/.cloudflared/watchdog-solvershub*.sh`) |
| Panel 200 pero login falla | `AGENT_CORE_API_URL` del panel de test (`http://172.18.0.1:3013`) | API en otro puerto o caída |
| Disco lleno | `df -h /`, `docker system df` | imágenes y caché de build (ver abajo) |

## Restaurar una imagen anterior (cuando un rebuild dejó test o prod roto)

`restart` y los deploys reconstruyen, pero las imágenes sin etiqueta del build anterior siguen en
disco. `$S imagenes <alias>` las lista. La restauración que funcionó (2026-11-03) fue recrear el
contenedor con `docker run` desde la imagen vieja copiando env, labels de caddy, el volumen
`tenants-data`, el puerto (`3013` en test) y el healthcheck de la API. Es una escritura sobre el
entorno: **pedir permiso al dueño**, y en producción lo hace él.

## Espacio

La máquina vive con el disco raíz casi lleno. Antes de purgar imágenes (`docker image prune`),
conservar la del despliegue anterior de cada recurso: es el rollback. `docker system df` indica
lo reclamable; los datos nuevos conviene mandarlos a `/mnt/data-ext4` (ver `solvershub-infra`).

## Lo que NO hace esta skill

Desplegar (`desplegar-test-agent-core`), desplegar producción (`desplegar-produccion`), ni
modificar variables de Coolify. Los env van cifrados en su base: nunca por SQL.

---
name: obs-alerta
description: >
  Triage de una alerta de observabilidad de SolversHub (las 16 reglas de Grafana → Slack):
  ejecuta el primer paso del runbook con comandos de solo lectura y dice qué mirar después. Úsala
  cuando llegue una alerta a `#alertas-test` o `#alertas-prod` («Worker sin latido», «Mensajes en
  la DLQ», «Tasa de 5xx», «Contenedor caído», «Disco…», «Observabilidad ciega»…) o el dueño pregunte
  «¿qué pasó?». Complementa a `incident` (postmortem) y `coolify-diagnostico` (estado de despliegue).
argument-hint: "<nombre o uid de la alerta> [test|prod]"
---

# Triage de una alerta

La fuente de verdad es `docs/runbooks/observabilidad.md` §4 (señal → primer paso → siguiente).
Esta skill la vuelve ejecutable. **Solo lectura**: cualquier corrección (reiniciar, re-encolar,
borrar imágenes, tocar producción) se propone y la autoriza el dueño. En producción, Claude
diagnostica y el dueño actúa.

## Método (siempre igual)

1. **Entorno primero**: la alerta lleva `env`. Test → canal `#alertas-test`; prod/host/infra →
   `#alertas-prod`. No mezclar conclusiones entre entornos.
2. **¿Sigue ocurriendo?** Comprobar el estado actual antes de investigar el pasado.
3. **¿Hubo un despliegue?** `S=.claude/skills/coolify-diagnostico/scripts/coolify.sh; $S inventario`
   y `$S estado <alias>`: la causa más frecuente es el último deploy (commit distinto entre
   recursos, build fallido, restart que reconstruyó).
4. Seguir la fila de la tabla. Parar en el primer hallazgo concluyente; no recorrer todo.
5. Reportar: **qué dispara, desde cuándo, causa probable con la evidencia leída, qué falta
   confirmar, acción propuesta y quién la ejecuta.**

## Alertas y primeros pasos (uid → comandos)

`C=$(docker ps --format '{{.Names}}' | grep -m1 ^tr0vpdei)` para la API de test (para prod:
`^ggzjdyc`; worker test `^uqfcdd`, prod `^wv6kyc`; beat test `^set9kg`, prod `^hwh7s5`).

| Alerta (uid) | Primer paso, solo lectura | Si confirma |
| --- | --- | --- |
| **Worker sin latido** (`sh-worker-latido`, > 180 s) | `$S estado worker`; `curl -s http://127.0.0.1:3013/healthz/deep` (`worker` ok/no); `docker logs --tail 80 <worker>` | contenedor abajo → Coolify/redeploy; arriba y sin latir → Celery sin conexión a Redis o beat parado (`$S estado beat`). El latido lo escribe el beat vía worker cada minuto |
| **Mensajes en la DLQ** (`sh-dlq`, > 0 por 5 min) | panel → DLQ del negocio afectado (motivo de cada entrada); `docker logs <API> \| grep -i dlq` | corregir la causa y re-encolar desde el panel. Ojo: las entradas sembradas por escenarios de prueba no cuentan (`dlq_pendientes`) |
| **Base de datos o Redis caídos** (`sh-dependencia`) | `curl -s :3013/healthz/deep` dice cuál; `docker ps` del Postgres/Redis del entorno | Postgres/Redis: estado, disco y memoria. La API sigue viva (`/healthz` no depende de ellos) |
| **Webhook lento** (`sh-webhook-p99`, p99 > 1 s) | Tempo: spans lentos de `POST /webhooks/*`; `docker stats --no-stream` | el webhook solo encola: suele ser Redis o la base. Meta reintenta → riesgo de duplicados |
| **Tasa de 5xx** (`sh-5xx`, > 5 % por 10 min) | Loki `{service="api", level="error"}` en la ventana; con `request_id` salen todas las líneas de la petición; Sentry del proyecto | si empezó con un deploy → comparar commits y considerar rollback (`desplegar-produccion` › Rollback) |
| **Pico de costo LLM** (`sh-costo-llm`, > 3× el promedio y > 1 USD) | ¿qué `model` subió? `agentcore_llm_calls_total` y `agentcore_turn_duration_seconds` por modelo; panel Costos LLM por agente | bucle de turnos o prompt sin caché (ver `prefijo-cacheable`); pausar el agente si es un bucle (lo decide el dueño) |
| **Cron con fallos** (`sh-crons`) | panel → Crons → historial del job: clase del error | ejecutarlo a mano desde el panel cuando la causa esté corregida (ADR-0183) |
| **Contenedor caído** (`sh-contenedor-caido`) | `$S inventario`; `docker ps -a \| grep <uuid>`; `docker logs --tail 80` | si cayó tras un deploy: restaurar la imagen anterior (`coolify-diagnostico`) |
| **Disco > 80 % / > 85 %** (`sh-disco-*`) | `df -h / /mnt/data-ext4`; `docker system df`; `du -sh` de worktrees y respaldos | ≥ 85 %: Elasticsearch pasa a solo lectura (runbook §5). Liberar imágenes (conservando la del deploy previo de cada recurso) y worktrees (skill `limpiar-worktrees`) |
| **Observabilidad ciega** (`sh-alloy-caido`) | `docker ps --filter name=obs-alloy`; `docker logs --tail 50 obs-alloy` | `solvershub-infra/observabilidad/scripts/obs.sh up -d`. Mientras tanto solo Synthetic ve desde fuera |
| **test/app no responde** (`sh-healthz-test`, `sh-healthz-prod`) | `curl -s -o /dev/null -w '%{http_code}' https://…/healthz`; `pgrep -c -x cloudflared`; `$S estado api` | 530 con contenedores sanos = túnel caído (DNS en el arranque): watchdog `~/.cloudflared/watchdog-solvershub*.sh`. Un cero en el log del túnel no prueba nada |
| **Errores de Graph** (`agentcore_graph_api_errors_total`) | por `category`: `auth` = token vencido/revocado (salud de conexiones); `rate_limit` = esperar, el backoff ya lo respeta | tabla `graph_api_calls` en la base para el detalle |
| **Pico de errores en logs** (`sh-errores-log`) | Kibana (`kibana.solvershub.site`, usuario lector): últimos `level=error` por `service` | agrupar por `event`; el más frecuente primero |
| **Presupuesto de series / logs** (`sh-presupuesto-*`) | `obs-agregar-metrica` › reglas de etiquetas; panel de uso de Grafana Cloud | quitar la etiqueta con más cardinalidad; subir filtros de logs en Alloy |

## Qué NO hacer

- No reiniciar ni redesplegar «a ver si se arregla»: un `restart` reconstruye desde la rama y
  puede empeorar (kombu 5.7.0, core#678).
- No silenciar ni borrar la regla para que calle: si es ruido, ajustar umbral/`para` por PR en
  `solvershub-infra` (skill `obs-agregar-metrica` §4).
- No imprimir variables de entorno de contenedores ni abrir `~/.config/solvershub-obs/secretos`.
- No tocar datos de producción para «arreglar» una alerta; los cambios se versionan en el panel.

## Cierre

Si la causa fue nueva, añadir la fila al runbook §4 y, si hubo impacto a clientes, abrir un
postmortem con la skill `incident`. Dejar una memoria breve si la lección sirve a la próxima.

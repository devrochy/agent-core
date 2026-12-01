---
name: obs-verificar
description: >
  Verifica que la observabilidad de SolversHub (ADR-0188: Alloy, Grafana Cloud, Elastic/Kibana)
  funciona de punta a punta en test o producción: variables OTEL de cada recurso, métricas y
  sondas arrancadas, `/healthz/deep`, stack del host, disco y configuración de `solvershub-infra`.
  Úsala tras un despliegue, al encender la observabilidad en un entorno, cuando "no llegan
  métricas / trazas / logs" o antes de un release. Solo lectura.
argument-hint: "test | prod | infra"
---

# Verificar la observabilidad (runbook §2, ejecutable)

```bash
V=.claude/skills/obs-verificar/scripts/verificar.sh      # desde la raíz de solvershub-backend
$V test        # backend de test + stack del host
$V prod        # igual contra producción (lee; no cambia nada)
$V infra       # solvershub-infra sin red: grafana_apply.py --validar + tests/test_config.py
```

Sale con código 1 si hay `FALLA`; los `AVISO` no fallan pero hay que leerlos. No lee secretos: de
las variables del contenedor solo mira nombres de la familia `OTEL_*` y si `SLACK_ALERTS_WEBHOOK_URL`
existe (nunca su valor).

## Qué comprueba el script

| Bloque | Comprobación | Si falla |
| --- | --- | --- |
| Host | `obs-alloy`, `obs-otelcol-es`, `obs-elasticsearch`, `obs-kibana` arriba | `solvershub-infra/observabilidad/scripts/obs.sh ps` y `logs -f alloy`. Sin Alloy no llega nada; solo Synthetic alerta desde fuera |
| Host | disco raíz < 85 % (aviso a 80 %); `/mnt/data-ext4` montado | ≥ 85 %: Elasticsearch marca los índices de solo lectura (runbook §5). Liberar imágenes: ver `coolify-diagnostico` › Espacio |
| Cada recurso | `OTEL_ENABLED` y `OTEL_METRICS_ENABLED` en `true` | variables faltantes en Coolify; luego **redeploy** de los 4 (un `restart` reconstruye) |
| Cada recurso | `OTEL_SERVICE_NAME` = `agent-core-<api\|worker\|beat\|connector>` | etiqueta `service` equivocada en dashboards y reglas |
| Cada recurso | `OTEL_RESOURCE_ATTRIBUTES` con `deployment.environment=<test\|prod>` | las series caen en el `env` equivocado y el enrutado de Slack también |
| Cada recurso | endpoints OTLP con la ruta completa (`/v1/traces`, `/v1/metrics`) | el SDK no la agrega cuando se le pasa el valor explícito (aviso) |
| Cada recurso | **sin** `OTEL_EXPORTER_OTLP_HEADERS` | las credenciales de Grafana van solo en Alloy |
| Logs | `metricas_configuradas` (uno por proceso; el worker, uno por hijo del prefork) | `metricas_sin_endpoint`: falta el endpoint de métricas. `metricas_sdk_no_disponible`: la imagen no trae `_ctypes` |
| API | `sondas_arrancadas`; `sonda_fallo` es aviso (esa medición no llega) | ver `error_type` en la línea |
| API | `/healthz/deep` 200 con `db`, `redis`, `worker` ok, por el **puerto local** (3013 test, 3003 prod) | por el dominio de test da 404: el túnel no enruta esa ruta |

## Lo que el script no ve: Grafana (hacerlo a mano o con el dueño)

Estos pasos del runbook §2 necesitan la consola de Grafana Cloud (stack `calmgardenia2972`, sa-east).
Los secretos están en `~/.config/solvershub-obs/secretos`: **no abrirlo ni imprimirlo**; si hace
falta consultar la API, que lo haga el dueño o usar la interfaz web.

1. **Explore › Prometheus** con `deployment_environment="test"` (si no se promueve a etiqueta, unir
   con `target_info`): `agentcore_dependency_up` en 1 para `db` y `redis`;
   `agentcore_worker_heartbeat_age_seconds` < 120; `agentcore_http_server_duration_seconds_count`
   creciendo.
2. **Turno de punta a punta**: «Probar asistente» en el panel de test → en Tempo debe verse
   `kernel.turn → llm_call` y `agentcore_llm_cost_usd_total` sube.
3. **Correlación**: una línea de log de una petición lleva `request_id` y `trace_id`, y el
   `trace_id` abre la traza en Tempo.
4. **Redacción**: buscar en Tempo `access_token`, `client_secret`, `hub.verify_token` y queries de
   URL: cero resultados. (Prueba local sin red: `solvershub-infra/observabilidad/scripts/probar_redaccion.sh`.)
5. **Presupuesto**: series activas < 3k en total (alerta a 8k; tope del plan gratis 10k) y logs
   < 1,5 GB/día.
6. **Alertas sanas**: Alerting › las 16 reglas con `health=ok`; mensaje de prueba a Slack con
   `uv run observabilidad/scripts/grafana_apply.py --probar-slack` (lo corre el dueño, usa secretos).

## Lectura de resultados frecuentes

- **Producción sin `OTEL_*`** (estado al 2026-12-01): el backend de producción aún no está
  instrumentado; la fase 6 del README de `solvershub-infra` la hace el dueño. Es esperable que
  `verificar.sh prod` falle en todo el bloque OTEL y que `/healthz/deep` no responda hasta que
  producción corra una versión con ese endpoint. No es una regresión.
- **Un solo `metricas_configuradas` en el worker** cuando debería haber varios: se reinició o
  corre sin prefork; mirar `concurrency`.
- **Las series de test llegan con `env=prod`** o al revés: `OTEL_RESOURCE_ATTRIBUTES` mal puesto.
- **Disco ≥ 85 %**: es el fallo real más probable hoy (la raíz anda en 88 %); atenderlo antes de
  buscar otra causa si Kibana no muestra logs nuevos.

## Después de un despliegue

Ejecutar `$V test` además de `coolify.sh verificar-test`. Si cambió algo de observabilidad, repetir
los pasos 1–3 de Grafana. Resumir al dueño en una tabla pasa/falla con los valores leídos.

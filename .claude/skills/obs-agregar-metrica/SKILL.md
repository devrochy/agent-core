---
name: obs-agregar-metrica
description: >
  Instrumenta una métrica, sonda o alerta nueva siguiendo ADR-0188: contador, histograma o
  gauge en `core/observability`, panel en `solvershub-infra`, regla de alerta con su fila en el
  runbook y pruebas. Úsala cuando una HU pida "métricas, alertas y runbook" (como HU-REF-16),
  cuando se agregue un módulo crítico (cobros, crons, canales, colas) o ante "quiero medir /
  alertar sobre X".
argument-hint: "<qué medir, p. ej. 'pagos Wompi rechazados'>"
---

# Agregar una métrica, un panel y una alerta (ADR-0188)

Tres repos, un solo cambio coordinado: **backend** (la métrica y el runbook) y **solvershub-infra**
(dashboard y regla). Backend primero; infra después. Una regla sobre una métrica que aún no existe
queda en `NoData` (por eso `noDataState` debe ser OK, ver paso 5).

## 0. ¿Hace falta una métrica?

Antes de instrumentar, decidir con la tabla:

| Quiero saber… | Usar |
| --- | --- |
| cuántas veces pasa algo / cuántos errores | **contador** (`create_counter`) |
| cuánto tarda | **histograma** con buckets explícitos y cortos |
| el valor actual de algo medible (cola, edad, saldo) | **gauge observable** en `sondas.py` (solo en la API, cada 30 s) |
| qué pasó en un caso concreto (un cliente, una conversación) | **log estructurado**, no métrica: cada valor de etiqueta es una serie |
| flujo de una petición | traza (span), ya hay `kernel.turn → llm_call` |

## 1. Reglas de etiquetas (lo que más rompe el plan gratis)

- **Prohibidas**: `tenant_id`, `agent_id`, `conversation_id`, teléfonos, correos, rutas sin
  agrupar, ids de lo que sea. Cada valor distinto es una serie nueva y el plan da 10k (hoy < 3k;
  alerta a 8k). `tests/test_config.py` de infra las rechaza en dashboards y reglas.
- **Solo conjuntos cerrados** de valores conocidos en el código. Pasar siempre por `_etiqueta()`:
  lo que no sea `[a-z0-9_.:/-]{1,64}` pasa a `otro`.
- Nombre: `agentcore_<dominio>_<qué>_<unidad>[_total]` (contador con `_total`, tiempos en
  `_seconds`, dinero en `_usd`). No renombrar una existente: rompe dashboards y reglas.
- La etiqueta `job` está reservada por Prometheus: Alloy la renombra a `cron`; no usarla.
- Cuántas series genera = producto de los valores de cada etiqueta × buckets × recursos (api,
  worker, beat) × entornos. Contarlo y escribirlo en el PR.
- **Registrar una métrica nunca rompe el camino que la registra**: envolver con `_seguro(...)`.

## 2. Backend (`solvershub-backend`)

1. **Instrumento** en `core/observability/metricas_negocio.py` (eventos que el código registra) o
   `core/observability/sondas.py` (gauges que se miden cada 30 s con tope de tiempo `_con_tope`).
   Copiar el patrón de `error_graph` / `tarea_termino`: función pública corta, `_etiqueta`,
   `_seguro`. Sin `MeterProvider` (OTEL apagado) todo es no-op, no hace falta proteger.
2. **Enganche** en el punto del flujo donde el evento ocurre (el gateway, la tarea, el servicio),
   con la función pública, **después** del commit de la transacción si cuenta algo que puede
   revertirse (lección de HU-REF-16: «atribuido contado tras el commit»).
3. **Tabla del docstring** de `metricas_negocio.py` y del módulo de sondas: agregar la fila
   (métrica, etiquetas, dónde se registra).
4. **Pruebas** en `tests/test_observabilidad_metricas_negocio.py` (patrón `_Registro` + `monkeypatch`,
   o el intérprete aparte con el SDK real, que se salta si no hay `_ctypes`): que registra con las
   etiquetas esperadas, que una etiqueta rara pasa a `otro` y que un fallo del registro no rompe
   el camino. `uv run pytest tests/test_observabilidad_metricas_negocio.py -q` y `uv run ruff check`.
5. **Runbook** `docs/runbooks/observabilidad.md` §4: fila nueva en la tabla «Qué hacer ante cada
   alerta» con **señal, primer paso y siguiente paso** concretos. Una alerta sin runbook no se
   aprueba (la URL del runbook va en cada regla).
6. `changelog.d/AAAA-MM-DD-obs-<tema>.md` (un archivo nuevo, no `CHANGELOG.md`). Si la métrica
   exige una variable nueva, anotarla ahí y en `docs/despliegue-coolify.md`.
7. Si es una decisión de arquitectura (nuevo backend de métricas, cambio de etiquetas globales):
   skill `adr`. Una métrica más no lo necesita.

## 3. Dashboard (`solvershub-infra/observabilidad`)

Los JSON de `grafana/dashboards/` **se generan**: no editarlos a mano.

1. Editar `scripts/construir_dashboards.py`: agregar el panel con `t.panel(...)` dentro del
   tablero que corresponda (`salud`, `api`, `worker`, `agentes`, `host`). Usar `prom(...)` con
   `{ENV}` (`env="$env"`) en toda consulta, y unidad y umbrales (`SEMAFORO` para 0/1).
2. Regenerar: `python3 observabilidad/scripts/construir_dashboards.py` y commitear los JSON.
3. Un panel nuevo debe responder una pregunta que alguien se hace, no mostrar la métrica «porque
   existe»: título claro, descripción de una frase.

## 4. Regla de alerta (`grafana/alerting/rules.yaml`)

Formato propio: `uid` (`sh-<tema>`), `titulo`, `grupo` (`plataforma|maquina|externo|presupuesto`),
`fuente` (`prom|loki`), `expr`, `umbral: [">", N]`, `para`, `severidad` (`warn|crit`) y `resumen`
con plantillas (`{{ $labels.env }}`, `{{ $values.A.Value }}`). Criterios:

- **Agrupar `by (env)`**: la etiqueta `env` decide el canal (`prod|host|infra` → `#alertas-prod`,
  `test` → `#alertas-test`). `test_toda_alerta_llega_a_un_canal` lo verifica.
- Umbral con **piso absoluto** para que el poco volumen de test no dispare por ruido (ver
  `sh-costo-llm`: 3× el promedio *y* > 1 USD).
- `crit` solo si alguien debe actuar ya; lo demás `warn`. `para` ≥ 5 min salvo caída total.
- Con `absent()` o métricas que pueden no existir, `noDataState` debe ser OK:
  `test_absent_no_alerta_por_falta_de_datos`.
- El resumen dice qué pasó, dónde y qué mirar primero, en una frase que se entienda desde el móvil.

## 5. Verificar sin red y publicar

```bash
cd ~/Proyectos/solvershub/solvershub-infra
uv run observabilidad/scripts/grafana_apply.py --validar     # parseo, uids únicos, grilla, canales
uv run observabilidad/tests/test_config.py                   # etiquetas prohibidas, presupuesto, rutas
```

(o `obs-verificar infra`). Orden de entrega:

1. PR del backend → test (`desplegar-test-agent-core`; los 4 recursos al mismo commit).
2. Con la métrica ya emitiendo en test (`obs-verificar test` + Explore): PR de infra.
3. **`grafana_apply.py` sin `--validar` usa secretos y escribe en Grafana Cloud: lo corre el
   dueño.** Es idempotente por `uid` y reemplaza grupos de reglas enteros.
4. Probar la regla: forzar la condición en test (o bajar el umbral temporalmente en una sesión
   con el dueño) y ver el mensaje en `#alertas-test`.
5. Producción: la observabilidad de producción la configura el dueño.

## Trampas conocidas

- `git add -A` en `solvershub-infra` subió secretos una vez (2026-11-08): **leer `git diff --cached`
  antes de commitear** y no encadenar el commit tras pruebas con `;`. Los secretos viven en
  `~/.config/solvershub-obs/secretos`, nunca en el repo.
- El hook bloquea comandos que mencionan archivos `.env*`: por eso los secretos se llaman `secretos`.
- `agentcore_http_server_duration_seconds` ya cubre latencia/5xx por `route_group` y
  `status_class`: no crear métricas HTTP nuevas.
- Plan gratis de synthetics: 100k ejecuciones/mes; no agregar sondas sin recalcular.
- `api-types` en `main` del panel falla cuando `develop` del backend avanza; no indica fallo de tu PR.

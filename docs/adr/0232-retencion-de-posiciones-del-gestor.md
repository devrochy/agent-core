# ADR-0232 — Retención de las posiciones en vivo del gestor: 30 días, con borrado físico

- **Estado:** aceptado (2026-12-18), por decisión del dueño.
- **Fecha:** 2026-12-18
- **Contexto:** HU-COB-11 (SPEC-57), HU-COB-03. Excepción declarada a la invariante 8 (`CLAUDE.md`), con el mismo criterio que ADR-0116 §1 y ADR-0195.

## Contexto

La APK manda la posición del gestor cada 30 s mientras tiene la trayectoria activa y la app abierta (`POST /gestor/carteras/{id}/posicion` → `pack_cobranza_posicion_gestor`). Desde HU-COB-11 el dueño ve esas posiciones en vivo (Cobranza › En campo) y el recorrido de hoy en la Ruta del día.

- **Es un dato personal del gestor.** Es la ubicación de una persona durante su jornada.
- **Crece sin tope.** Son unas 960 filas al día por gestor y hoy no se borra ninguna.
- **No tiene `deleted_at`.** La tabla nació así en la migración 0005: es un registro de telemetría, no una entidad que se edita.
- **El aviso al gestor lo promete.** Lo aprobó el dueño el 2026-12-18 y sale en la APK al iniciar la trayectoria: «Las posiciones de la ruta se borran a los 30 días».

Las coordenadas de cada visita y pago (`gestor_lat`, `gestor_lng` y `distancia_m`, de HU-COB-03) son otra cosa: son la evidencia de un cobro, viven en la fila de la visita o del pago y siguen su ciclo de vida. Este ADR no las toca.

## Decisión

1. **Retención de 30 días** para `pack_cobranza_posicion_gestor`, medida sobre `registrada_en`. Decidió el dueño entre 30 y 90 días: eligió el plazo más corto que todavía cubre la revisión del mes en curso.
2. **Borrado físico, no lógico.** Una baja lógica deja la ubicación guardada y no cumple lo que promete el aviso. Es una excepción **acotada** a la invariante 8:
   - Vale solo para esta tabla.
   - La ejecuta solo el cron `pack_cobranza.purgar_posiciones`.
   - Borra solo filas con `registrada_en` de hace más de 30 días.
   - Ninguna ruta de la API ni del panel borra posiciones.
3. **Cron `pack_cobranza.purgar_posiciones`:**
   - Corre una vez al día (`40 8 * * *` UTC, 3:40 a. m. en Colombia), negocio por negocio, dentro de `tenant_scope`. Filtra por `tenant_id` explícito además de la RLS.
   - Borra en lotes de 5.000 para no retener bloqueos mientras la APK escribe.
   - Deja el resumen en el historial de crons del negocio.
   - **No es configurable por el negocio** (`configurable=False`): apagarlo rompería la promesa hecha al gestor.
   - La lógica vive en `pack_cobranza/en_campo.py::purgar_posiciones_viejas`.
4. **Sin respaldo aparte.** Las posiciones no se copian a otro lado antes de borrarse. Los respaldos de la base siguen su propia rotación (48 h / 30 d / 12 m, `solvershub-infra`). Un respaldo mensual puede conservar posiciones más viejas hasta que rote: es aceptable y queda dicho aquí.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Baja lógica con `deleted_at` | Conserva la ubicación: el aviso diría «se borran» sin que sea cierto. |
| 90 días | El dueño eligió 30: menos dato personal guardado. |
| Que cada negocio elija el plazo | El aviso al gestor tendría que cambiar por negocio. Un solo plazo es más simple y más honesto. |
| Borrar al cerrar la jornada | Se perdería la revisión de recorridos de días anteriores, que es parte del valor para el dueño. |

## Consecuencias

**Positivas:**
- La tabla queda acotada a unos 30 días por gestor, y la consulta del mapa (índice `(tenant_id, registrada_en)`, migración 0023) no se degrada.
- El aviso de privacidad dice la verdad.

**Lo que aceptamos pagar:**
- Un reclamo sobre un recorrido de hace más de 30 días ya no se puede revisar con las posiciones. Quedan las coordenadas de las visitas y los pagos.
- Un respaldo de la base puede conservar posiciones más viejas mientras rota.

**Qué haría que revisáramos esto:**
- Una obligación legal de conservar la ubicación por más tiempo.
- Un pedido de los negocios de revisar recorridos de meses anteriores.
- Tracking en segundo plano, que multiplicaría el volumen.

## Impacto en el código

- `packages/pack-cobranza/pack_cobranza/en_campo.py`: `RETENCION_POSICIONES` y `purgar_posiciones_viejas`.
- `packages/pack-cobranza/pack_cobranza/jobs.py`: el cron `purgar_posiciones`.
- `core/tasks/cron_catalog.py`: la entrada del cron, no configurable.
- Prueba: `tests/integration/test_pack_cobranza_gestores_en_campo.py::test_la_purga_borra_lo_de_mas_de_30_dias_y_solo_de_cada_negocio`.
- Sin migración.

## Gate de pass^k: los intentos fallidos dejan su traza (HU-CFG-18, ADR-0225)

- El gate guarda la conversación de hasta dos intentos fallidos por escenario en `eval_results.simulator` (`trazas_de_fallos`), y el motivo de un relevo incluye el `reason`, el `detalle` y el resumen que el modelo puso en `escalate_to_human`. Sin esto, el rechazo de Avanzado en `suscripciones` (2026-12-05) no se pudo diagnosticar: la base efímera se purga y el subproceso no deja salida.
- `evals/journeys.py --modelo-asistente <modelo>` fija el modelo solo del asistente del negocio de la corrida (el cliente simulado sigue con `LLM_MODEL`).
- Sin cambio de comportamiento del agente ni de esquema (`eval_results.simulator` ya existía).

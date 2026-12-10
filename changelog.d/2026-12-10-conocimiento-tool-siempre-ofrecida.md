## `buscar_conocimiento` llega al modelo de un especialista con flujo

- **Causa:** con un flujo resuelto, el loop solo ofrece las tools de las secciones del flujo y las `always_available`. `buscar_conocimiento` no está en ningún `flow.json`, así que un especialista con flujo (Ventas, Agenda...) con Conocimiento activado y documentos listos nunca la recibía: el modelo intentaba `load_playbook("buscar_conocimiento")` y respondía «no tengo ese dato». Visto en test el 2026-12-10 con el negocio QA.
- **Cambio:** la tool queda `always_available`, como las del core. El predicado `_disponible` sigue exigiendo que el agente la declare en `tools` y tenga documentos `listo`, así que un agente sin documentos no la ve.
- Sin migración y sin cambios de contrato.

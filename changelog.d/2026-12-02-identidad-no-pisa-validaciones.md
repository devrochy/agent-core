## Guardar la identidad ya no pisa las validaciones apagadas (2026-12-02)

- HU-CFG-14 (SPEC-37), seguimiento de #1016. `IdentityUpdate.disabled_guardrails` pasa a `list[str] | None = None`: ausente
  significa «no cambiar». Antes, un cliente que no mandaba la lista (o la mandaba vieja) dejaba en `[]` las validaciones que
  el negocio había apagado desde un módulo con `PUT /settings/guardrails`. Una lista explícita, aun vacía, las fija como siempre.
- Aditivo para la API: el campo ya era opcional; el OpenAPI solo lo marca nullable (`oasdiff breaking`: sin cambios incompatibles).
- Test: `tests/integration/test_cfg14_validaciones_modulo.py::test_guardar_la_identidad_sin_la_lista_no_pisa_las_validaciones_apagadas`.

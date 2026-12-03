## Validaciones por módulo y verificador siempre activo (2026-12-02)

- HU-CFG-14 (SPEC-37). Nuevo `GET/PUT /api/v1/admin/settings/guardrails`: lista las validaciones de los módulos del
  negocio (nombre, explicación, si están apagadas) y apaga o enciende las de UN módulo (`plugin_id`) sin reenviar la
  identidad completa ni tocar las de otros módulos. Bloquea la fila para que dos módulos guardando a la vez no se
  pisen; rechaza (422) un módulo no activo o una validación que no es de ese módulo; deja rastro en `audit_log`.
- Los tres interruptores del verificador (`verificador_cierre`, `verificador_links`, `verificador_montos`) dejan de
  ser del negocio: el turno los aplica siempre, aunque una fila antigua los traiga en `disabled_guardrails`, y ya no
  se ofrecen en `available_guardrails` ni en el catálogo. Guardar la identidad los limpia de lo guardado.
  **Efecto en negocios que los tenían apagados:** pasan a aplicarse desde el despliegue.
- Tests: `tests/test_cfg14_validaciones_siempre_activas.py` y `tests/integration/test_cfg14_validaciones_modulo.py`.

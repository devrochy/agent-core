## Runbook de altas en revisión: aprobar fuera de la app y altas de la landing (2026-12-02)

- Nuevo § 3.c: aprobar o reintentar un alta desde un script suelto falla con «el vendedor no tiene una habilidad de pedidos» porque la fuente de datos del pack no está registrada; usar los comandos `agent-core tenant …` (o el panel) o llamar antes a `ensure_process_activation()`, y cómo recuperar un alta que quedó en revisión por un dato.
- Nuevo § 11: pruebas repetidas desde la landing chocan con la regla «N pedidos en 24 h», cómo descartar y cancelar la suscripción, y cuándo nace el referido (`via = landing`).
- Solo documentación: sin cambios de código, API, migraciones ni variables de entorno.

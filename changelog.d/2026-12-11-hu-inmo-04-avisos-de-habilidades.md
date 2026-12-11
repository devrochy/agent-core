## Avisos por evento abiertos a las habilidades (2026-12-11)

- HU-INMO-04 (ADR-0157). Un pack declara sus avisos por evento en `declared_avisos` (evento con prefijo del pack,
  esquema del payload, variables, clave de idempotencia y texto de respaldo en su config). El core los registra al
  activar el pack y los atiende con un handler genérico (`core/events/avisos_de_pack.py`): plantilla o texto según
  la ventana, dedupe por clave, solo WhatsApp. «Plantillas por evento» muestra los avisos de las habilidades
  instaladas y guardar no borra el mapeo de los que el negocio no ve. `provides.avisos` en el manifiesto solo si el
  pack los declara (el hash de los demás no cambia). Sin migración. `subscription.*` y `appointment.*` no cambian.

## «Pagos (Wompi)» en el catálogo de conexiones (2026-11-30)

- Tipo nuevo `wompi_payments` en la categoría `pagos` del catálogo de conexiones (`core/gateway/connection_types.py`): aparece en «Agregar conexión» y lleva a Conexiones › Pagos, donde se registran las cuentas Wompi (ADR-0190). No es un canal ni crea filas en `connections` (`produces_conversations=False`, sin credenciales en el tipo: las llaves siguen en `pack_payments`).
- `sync_connection_types` lo siembra solo al arrancar (upsert); no hay migración.

## Pedido de mostrador y puerta única de stock (HU-MOS-01) (2026-12-12)

**Añadido**
- **Pedido de mostrador (HU-MOS-01, ADR-0230/0231).** `POST /api/v1/pack/commerce/orders` crea una venta presencial: precios y totales salen del catálogo en el servidor, descuento por pedido, cabecera `Idempotency-Key`, cliente existente, nuevo o genérico «mostrador / sin datos», y el pedido nace `abierto` con pago `pendiente` (métodos `efectivo`, `datafono`, `transferencia`). `OrderOut` gana `origin` y `created_by`.
- Interruptor `vender_sin_stock` en la configuración de Comercio (apagado por defecto; solo afecta al mostrador).
- La factura de una venta de mostrador al cliente genérico sale a consumidor final de inmediato si el negocio lo permite.

**Cambiado**
- **Puerta única del stock** (`pack_commerce.stock.descontar`): descuento atómico con `UPDATE` condicional; el agente la usa con piso en 0 y ya no pierde descuentos concurrentes. `crear_pedido` descuenta antes de pedir el consecutivo y guarda `stock_descontado` por renglón.
- `pack_commerce_orders.conversation_id` es opcional; la foto `order/1` publica `conversation_id: ""` y `channel: "mostrador"` en esos pedidos y toma el descuento de `orders.discount`.
- El cliente genérico del mostrador no aparece en Clientes, ni cuenta como cliente nuevo.

**Migraciones**
- `crm_0023` (origen, autor, descuento, `stock_descontado`, `conversation_id` nullable; reversible solo sin pedidos de mostrador) y `crm_0024` (único `(tenant_id, variant_id)` en inventario, falla con la lista si hay duplicados; CHECK `stock_quantity >= 0` NOT VALID).

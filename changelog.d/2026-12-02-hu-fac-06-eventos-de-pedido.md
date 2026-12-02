## Eventos de pedido con la foto del pedido: `order.paid` v `order/1` y nuevo `order.delivered` (ADR-0221, HU-FAC-06)

- `order.paid` ahora lleva la foto completa del pedido (`snapshot: "order/1"`): cliente, conversación, canal, método de pago, moneda (respaldo `COP`, nunca lanza), subtotal, descuento, total y renglones congelados. Los montos van como texto decimal con dos decimales. Sin datos personales del cliente.
- Nuevo evento `order.delivered` (`ON_ORDER_DELIVERED`), mismo payload, emitido una sola vez por pedido en la transición a `entregado`, desde el panel SSR y desde la API (`update_order_status`) con un único helper.
- Los renglones guardan su descripción (migración `crm_0022`, columna `pack_commerce_order_items.description`, nullable: los pedidos viejos usan el nombre vigente de la variante).
- `agregar_item_pedido` rechaza agregar productos a un pedido ya pagado que no sea contraentrega (con bloqueo de fila, para que no se cuelen renglones entre el pago y la factura).
- `pack_commerce` 4.8.0.

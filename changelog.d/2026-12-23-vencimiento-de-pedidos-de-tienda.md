## Los pedidos de la tienda vencen y devuelven su stock (2026-12-23)

- **Comercio: un pedido de la tienda que nadie paga ni confirma a tiempo vence solo** y devuelve las unidades que
  apartó (HU-TDA-06, segunda entrega; ADR-0235 §8). Antes de vencer un pago en línea se le pregunta a la pasarela. Si no
  responde en un día, el pago queda en revisión con aviso. Los pedidos del agente y del mostrador no vencen.
- Cancelar un pedido de la tienda devuelve su stock y reabrirlo lo vuelve a tomar, todo o nada. Los saltos de estado que
  no corresponden responden 409.
- **Guardar un producto no pisa las ventas hechas mientras se editaba.** `POST /products` admite `stock_visto`; si el
  inventario cambió, responde 409 `stock_changed` con el valor vigente. Sin ese campo todo sigue igual.
- «El pago no llegó» responde 409 `payment_found` si la pasarela sí tiene un pago del pedido.
- Un segundo pago de un pedido ya pagado avisa al negocio, también si es por el mismo monto.
- **Pagos:** un link puede llevar su propio vencimiento, y el núcleo puede preguntar qué pasó con un cobro
  (`core.payments.comprobar`; adenda de ADR-0067). Un pago confirmado ya no retrocede por un evento posterior.
- Métricas `commerce_store_overdue_reservation_age_seconds`, `commerce_store_unanswered_reservation_age_seconds` y
  `commerce_store_reservations_resolved_total`.

Migraciones `crm_0027` y `pack_payments_0005`. El cron nace apagado: se enciende con `TIENDA_VENCIMIENTO_ENABLED=true`
cuando API, worker y beat corran esta versión. No hay datos que limpiar.
Para volver a la imagen anterior, antes hay que bajar las dos revisiones (`docs/despliegue-coolify.md`).

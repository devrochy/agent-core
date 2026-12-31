## Cancelación con motivo y devolución de productos (HU-MOS-03)

- `POST /pack/commerce/orders/{id}/cancel`: cancela un pedido sin entregar con un motivo del catálogo (cliente desistió, sin stock, error de captura u otro con nota). Guarda quién y cuándo.
- `POST /pack/commerce/orders/{id}/returns`: devuelve unidades de un pedido pagado o, si es contra entrega, entregado. Suben al inventario y queda la devolución con su valor. No cambia el estado, el pago ni la factura, y no devuelve dinero.
- Las dos exigen `Idempotency-Key`: repetir el envío no repone dos veces.
- Cancelar o vencer un pedido del agente o del mostrador ahora devuelve el inventario, como ya pasaba en la tienda. Reabrirlo lo vuelve a tomar o responde 409 `out_of_stock`. La app y el panel publicados siguen cancelando como hoy.
- Se repone lo que de verdad salió, no lo pedido, cuando se vendió sin stock.
- El detalle del pedido trae las devoluciones, quién lo canceló y si tiene factura: la nota crédito se hace por fuera.
- Migración `crm_0031`. Faltan las pantallas del panel y la app.

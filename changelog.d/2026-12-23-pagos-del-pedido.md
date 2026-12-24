## Pagos del pedido en una sola función (2026-12-23)

- **Comercio: una sola función aplica el pago de un pedido** (HU-TDA-06, primera entrega; adenda de ADR-0235). La usan la
  pasarela, el comprobante y la revisión manual, para pedidos del agente y del mostrador. Un pago que llega a un pedido
  cancelado ya no lo deja pagado ni lo factura: queda en revisión y el negocio recibe un aviso. Marcar pagado a mano un
  pedido cancelado o vencido responde 409.
- Un pago por un monto distinto al total avisa al negocio, también si el pedido ya estaba pagado.
- El pago de un pedido existente se aplica aunque el negocio ya no tenga un agente de Comercio activo.
- `POST /orders/{id}/payment-status` admite `aceptar_pago`, `registrar_devolucion` y `no_llego` para resolver un pago en
  revisión, con motivo obligatorio y registro en la auditoría. Nuevo estado de pago `devuelto`, que no se reabre.
- El agente ya no confirma un pago por una foto repetida si el pedido cambió después.
- Con el pago en revisión o devuelto, el agente no manda otro link ni agrega productos al pedido.

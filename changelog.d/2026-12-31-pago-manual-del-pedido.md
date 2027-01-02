## Pago manual del pedido (HU-MOS-02)

- `POST /pack/commerce/orders/{id}/payment-status` con `marcar_pagado` recibe cómo pagó el cliente: `metodo` (efectivo, datáfono o transferencia), `referencia` y `recibido`. En efectivo el servidor calcula el cambio y rechaza un valor menor al total.
- Con `metodo` la cabecera `Idempotency-Key` es obligatoria: repetir el envío no cobra dos veces. Un pedido ya pagado, con un pago en revisión o con un comprobante por revisar responde 409.
- Los clientes actuales, que solo mandan la acción, siguen igual.
- El pedido guarda método, referencia, valor recibido, cambio, quién cobró y cuándo. Una devolución posterior no borra esos datos.
- La factura usa el método con el que se pagó: un pedido acordado en efectivo y pagado por transferencia pide aprobación.
- El agente ya no agrega productos a una contraentrega que el negocio cobró a mano.
- Migración `crm_0030`. Faltan las pantallas del panel y la app.

# ADR-0231 — Adenda al ADR-0221 §4: payload `order/1` para pedidos de mostrador

- **Estado:** aceptado (2026-12-12), por decisión del dueño. Enmienda el ADR-0221 §4 y se coordina con el ADR-0230.
- **Fecha:** 2026-12-12
- **Contexto:** SPEC-62, HU-MOS-01, HU-MOS-02, SPEC-58 y HU-FAC-06.

## Contexto

El ADR-0221 §4 define la «foto del pedido» (`snapshot: "order/1"`) que commerce publica en `order.paid` y `order.delivered`. Supone que todo pedido nace de una conversación y que, si hay descuento, sale de la cotización. Un pedido de mostrador (ADR-0230) rompe tres supuestos:

1. **No tiene conversación.** `foto_pedido.py` hace `str(order.conversation_id)`: con nulo saldría `"None"`, `pack_invoicing/calculo.py::_uuid` lanza `FotoIlegible("id")` y el handler lo trata como `monto_no_cuadra`; la factura queda en `requiere_revision`, que solo admite descartarse.
2. **No tiene cotización.** El descuento sale de `Quote`, que tampoco tiene pedido de mostrador (`Quote.conversation_id` es NOT NULL). `calculo.py` exige `suma − descuento = total`, así que un descuento de mostrador daría `monto_no_cuadra`.
3. **Trae métodos de pago nuevos.** `efectivo` y `datafono` no son los que el handler conoce para decidir cuándo facturar.

## Decisión

Cambios compatibles con el consumidor actual; `snapshot` se mantiene en `"order/1"` y se agrega una prueba que lo demuestre.

1. **Pedido sin conversación.** Cuando `order.conversation_id` es nulo, `construir_foto` emite `conversation_id: ""` y `channel: "mostrador"`. `calculo.py` ya trata el vacío como `None` y la entrega del documento tolera la falta de conversación. Prueba obligatoria: un pedido de mostrador pagado genera una factura que **no** cae en revisión.
2. **Descuento.** La foto usa `order.discount` cuando no es nulo y, si lo es, el de la cotización (comportamiento actual). `subtotal` sigue siendo la suma de los renglones y `total` el del pedido.
3. **Métodos de pago.** Se admiten `efectivo` y `datafono` en `payment_method` de la foto. Ambos se facturan por `order.paid` (el pedido de mostrador se marca pagado con `payment-status`); `order.delivered` sigue siendo solo para `efectivo_contraentrega`. Hay que confirmar que `destino.estado_al_completar` trata bien los valores desconocidos.
4. **Cliente genérico.** Un pedido al cliente `mostrador:sin-datos` no tiene perfil ni conversación, así que su factura entra en `esperando_datos`. Por decisión del dueño (2026-12-12), cuando `channel = mostrador`, el cliente es el genérico y el negocio permite consumidor final, el handler emite **a consumidor final de inmediato** y no espera `datos_hasta` (72 h). Es una regla de una línea en `pack_invoicing/handler.py`. Si el negocio no permite consumidor final, la factura sigue `esperando_datos` y el dueño completa los datos en el panel (escriben en la factura, no en el perfil del genérico).
5. **Comentario del evento.** Se actualiza el contrato documentado en el comentario de `ON_ORDER_PAID` (`core/shared/events.py`) con estos casos.

## Alternativas descartadas

- **Subir a `order/2`.** Obligaría a versionar el consumidor sin necesidad: los cambios son aditivos y tolerados.
- **Conversación sintética para facturar.** Contamina Conversaciones y no resuelve el descuento.
- **Mantener las 72 h para el mostrador.** El cajero tiene al cliente enfrente; esperar 72 h para pasar a consumidor final no sirve (decisión del dueño, 2026-12-12).

## Consecuencias

- Cambia `pack_commerce/foto_pedido.py` (conversación vacía, descuento del pedido, métodos nuevos) y una regla de `pack_invoicing/handler.py` para `channel = mostrador`.
- Se agregan pruebas de contrato: foto de un pedido de mostrador con descuento, sin conversación y con método presencial; y la regla de consumidor final inmediato (con y sin permiso del negocio).
- Se implementa en HU-MOS-01 (agent-core#1099); HU-MOS-02 extiende el pago manual.

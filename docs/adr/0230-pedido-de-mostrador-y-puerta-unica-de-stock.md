# ADR-0230 — Pedido de mostrador: pedido sin conversación y puerta única de stock en `pack_commerce`

- **Estado:** aceptado (2026-12-12), por decisión del dueño. Copia del plan (solvershub-docs, SPEC-62). Nace de la revisión del agente `arquitecto` sobre SPEC-62 (veredicto: aprobar con cambios) y se coordina con el ADR-0231.
- **Fecha:** 2026-12-12
- **Contexto:** SPEC-62, design.md, HU-MOS-01, HU-MOS-03, HU-MOS-09 y ADR-0018 del backend (consecutivo de pedido; no cambia).

## Contexto

1. **Hoy un pedido solo nace de una conversación.** `Order.conversation_id` es NOT NULL y el pedido se crea con las tools del agente. Un negocio de mostrador necesita registrar una venta presencial sin chat.
2. **El descuento de stock no es atómico.** `_decrement_stock` lee el inventario y escribe `max(stock - q, 0)` sin bloqueo (`FOR UPDATE`) ni `UPDATE` condicional. Con READ COMMITTED, dos transacciones que leen 5 y restan 2 escriben 3 las dos: se pierde un descuento. `crear_pedido` del agente tampoco revalida el stock y recorta a 0 sin avisar.
3. **El inventario no tiene único `(tenant_id, variant_id)`** (solo un índice simple por `variant_id`), así que la rama «no hay fila → insertar» puede duplicar filas.
4. **Otro escritor pisa el stock.** `save_product` escribe el stock absoluto en cada edición del producto.
5. **El estado de pago inicial lo decide el método.** `_estado_pago_inicial` devuelve `pagado` para todo método que no sea transferencia o pago en línea; un efectivo de mostrador que reutilice `efectivo_contraentrega` nacería pagado sin emitir `order.paid`, y la facturación (SPEC-58) solo factura contraentrega con `order.delivered`.
6. **Hay que poder vender con piso en 0** si el dueño lo decide (interruptor «vender sin stock»), sin que una cancelación reponga unidades que nunca existieron.

## Decisión

### 1. El pedido de mostrador vive en `pack_commerce`, sin conversación

- Ruta `POST /orders` en `pack_commerce/admin_api.py`, con `require("pack_commerce", write=True)` y el tenant del principal. Al core solo se expone como pública la búsqueda de cliente por contacto (`_cliente_por_contacto`).
- `conversation_id` pasa a ser **nullable**. Se agregan `origin` (`agente` por defecto, `mostrador`), `created_by` y `discount` (nullable) a `pack_commerce_orders`.
- El cliente manda solo `variant_id`, `quantity`, el descuento del pedido y el método de pago; **nunca** precios ni totales (dinero en el servidor).
- No se unifica `crear_pedido` con el mostrador en un solo servicio. Se comparten tres funciones del pack: `asignar_numero`, `stock.descontar` y la creación de renglones con descripción congelada.

### 2. Métodos presenciales y pago pendiente

- Nuevos métodos `efectivo`, `datafono` (y `transferencia`, que ya existe). Un pedido de mostrador **siempre nace con pago `pendiente`**; el pago se registra después con `POST /orders/{id}/payment-status` (`marcar_pagado`), que ya emite `order.paid` una sola vez (HU-MOS-02 la extiende).
- Los métodos nuevos **no** entran en `PAYMENT_METHODS` de la tool del agente.

### 3. Puerta única de stock desde HU-MOS-01

- Una función del pack, `pack_commerce/stock.py::descontar(session, variant_id, qty, *, permitir_faltante)`, hace un solo `UPDATE pack_commerce_inventory SET stock_quantity = stock_quantity - :q WHERE tenant_id = :t AND variant_id = :v AND stock_quantity >= :q RETURNING stock_quantity`. Si no toca ninguna fila, responde `sin_stock`.
- Con `permitir_faltante` usa `GREATEST(stock_quantity - :q, 0)` y devuelve **cuánto descontó de verdad**.
- Los renglones se procesan en orden de `variant_id` (evita bloqueos cruzados entre pedidos con varios renglones). El consecutivo se pide **después** de descontar, para mantener bloqueada lo menos posible la fila del contador.
- El agente (`crear_pedido`) pasa a usar la misma función con `permitir_faltante=True`: lo que dice en la conversación no cambia y se corrige la pérdida de descuentos.
- Cada renglón guarda `stock_descontado` (la cantidad realmente descontada). HU-MOS-03 repone ese valor, no `quantity`.
- HU-MOS-09 solo agrega, **dentro de esta misma función**, la escritura del movimiento. No habrá un segundo camino que descuente.

### 4. Interruptor y alcance

- `vender_sin_stock: bool = False` en `CRMConfig` (configuración del pack por negocio, sin migración). **Solo afecta al mostrador**: el agente sigue bloqueando al cotizar y ninguna tool ni el prompt lo leen.

### 5. Inventario: integridad

Orden seguro: detectar duplicados de `(tenant_id, variant_id)` en test y producción; índice único con `CONCURRENTLY`; después `CHECK (stock_quantity >= 0) NOT VALID` y `VALIDATE`.

### 6. Cliente genérico del mostrador

Uno por negocio: canal `manual` (ya existe y no envía mensajes), `external_id` fijo `mostrador:sin-datos`, creado con `ON CONFLICT` sobre `uq_customer_tenant_channel_external` (dos cajeros pueden vender a la vez la primera vez). Se **excluye** de las listas de Clientes y Ventas, de los segmentos y de la creación de leads. No guarda datos personales, así que no choca con el consentimiento (ADR-0179 §10).

### 7. Idempotencia y consecutivo

- Cabecera `Idempotency-Key` (8 a 128 caracteres, convención del core), guardada como `mostrador:<clave>` en la columna existente `pack_commerce_orders.idempotency_key` (único por negocio, `uq_crm_orders_tenant_idem`). Se busca primero y se captura la violación del índice por si hay carrera; la misma clave con otro cuerpo devuelve 409 `idempotency_key_en_uso` (la huella del cuerpo va en `custom jsonb`).
- El consecutivo sigue siendo `pack_commerce_next_order_seq` (UPSERT con bloqueo de fila, dentro de la transacción que inserta el pedido; un rollback lo deshace). El número se arma en una sola función `asignar_numero(session, config)` con el prefijo configurable `order_prefix`; «sin repetir, y sin huecos salvo pedidos ocultos».

## Alternativas descartadas

- **Reutilizar `efectivo_contraentrega` para el mostrador.** Nace pagado sin `order.paid` y no se factura hasta marcarlo entregado.
- **Crear una conversación sintética por venta.** Llenaría Conversaciones de basura; hacer la columna opcional es lo correcto.
- **Dejar la puerta única para HU-MOS-09.** HU-MOS-01 promete que dos pedidos a la vez por la última unidad funcionan; con el descuento actual no se puede cumplir.
- **Descuento por renglón.** Obliga a guardar un precio neto por renglón que el payload `order/1` no trae y nadie lo pidió; basta el descuento por pedido.
- **Un canal `mostrador` en `customers`.** Ampliaría el catálogo de canales del core sin necesidad; `manual` ya existe.
- **Que el interruptor «vender sin stock» también afecte al agente.** Cambiaría `consultar_inventario` y obligaría a correr evals sobre el prompt.

## Consecuencias

- **Migraciones del pack:** `origin`, `created_by`, `discount`, `stock_descontado`, `conversation_id` nullable, único y CHECK en inventario. La de `conversation_id` solo es reversible mientras no existan pedidos de mostrador; el rollback real es no exponer la ruta.
- **Orden de despliegue:** migraciones aditivas → código del backend (puerta única, foto tolerante, `POST /orders`) → replay de evals de comercio (se toca `crear_pedido`) → panel → APK por OTA.
- **Contrato con panel y APK:** `OrderOut` gana `origin` y `created_by` (aditivo) y un `?origen=` opcional en `GET /orders`. El panel y la APK vigentes deben mostrar un `payment_method` desconocido sin romperse (revisar con `contrato-api-reviewer`).
- **Riesgo conocido hasta HU-MOS-09:** `save_product` sigue sobrescribiendo el stock al editar; se cierra con el historial de movimientos.
- **Notificaciones:** no se avisa al dueño de cada venta de mostrador (se omite `_avisar_pedido_nuevo` con `origin = mostrador`).
- **Pruebas obligatorias:** concurrencia por la última unidad entre el agente y el mostrador, y un pedido de mostrador pagado cuya factura no cae en `requiere_revision`.

## Adenda 2026-12-31 — cancelación con motivo y devolución (HU-MOS-03)

- **Estado de la adenda:** propuesta con HU-MOS-03. Precisa §3 y cambia ADR-0235 §7 (ver su adenda de la misma fecha).

*Regla única de inventario*

- Pasar a `cancelado` o `expirado` devuelve lo que descontó cada renglón, y salir de ahí lo vuelve a tomar todo o responde 409 `out_of_stock`. Vale para agente, mostrador y tienda. Pasar de `cancelado` a `expirado`, o repetir el mismo estado, no mueve nada.
- Los pedidos de agente y mostrador cerrados antes de este cambio no devolvieron nada: reabrirlos tampoco descuenta.

*Cancelar: `POST /orders/{id}/cancel`*

- Motivo de un catálogo cerrado: `cliente_desistio`, `sin_stock`, `error_captura`, `otro` (con nota). Guarda quién y cuándo.
- Un pedido entregado no se cancela aquí: se devuelve. `POST /orders/{id}/status` sigue aceptando `cancelado` sin motivo, también desde `entregado`, porque la app y el panel publicados lo usan; repone igual y guarda el autor. Lo mismo vale para pasar de `entregado` a `expirado`: un pedido cerrado ya no admite devolución, así que sin reponer ahí esas unidades no volverían nunca. Los dos saltos se cierran cuando los clientes nuevos estén publicados.

*Devolver: `POST /orders/{id}/returns`*

- Tabla propia (`pack_commerce_order_returns` y sus renglones), sin tocar el estado, el pago, el total ni la factura. No es un reembolso.
- Vale para un pedido pagado (o con el pago ya devuelto). La contraentrega, solo entregada. El cobro y la factura salen por el pedido completo, al pagarlo o al entregarlo: devolver antes cobraría y facturaría lo devuelto. Es más estricto que «entregado o pagado» de la historia: un pedido entregado y sin pagar, que no es contraentrega, primero se cobra.
- Repone hasta lo que descontó el renglón y lo resta de `stock_descontado`, sin tocar `stock_repuesto`: cancelar después repone solo el resto, y reabrir no vuelve a tomar lo devuelto.
- El valor reparte el descuento del pedido entre sus productos y redondea lo acumulado, para que las partes sumen lo pagado.

*Idempotencia:* `Idempotency-Key` obligatoria en las dos, con huella del contenido. La clave de cancelar sobrevive a la reapertura: un reintento tardío no vuelve a cancelar.

*Límites*

- Cancelar no detiene una factura en preparación. `has_invoice` avisa que la nota crédito se hace por fuera; también es `false` si la consulta falla.
- «Ventas pagadas» del resumen no baja con una devolución parcial: no hubo reembolso.
- Un producto dañado también vuelve al inventario vendible, como pide la historia. Separarlo es una decisión pendiente del dueño.

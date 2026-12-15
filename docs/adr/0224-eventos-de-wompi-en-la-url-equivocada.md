# ADR-0224 — Eventos de Wompi que llegan a la URL equivocada

- **Estado:** aceptado el 2026-12-03 (el dueño aprobó las tres decisiones del final). Implementado en core#1031.
- **Fecha:** 2026-12-03
- **Contexto de la decisión:** el 2026-12-02 un pago del plan de `solvershub` quedó aprobado en Wompi (sandbox) y el
  negocio siguió vencido: el evento llegó a `POST /webhooks/payments/wompi` (sin slug ni id), que no existe, y
  respondió 404. Hubo que aplicar el pago a mano. La causa de fondo fue una URL de eventos mal puesta en el
  dashboard de Wompi, pero el sistema no la compensó ni avisó.
- **Enmienda:** **ADR-0123 / R-05** (cuenta de Wompi compartida): hoy dice que la única URL válida es
  `/webhooks/billing/wompi`. Este ADR agrega dos rutas tolerantes que llevan a la misma lógica y una alerta, sin
  cambiar cuál es la URL correcta.
- **Relacionado:** ADR-0046 (cobro de la plataforma), ADR-0190 §6 (una URL por cuenta del negocio), el PR de
  comprobación activa (core#1020), que cubre cualquier evento perdido sin importar la causa. No cambia
  `@agentcore/contracts` (invariante 4) ni el modelo multi-tenant (invariante 1: sin tablas ni columnas nuevas).

## Contexto

Hechos verificados en el código y en test el 2026-12-03:

1. **Hay tres URLs de eventos de Wompi en el código** (`core/gateway/webhooks.py`, `pack_payments/module.py`):
   - `/webhooks/billing/wompi`: pagos del plan y recargas; reenvía al pack de pagos de `solvershub` lo que no es de la
     plataforma (`BILLING_WOMPI_EVENTOS_TENANT`, `core/billing/enrutador.py`).
   - `/webhooks/payments/wompi/{slug}`: el pack de pagos de un negocio.
   - `/webhooks/payments/wompi/{slug}/{cuenta_id}`: una cuenta Wompi propia del negocio (ADR-0190 §6).
2. **Wompi admite una sola URL de eventos por cuenta y ambiente.** Con la cuenta compartida (plataforma y pack de
   `solvershub`) solo sirve la primera. Si en el dashboard queda la del pack, un pago del plan llega al pack, que
   verifica la firma (es la misma cuenta, el mismo secreto), busca un pedido con ese link, no lo encuentra y responde
   `sin_transaccion`: **el pago del plan se pierde sin ruido**. Si queda una URL con otra forma, es un 404.
3. **Esa dirección del error no tiene reenvío.** `billing → pack` existe (`reenviar_al_negocio`); `pack → billing` no.
4. **Nada avisa.** El 404 y el `sin_transaccion` quedan en el log; ninguna alerta le dice al dueño que Wompi está
   llamando una URL que no es la de la plataforma.
5. **Hay una red de seguridad.** Tras core#1020, la comprobación activa (`/plan`, `start_subscription` y un cron cada
   15 minutos) le pregunta a Wompi por los links pendientes y aplica lo aprobado. El fallback de este ADR no la
   reemplaza: acorta de minutos a segundos y deja de depender del cron.

## Decisión

### 1. Una función común para el evento de plataforma

`core/billing/evento_plataforma.py` con `async def procesar_evento_de_plataforma(payload) -> str`: lo que hoy hace el
cuerpo de `receive_billing_wompi` desde la verificación de la firma hasta `apply_payment` (firma con el secreto de
eventos de la **plataforma**, `tenant_del_pago`, `apply_payment` con el monto y el id de transacción firmados,
`TransaccionYaAplicada`). Devuelve `aplicado | ignorado | firma_invalida | no_es_de_la_plataforma`. La ruta
`/webhooks/billing/wompi` pasa a llamarla; su comportamiento no cambia.

### 2. Alias sin slug

`POST /webhooks/payments/wompi` (sin slug) y `POST /webhooks/billing/wompi/{resto:path}` llaman a la función común y
se comportan como `/webhooks/billing/wompi`. Es el caso real del 2026-12-02 y el de una URL con un sufijo de más.
Sin lógica propia: el cuerpo es la misma llamada.

### 3. `pack → billing` en las rutas del pack de pagos

En `/webhooks/payments/wompi/{slug}` y en `/{slug}/{cuenta_id}`, si el evento no se aplicó como pedido del negocio
(`procesar_evento_de_wompi` devuelve `sin_transaccion`, `firma_invalida` o `sin_config`, o el `slug` no existe o el
negocio está inactivo), el evento se pasa **una vez** a `procesar_evento_de_plataforma`. Si es un pago
de la plataforma, se aplica; si no, la respuesta es la de siempre. Reglas:

- **La firma de la plataforma se verifica siempre.** No se relaja ninguna verificación: un evento sin firma válida
  para ninguno de los dos secretos se rechaza igual que hoy.
- **Idempotente.** Lo frena el índice único de transacción de la migración 0158: un reenvío por las dos rutas no
  aplica el pago dos veces.
- **Sin fuga entre negocios.** El fallback solo aplica el pago del negocio dueño del link, resuelto por
  `tenant_del_pago` (SECURITY DEFINER, devuelve solo el `tenant_id`). El `slug` de la URL no decide nada y la
  respuesta no revela a qué negocio pertenece el pago.
- **Una vez, sin bucles.** `billing → pack` (R-05) y `pack → billing` (este ADR) no se encadenan: cada ruta llama a
  la función del otro lado, no a la ruta.

### 4. Avisar que la URL está mal

Cada vez que un evento se aplica por una ruta que **no** es `/webhooks/billing/wompi` (puntos 2 y 3), se registra
`billing_webhook_ruta_alterna` (con la ruta) y se manda `send_alert_once` (una por día y por ruta): «Wompi está
entregando pagos del plan a `<ruta>`; la URL de eventos del dashboard debe ser `/webhooks/billing/wompi`». El
fallback compensa, pero no se queda callado: la configuración se corrige.

### 5. Sin cambios en el dashboard ni en la comprobación activa

La URL correcta sigue siendo `/webhooks/billing/wompi`. La comprobación de core#1020 se queda como red de último
recurso para cualquier evento perdido (caída del servicio, reintentos agotados).

## Alternativas descartadas

| Alternativa | Por qué no |
|---|---|
| No hacer nada (basta la comprobación activa) | Funciona, pero el cliente espera hasta 15 minutos con su plan vencido, y el dueño no se entera de que la URL está mal. |
| Una sola ruta que sirva a plataforma y pack (quitar las del pack) | Rompe las cuentas propias de los negocios (ADR-0190 §6) y las URLs ya entregadas. |
| Aplicar el pago del plan en la ruta del pack sin verificar la firma de la plataforma | Un secreto distinto no autentica un pago ajeno: relajaría la invariante 7. |
| Que el fallback cree el cobro si no existe | Un evento es dato (invariante 7): solo concilia cobros que ya existen. |

## Consecuencias

- Un pago del plan nunca se pierde por una URL de eventos mal puesta en el dashboard: se aplica en segundos por la
  ruta equivocada y se avisa para corregirla.
- Código nuevo: `core/billing/evento_plataforma.py`, dos rutas finas y un llamado desde las dos rutas del pack. Sin
  migración, variables de entorno ni cambios de API visibles (las rutas de webhook públicas no entran al contrato
  `/api/v1`).
- Riesgo: más superficie pública. Se mitiga porque cada ruta exige firma válida y la lógica es una sola.
- Pruebas: cada ruta con un evento firmado de un pago de la plataforma se aplica y alerta; con firma inválida se
  rechaza; un reenvío no duplica; un evento de un pedido del pack sigue aplicándose por la ruta del pack sin tocar
  billing; el alias sin slug responde como `/webhooks/billing/wompi`.

## Decisiones (del dueño, 2026-12-03)

1. **Alias sin slug (`/webhooks/payments/wompi`):** sí.
2. **Fallback `pack → billing` en producción desde el día 1:** sí.
3. **Alerta:** solo la de operación (`send_alert_once`, una por día y ruta), sin push a los dueños.

## Enmienda (2026-12-10): el alias sin slug también reenvía al negocio

Probando el pago de una suscripción en test, Wompi entregó el evento a `/webhooks/payments/wompi` (la URL del dashboard
de sandbox). El alias solo aplicaba pagos de la plataforma (`reenviar=False`): el link era de una transacción del pack
de pagos de `solvershub` (cuenta compartida), así que se ignoró con 200 y el pago quedó `pendiente` sin ruido.

- Los alias sin slug (`/payments/wompi` y `/billing/wompi/*`) ahora reenvían al pack de pagos de
  `BILLING_WOMPI_EVENTOS_TENANT`, como la ruta correcta. No hay bucle: llaman a `reenviar_al_negocio` (una función), no
  a la ruta del pack. Las rutas del pack siguen sin reenviar (ya intentaron el pack).
- Si el reenvío por una ruta alterna procesa algo, avisa con la misma alerta (una por día y ruta): el pago queda bien,
  pero la URL de eventos del dashboard debe ser `/webhooks/billing/wompi`.

## Pagos del plan: aplicar los eventos de Wompi que llegan a la URL equivocada (ADR-0224)

- Nueva `core/billing/evento_plataforma.py`: la lógica del webhook `/webhooks/billing/wompi` (firma de la plataforma, `apply_payment`, reenvío R-05) sale a una función común. La ruta no cambia de comportamiento.
- Alias tolerantes: `POST /webhooks/payments/wompi` (sin slug, la URL a la que Wompi llamó el 2026-12-02 y respondía 404) y `POST /webhooks/billing/wompi/{resto}` aplican el pago del plan igual.
- Fallback `pack → billing`: las rutas `/webhooks/payments/wompi/{slug}` y `/{slug}/{cuenta_id}` del pack de pagos, si el evento no es de un pedido del negocio (sin transacción, firma de otra cuenta, sin configuración, negocio inexistente o inactivo), lo prueban como pago del plan. Siempre con la firma de la plataforma, idempotente por la transacción (0158) y sin reenviar de vuelta al pack.
- Cada pago aplicado por una ruta alterna deja `billing_webhook_ruta_alterna` y una alerta por día y ruta para corregir la URL del dashboard de Wompi (que debe ser `/webhooks/billing/wompi`).

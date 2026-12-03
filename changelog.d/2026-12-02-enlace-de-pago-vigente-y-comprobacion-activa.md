## Cobro de la plataforma: enlaces siempre vigentes y comprobación activa del pago

- Nueva `core/billing/comprobacion.py`: le pregunta a Wompi (`GET /transactions`) por los links de pago pendientes del negocio. Lo aprobado con el monto del cobro se aplica por la misma puerta que el webhook (`apply_payment`, idempotente); un intento pendiente con el link caducado (más de 25 h) pasa a `anulado`. Si Wompi no responde no se concluye nada.
- Se ejecuta al abrir `/plan` (freno de 60 s por negocio), antes de entregar un enlace en `start_subscription` (nunca se reutiliza uno caducado ni se cobra dos veces un período ya pagado) y en el nuevo cron `core.billing_comprobacion` (cada 15 min).
- `/plan` ya no devuelve `checkout_url` de un cobro caducado o cerrado.
- Cubre el caso real del 2026-12-02 en test: pago aprobado en Wompi cuyo evento llegó a otra ruta y dejó al negocio bloqueado.

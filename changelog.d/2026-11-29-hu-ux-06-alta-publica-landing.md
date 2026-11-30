## Alta pública desde la landing (2026-11-29)

- HU-UX-06 / ADR-0215 (propuesto). `GET/POST /api/public/altas/{slug}` y `POST …/confirmar`: el formulario «Comprar ahora» de la landing
  da de alta Free y planes de pago. Dos pasos con el correo verificado antes de crear nada (token de un solo uso en Redis, 24 h);
  la solicitud responde 202 uniforme (sin oráculo de cuentas). Turnstile obligatorio y cupos por IP, por correo y diario que
  fallan cerrado sin Redis.
- Origen de inscripción `landing`: migración `pack_subscriptions_0015` (el CHECK de `origen` suma `landing`). El antiabuso de ADR-0125
  corre igual (un Free por persona, términos con la versión vigente, cupo) con la aceptación sin conversación: queda en
  `pedidos_de_alta.aceptacion` con IP y UA como huella.
- Variables nuevas (opcionales): `ALTA_LANDING_POR_HORA` (3, por correo), `ALTA_LANDING_POR_IP_HORA` (20), `ALTA_LANDING_POR_DIA` (300),
  `ALTA_LANDING_TOKEN_TTL_S` (86400).
- El intake de leads guarda el correo en minúsculas (misma identidad que el alta pública).
- Encender en producción (allowlist `PROVISIONING_SELLER_TENANTS`) requiere la enmienda de ADR-0123 §10 firmada por el dueño.

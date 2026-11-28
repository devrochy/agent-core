## Referidos: eventos de pago de plan y de negocio completado (2026-11-28)

- HU-REF-05 (SPEC-55, ADR-0214). `aplicar_pago_de_periodo` emite `billing.plan_payment_applied` por el outbox, en la misma transacción
  y solo con resultado `APLICADO` (una fila por pago, `dedupe_key=plan_paid:{payment_id}`, payload sin datos personales). `_completar`
  y el alta manual (`POST /admin/platform/tenants`) emiten `provisioning.negocio_completado` en el tenant del negocio nuevo con
  `dedupe_key=negocio_completado:{tenant_id}`. Campo opcional `codigo_referido` en el alta manual. Sin consumidores todavía
  (HU-REF-07): un topic sin handlers se marca entregado; `platform.period_paid` no cambia.

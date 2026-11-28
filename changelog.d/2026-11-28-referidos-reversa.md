## Referidos: reversa del pago de plan, anulación del master y bandeja (2026-11-28)

- HU-REF-09 (SPEC-55, ADR-0214 §10). Migración 0165: `subscription_payments.revertido_en` (nullable, aditiva), la función
  del cron `referral_trabajo_pendiente` deja de contar los pagos revertidos y una sexta función definer
  `referral_tenant_de(id)` (solo el `tenant_id`) para que el master anule por id.
- `apply_payment`: un pago de PLAN `aprobado` que llega `rechazado` (VOIDED) sigue `aprobado`, se marca `revertido_en` y emite
  `billing.plan_payment_reversed` (`dedupe_key=plan_reversed:{payment_id}`) en la misma transacción. Un reenvío del webhook no
  repite nada. La alerta de recarga revertida no cambia. Un pago `asistente` o de la renovación sigue sin camino automático
  (salida temprana de `apply_payment`): solo lo cubre la anulación del master.
- `on_plan_payment_reversed`: `atribuido` (sin otro pago que cuente) y `en_espera` (si el pago es el congelado) →
  `anulado` con `pago_revertido` y aviso `referido_anulado` si ya se le avisó la calificación; `otorgado` no se deshace:
  marca de revisión (`ultimo_motivo_espera`) y alerta crítica una sola vez. La calificación y el cron de liberación leen
  `revertido_en` (una reversa anterior al nacimiento o un evento perdido no regalan créditos).
- `GET /admin/platform/referidos` (bandeja, `referral_bandeja` + lectura bajo el scope de cada referidor) y
  `POST /admin/platform/referidos/{id}/anular` (solo master; `atribuido | en_espera`; 409 `ya_otorgado`; idempotente por
  estado; el motivo va a la auditoría, no al texto público). `core/referrals/anulacion.py` unifica el paso a `anulado`.
- El programa sigue apagado por defecto.

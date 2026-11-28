## Referidos: tablas, triggers y funciones (2026-11-28)

- HU-REF-03 (SPEC-55, ADR-0214). Migración `0164_referrals` aditiva y reversible: `referral_codes`, `referral_attributions` y
  `referrals` con RLS forzada, sin DELETE para `app_runtime`, `prevent_mutation()` y el trigger `referrals_inmutable`
  (congelados e historial no cambian). `UNIQUE (referido_tenant_id)` y CHECK de autorreferido en el esquema. Cinco funciones
  `SECURITY DEFINER` de solo lectura que devuelven solo ids o una suma (`referral_resolve_code`, `referral_del_negocio`,
  `referral_trabajo_pendiente`, `referral_bandeja`, `referral_creditos_otorgados_mes`). Modelos `ReferralCode`,
  `ReferralAttribution` y `Referral`. Nada las usa todavía; `subscription_payments.revertido_en` queda para HU-REF-09.

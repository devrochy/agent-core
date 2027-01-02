## `credit_grants`: el acumulado exige `vence_en` (2027-01-02)

- Migración `0177` (ADR-0209, adenda propuesta del 2027-01-02): `ck_credit_grants_vence_en` exige `vence_en IS NOT NULL`
  en el abono `acumulado`. Antes, con `vence_en` NULL la condición `vence_en > ciclo` daba NULL y el CHECK la aceptaba
  (un CHECK solo rechaza FALSE). El código no inserta esas filas; ahora la base tampoco las admite.
- Precheck: la migración falla con un mensaje claro si ya hay acumulados sin `vence_en`. El downgrade vuelve al CHECK de
  la `0161` y siempre es posible.

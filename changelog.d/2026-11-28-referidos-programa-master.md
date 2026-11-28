## Referidos: configuración del programa y endpoints del master (2026-11-28)

- HU-REF-04 (SPEC-55, ADR-0214 §7). Parámetros del programa en `tenants.settings["referidos"]` del vendedor
  (`core/referrals/programa.py`, UPDATE atómico solo de su clave, `version` que sube en cada cambio, `record_audit`),
  con los valores por defecto de D-83 y el programa **apagado**. `GET` y `PUT /admin/platform/referidos/programa`,
  `POST …/encender` y `…/apagar` (con motivo), solo `master` (no tester). Un abono sobre `REFERIDOS_MAX_RECOMPENSA`
  (50.000 por defecto) es 400 `recompensa_sobre_techo` y no cambia nada; encender sin `bonificacion` en
  `ck_credit_grants_tipo` (leído con `pg_get_constraintdef`) es 409. Sección RBAC `referidos`, solo owner.
  Variable nueva `REFERIDOS_MAX_RECOMPENSA`. Nada consume todavía el programa.

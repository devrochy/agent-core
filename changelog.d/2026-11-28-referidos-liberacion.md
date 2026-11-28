## Referidos: liberación, abonos y topes (2026-11-28)

- HU-REF-08 (SPEC-55, ADR-0214 §6). `core/referrals/liberacion.py` y tres crons horarios (`core.referrals_liberar`,
  `core.referrals_regalo`, `core.referrals_recalificar`, en `celery_app.py` y en el catálogo de ADR-0183), en serie entre
  sí con `pg_try_advisory_xact_lock('referidos:programa')` sobre una conexión dedicada.
- `liberar`: cada `en_espera` con `libera_en` vencido se comprueba bajo el scope del referido (pago congelado
  `aprobado` y negocio activo; suspendido o eliminado → `anulado`; una cancelación con el período pagado no anula).
  Transacción A bajo el referidor (suscripción → `billing:creditos:<tenant>` → fila): topes (5 y 30.000 créditos por mes
  del referidor, 300.000 del programa; esperan al mes siguiente, no rechazan), abono `referral:<id>:referidor` con
  `acreditar_bonificacion_unica` y `en_espera → otorgado` atómicos; si el abono ya existía con la fila en espera,
  rollback y alerta crítica. Referidor suspendido o sin ciclo: sigue en espera (reintento diario) y a los
  `espera_sin_ciclo_max_dias` desde `libera_en` pasa a `anulado` (`referidor_sin_ciclo`).
- Regalo del referido en transacciones aparte (B bajo el referido, C bajo el referidor con `UPDATE` condicional): el
  cron `regalo_referido` lo reintenta y no se duplica aunque el reintento caiga en otro ciclo. Un referido que ya no
  está activo queda `omitido`.
- `recalificar`: califica al `atribuido` con un pago que cumple cuyo evento se perdió, y anula al que no pagó en
  `vigencia_pago_dias` (`sin_pago_en_vigencia`).
- Notificaciones `referido_otorgado` (referidor) y `regalo_de_bienvenida` (referido, sin `target` hacia la fila).
- El programa sigue apagado por defecto: apagado, los tres crons no hacen nada. Sin reversa de pagos (HU-REF-09) ni
  métricas (HU-REF-16).

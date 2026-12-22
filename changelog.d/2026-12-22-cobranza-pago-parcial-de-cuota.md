## Cobranza: un pago menor que la cuota ya no la deja «pagada» (HU-COB-07, SPEC-57, 2026-12-22)

- **El defecto:** al registrar un «Pago de cuota», el gestor (en línea y offline), el panel, el admin SSR y la API v1 marcaban la cuota `pagada` sin mirar el monto. En test, dos pagos de $100 dejaron «pagadas» dos cuotas de $198.000. El saldo del préstamo y la caja sí se movían por el monto real.
- **Ahora** la cuota pasa a `pagada` solo cuando la suma de sus pagos (`Pago` vivos con su `cuota_id`) cubre su valor. Un pago menor queda como abono de esa cuota y la cuota sigue `pendiente` o `atrasada`, como ya hacía el pago en línea (HU-SUB-02). Así sigue en la ruta del gestor, en los avisos y en el cron de mora. No se usa `parcial`: hoy ningún listado, aviso ni cron lo reconoce.
- **Borrar un pago** devuelve la cuota a `pendiente` (o `atrasada`) si lo que queda pagado ya no la cubre. Antes bastaba con que quedara cualquier otro pago.
- El admin SSR ya no enlaza el pago a una cuota de otro préstamo del mismo negocio.
- Reglas en `pack_cobranza/movimientos.py` (`pagado_de_cuota`, `marcar_pago_de_cuota`). Sin migración. Pruebas: `test_pack_cobranza_pago_parcial_cuota.py`.
